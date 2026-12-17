"""Independent, invented-data score rehearsal for the offline salary pilot."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, NoReturn

from opentour_cell.pilot.salary_runner import predict_jsonl

_FIELDS = ("country", "min", "max", "currency", "period")
_RESAMPLES = 1000
_SEED = 20270111

type Band = tuple[str | None, Decimal | None, Decimal | None, str, str]
type Counts = tuple[int, int, int]


@dataclass(frozen=True)
class _Label:
    listing_id: str
    input_version: str
    bands: tuple[Band, ...] = ()
    ambiguous: bool = False


@dataclass(frozen=True)
class _Predictions:
    by_id: dict[str, frozenset[Band]]
    rejected_snapshots: dict[str, str]
    unjoined_line_numbers: tuple[int, ...]


@dataclass(frozen=True)
class _Arm:
    counts: Counts
    precision: Fraction | None
    recall: Fraction | None
    f1: Fraction | None
    exact_matches: int
    exact_rate: Fraction | None
    zero_agreements: int
    ambiguous_zero_bands: int
    predictions: _Predictions


@dataclass(frozen=True)
class _Comparison:
    candidate: _Arm
    baseline: _Arm
    headline_count: int
    ambiguous_count: int
    lift: Fraction | None
    interval: tuple[Fraction, Fraction] | None
    dropped: int


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate member")
    return result


def _invalid_number(_: str) -> NoReturn:
    raise ValueError("nonfinite value")


def _band(fields: dict[str, Any]) -> Band:
    country, lower, upper, currency, period = (fields[field] for field in _FIELDS)
    if (
        (country is not None and not isinstance(country, str))
        or not isinstance(currency, str)
        or not isinstance(period, str)
        or (lower is None and upper is None)
        or any(
            value is not None and (not isinstance(value, Decimal) or not value.is_finite())
            for value in (lower, upper)
        )
    ):
        raise ValueError("invalid score tuple")
    return country, lower, upper, currency, period


def _read_predictions(payload: bytes, labels: tuple[_Label, ...]) -> _Predictions:
    identities = {label.listing_id: label.input_version for label in labels}
    predictions: dict[str, frozenset[Band]] = {}
    rejected: dict[str, str] = {}
    unjoined = []
    seen = set()
    for number, line in enumerate(payload.splitlines(), 1):
        try:
            row = json.loads(
                line.decode("utf-8"),
                parse_int=Decimal,
                parse_float=Decimal,
                parse_constant=_invalid_number,
                object_pairs_hook=_unique,
            )
            listing_id = row["listing_id"]
            if not isinstance(listing_id, str) or listing_id not in identities:
                raise ValueError("unjoined snapshot")
        except (KeyError, TypeError, ValueError, InvalidOperation, RecursionError):
            unjoined.append(number)
            continue
        if listing_id in seen:
            rejected[listing_id] = "duplicate"
            predictions.pop(listing_id, None)
            continue
        seen.add(listing_id)
        if row.get("input_version") != identities[listing_id]:
            rejected[listing_id] = "wrong_version"
            continue
        try:
            bands = row["salary_bands"]
            if not isinstance(bands, list):
                raise ValueError("invalid bands")
            predictions[listing_id] = frozenset(_band(item) for item in bands)
        except (KeyError, TypeError, ValueError):
            rejected[listing_id] = "invalid_bands"
    rejected.update({listing_id: "missing" for listing_id in identities.keys() - seen})
    return _Predictions(predictions, rejected, tuple(unjoined))


def _counts(gold: frozenset[Band], prediction: frozenset[Band]) -> Counts:
    matched = sum(band[0] is not None for band in gold & prediction)
    return matched, len(prediction) - matched, len(gold) - matched


def _sum_counts(counts: list[Counts]) -> Counts:
    tp = fp = fn = 0
    for matched, extra, missed in counts:
        tp += matched
        fp += extra
        fn += missed
    return tp, fp, fn


def _ratio(numerator: int, denominator: int) -> Fraction | None:
    return Fraction(numerator, denominator) if denominator else None


def _f1(counts: Counts) -> Fraction | None:
    tp, fp, fn = counts
    return _ratio(2 * tp, 2 * tp + fp + fn)


def _arm(labels: tuple[_Label, ...], predictions: _Predictions) -> tuple[_Arm, list[Counts]]:
    headline = []
    zero, ambiguous_zero = 0, 0
    for label in labels:
        predicted = predictions.by_id.get(label.listing_id, frozenset())
        if label.ambiguous:
            ambiguous_zero += not predicted
            continue
        gold = frozenset(label.bands)
        headline.append(_counts(gold, predicted))
        zero += not gold and not predicted
    total = _sum_counts(headline)
    tp, fp, fn = total
    exact = sum(fp == 0 and fn == 0 for _, fp, fn in headline)
    return (
        _Arm(
            total,
            _ratio(tp, tp + fp),
            _ratio(tp, tp + fn),
            _f1(total),
            exact,
            _ratio(exact, len(headline)),
            zero,
            ambiguous_zero,
            predictions,
        ),
        headline,
    )


def _percentile(values: list[Fraction], quantile: Fraction) -> Fraction:
    position = (len(values) - 1) * quantile
    lower = int(position)
    return values[lower] + (position - lower) * (
        values[min(lower + 1, len(values) - 1)] - values[lower]
    )


def _paired_interval(
    candidate: list[Counts], baseline: list[Counts]
) -> tuple[tuple[Fraction, Fraction] | None, int]:
    rng = random.Random(_SEED)
    deltas = []
    for _ in range(_RESAMPLES):
        draw = [rng.randrange(len(candidate)) for _ in candidate]
        left = _f1(_sum_counts([candidate[index] for index in draw]))
        right = _f1(_sum_counts([baseline[index] for index in draw]))
        if left is not None and right is not None:
            deltas.append(left - right)
    deltas.sort()
    # Linear interpolation is the local convention pending replay with the official scorer.
    interval = (
        (_percentile(deltas, Fraction(1, 40)), _percentile(deltas, Fraction(39, 40)))
        if deltas
        else None
    )
    return interval, _RESAMPLES - len(deltas)


def _compare(labels: tuple[_Label, ...], candidate: bytes, baseline: bytes) -> _Comparison:
    if len({label.listing_id for label in labels}) != len(labels):
        raise ValueError("duplicate invented gold key")
    left, left_counts = _arm(labels, _read_predictions(candidate, labels))
    right, right_counts = _arm(labels, _read_predictions(baseline, labels))
    interval, dropped = _paired_interval(left_counts, right_counts)
    lift = left.f1 - right.f1 if left.f1 is not None and right.f1 is not None else None
    return _Comparison(
        left, right, len(left_counts), len(labels) - len(left_counts), lift, interval, dropped
    )


def _jsonl(*rows: dict[str, Any]) -> bytes:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()


def _version(number: int) -> str:
    return f"{number:064x}"


def _hourly(country: str | None = "CA", value: int = 72) -> Band:
    return country, Decimal(value), Decimal(value), "CAD", "hourly"


def _prediction(listing_id: str, number: int, *bands: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "listing_id": listing_id,
        "input_version": _version(number),
        "salary_bands": list(bands),
    }


def _wire_band(
    *, country: str | None = "CA", value: int = 72, period: str = "hourly"
) -> dict[str, Any]:
    return {"country": country, "min": value, "max": value, "currency": "CAD", "period": period}


def test_runner_and_score_reference_agree_on_fixed_synthetic_cohort() -> None:
    descriptions: tuple[tuple[str, list[str]], ...] = (
        ("Ontario: CAD 72 per hour\nBritish Columbia: CAD 72 per hour", ["CA"]),
        ("Supports the observatory scheduling team.", []),
        ("Base salary $79 per hour", []),
        ("Canada: CAD 81 per hour", ["CA"]),
    )
    source = _jsonl(
        *(
            {
                "listing_id": f"fiction-{number}",
                "input_version": _version(number),
                "title": "Synthetic eligibility case",
                "description_text": text,
                "location_text": None,
                "countries": countries,
                "structured_salary": None,
            }
            for number, (text, countries) in enumerate(descriptions, 1)
        )
    )
    candidate = predict_jsonl(source)
    first = json.loads(candidate.splitlines()[0])
    assert {band["location_label"] for band in first["salary_bands"]} == {
        "Ontario",
        "British Columbia",
    }
    gold = (
        _Label("fiction-1", _version(1), (_hourly(), _hourly())),
        _Label("fiction-2", _version(2)),
        _Label("fiction-3", _version(3), ambiguous=True),
        _Label("fiction-4", _version(4), (_hourly(value=81),)),
    )
    baseline = _jsonl(
        _prediction("fiction-4", 4, _wire_band(value=81, period="daily")),
        _prediction("fiction-2", 2),
        _prediction("fiction-1", 1, _wire_band()),
        _prediction("fiction-3", 3, _wire_band(value=79)),
    )
    result = _compare(gold, candidate, baseline)
    assert (result.headline_count, result.ambiguous_count) == (3, 1)
    assert result.candidate.counts == (2, 0, 0)
    assert result.baseline.counts == (1, 1, 1)
    assert (result.candidate.f1, result.baseline.f1, result.lift) == (
        Fraction(1),
        Fraction(1, 2),
        Fraction(1, 2),
    )
    assert (result.candidate.exact_rate, result.baseline.exact_rate) == (
        Fraction(1),
        Fraction(2, 3),
    )
    assert result.candidate.zero_agreements == result.baseline.zero_agreements == 1
    assert (result.candidate.ambiguous_zero_bands, result.baseline.ambiguous_zero_bands) == (1, 0)
    assert result.interval == (Fraction(0), Fraction(1))
    assert 0 < result.dropped < _RESAMPLES
    assert _compare(gold, b"\n".join(reversed(candidate.splitlines())), baseline) == result


def test_scoring_drops_invalid_predictions_without_reclassifying_snapshots() -> None:
    gold = (
        _Label("duplicate", _version(1), (_hourly(),)),
        _Label("stale", _version(2), (_hourly(),)),
        _Label("unfinished", _version(3), (_hourly(),)),
        _Label("abstained", _version(4), (_hourly(),)),
        _Label("unscoped", _version(5), (_hourly(country=None),)),
        _Label("precise", _version(6), (_hourly(),)),
    )
    candidate = _jsonl(
        _prediction("duplicate", 1, _wire_band()),
        _prediction("duplicate", 1),
        _prediction("stale", 1, _wire_band()),
        {**_prediction("abstained", 4), "status": "review", "reason_code": "invented"},
        _prediction("unscoped", 5, _wire_band(country=None)),
        {
            **_prediction("precise", 6, _wire_band()),
            "status": "ok",
            "reason_code": None,
        },
    ).replace(b'"min": 72', b'"min": 72.00')
    candidate += b'{"listing_id":"unfinished", "salary_bands":'
    result = _compare(gold, candidate, b"")
    assert (result.headline_count, result.ambiguous_count) == (6, 0)
    assert result.candidate.predictions.rejected_snapshots == {
        "duplicate": "duplicate",
        "stale": "wrong_version",
        "unfinished": "missing",
    }
    assert result.candidate.predictions.unjoined_line_numbers == (7,)
    assert result.candidate.counts == (1, 1, 5)
    assert result.candidate.precision == Fraction(1, 2)
    assert result.candidate.recall == Fraction(1, 6)
    assert result.baseline.precision is None
    assert result.baseline.recall == 0
    assert result.candidate.exact_matches == 1
    assert result.dropped == 0


def test_deeply_nested_prediction_counts_as_missing_and_preserves_later_rows() -> None:
    gold = (
        _Label("before", _version(1), (_hourly(),)),
        _Label("deep", _version(2), (_hourly(),)),
        _Label("after", _version(3), (_hourly(),)),
    )
    before = _jsonl(_prediction("before", 1, _wire_band()))
    after = _jsonl(_prediction("after", 3, _wire_band()))
    # Build the array as bytes to reach the decoder's depth limit without recursive encoding.
    nested = b"[" * 20_000 + b"]" * 20_000
    deep = _jsonl(_prediction("deep", 2)).replace(b"[]", nested)
    baseline = before + _jsonl(_prediction("deep", 2, _wire_band())) + after

    result = _compare(gold, before + deep + after, baseline)

    assert result.candidate.predictions.unjoined_line_numbers == (2,)
    assert result.candidate.predictions.rejected_snapshots == {"deep": "missing"}
    assert set(result.candidate.predictions.by_id) == {"before", "after"}
    assert result.headline_count == 3
    assert result.candidate.counts == (2, 0, 1)
    assert result.baseline.counts == (3, 0, 0)


def test_empty_denominators_and_paired_draws_have_explicit_results() -> None:
    label = _Label("empty", _version(1))
    row = _jsonl(_prediction("empty", 1))
    result = _compare((label,), row, row)
    assert result.candidate.precision is result.candidate.recall is result.candidate.f1 is None
    assert result.candidate.exact_rate == 1
    assert result.candidate.zero_agreements == 1
    assert result.lift is None and result.interval is None
    assert result.dropped == _RESAMPLES

    identical = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (0, 0, 0)]
    interval, dropped = _paired_interval(identical, identical)
    assert interval == (Fraction(0), Fraction(0))
    assert 0 < dropped < _RESAMPLES


def test_auxiliary_prediction_fields_and_order_do_not_affect_score() -> None:
    label = _Label("tiers", _version(1), (_hourly(), _hourly(value=75)))
    baseline = _jsonl(_prediction("tiers", 1, _wire_band(), _wire_band(value=75)))
    candidate = _jsonl(
        {
            **_prediction(
                "tiers",
                1,
                {**_wire_band(value=75), "source": "structured", "evidence": "fictional pointer"},
                {**_wire_band(), "level_label": "fictional label", "location_label": None},
            ),
            "status": "review",
            "reason_code": "synthetic reason",
        }
    )
    result = _compare((label,), candidate, baseline)
    assert result.candidate.counts == result.baseline.counts == (2, 0, 0)
    assert result.candidate.exact_matches == result.baseline.exact_matches == 1
    assert result.lift == 0
    assert result.interval == (Fraction(0), Fraction(0))
    assert result.dropped == 0
