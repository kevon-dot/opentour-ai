"""Invented probes for the proposed OPE-594 extraction and scoring rubric."""

from collections import Counter
from decimal import Decimal

import pytest
from opentour_cell.pilot.salary_rules import extract

_SCORED_FIELDS = ("country", "min", "max", "currency", "period")


def _row(description, *countries):
    return {
        "listing_id": "invented-rubric-case",
        "input_version": "invented-rubric-v1",
        "description_text": description,
        "countries": list(countries),
    }


def _key(band):
    return tuple(
        Decimal(band[field]) if field in {"min", "max"} and band[field] is not None else band[field]
        for field in _SCORED_FIELDS
    )


def _score_key(country, minimum, maximum, currency, period):
    return (
        country,
        Decimal(minimum) if minimum is not None else None,
        Decimal(maximum) if maximum is not None else None,
        currency,
        period,
    )


def _matches(gold_keys, prediction, *, preserve_multiplicity):
    """Separate paper oracle, with a caller-selected interpretation of repeats."""
    collection = Counter if preserve_multiplicity else set
    return collection(gold_keys) == collection(map(_key, prediction["salary_bands"]))


@pytest.mark.parametrize(
    "source, country, expected",
    [
        (
            "United Kingdom: base pay GBP 478.625–517.375 per day",
            "GB",
            _score_key("GB", "478.625", "517.375", "GBP", "daily"),
        ),
        (
            "Germany: base salary from USD 2.45k per week",
            "DE",
            _score_key("DE", "2450", None, "USD", "weekly"),
        ),
        (
            "Switzerland: base pay CHF 1.234567M–1.345678M per year",
            "CH",
            _score_key("CH", "1234567", "1345678", "CHF", "annual"),
        ),
    ],
)
def test_preserves_daily_and_weekly_periods_and_expands_millions_exactly(source, country, expected):
    row = _row(source, country)
    result = extract(row)

    assert (result["listing_id"], result["input_version"]) == (
        row["listing_id"],
        row["input_version"],
    )
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert _key(band) == expected
    assert {k: v for k, v in band.items() if k.endswith("_label")} == {
        "location_label": None,
        "level_label": None,
    }
    assert band["evidence"] == source


def test_net_only_pay_is_excluded_from_bands():
    result = extract(_row("Net salary EUR 2,240 per month", "DE"))

    assert result["status"] == "no_salary"
    assert result["salary_bands"] == []


def test_gross_base_pay_survives_a_same_scope_net_amount():
    gross = "France: gross salary EUR 3,680 per month"
    result = extract(_row(f"{gross}\nFrance: EUR 2,760 per month (net)", "FR"))

    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert _key(band) == _score_key("FR", "3680", "3680", "EUR", "monthly")
    assert band["evidence"] == gross


def test_untiered_overall_summary_does_not_displace_explicit_tier_ranges():
    summary = "Overall salary range: CAD 420–720 per day"
    pacific = "British Columbia: CAD 425–490 per day"
    eastern = "Ontario: CAD 515–685 per day"
    row = _row(f"{summary}\n{pacific}\n{eastern}", "CA")

    result = extract(row)

    assert result["status"] == "ok"
    assert len(result["salary_bands"]) == 2
    assert {
        band["location_label"]: (_key(band), band["level_label"], band["evidence"])
        for band in result["salary_bands"]
    } == {
        "British Columbia": (_score_key("CA", "425", "490", "CAD", "daily"), None, pacific),
        "Ontario": (_score_key("CA", "515", "685", "CAD", "daily"), None, eastern),
    }


def test_explicit_country_pay_can_coexist_with_its_regional_tier():
    country_tier = "Canada: CAD 490–535 per day"
    regional_tier = "Ontario: CAD 555–610 per day"
    result = extract(_row(f"{country_tier}\n{regional_tier}", "CA"))

    assert result["status"] == "ok"
    assert [(band["location_label"], band["evidence"]) for band in result["salary_bands"]] == [
        (None, country_tier),
        ("Ontario", regional_tier),
    ]


def test_unrecognized_currency_code_does_not_inherit_geographic_currency():
    result = extract(_row("Denmark: base pay ZZZ 540–670 per day", "DK"))

    assert result["status"] == "review"
    assert result["salary_bands"] == []


def test_score_ignores_unscored_metadata_and_order_but_checks_period_and_extras():
    first = {
        "country": "PT",
        "min": "168.00",
        "max": "189.00",
        "currency": "EUR",
        "period": "daily",
    }
    second = {
        "country": "ES",
        "min": "874.5000",
        "max": "981",
        "currency": "EUR",
        "period": "weekly",
    }
    gold = [
        _score_key("PT", "168", "189", "EUR", "daily"),
        _score_key("ES", "874.5", "981.000", "EUR", "weekly"),
    ]
    prediction = {
        "status": "ok",
        "reason_code": "ignored-by-score",
        "salary_bands": [
            {**second, "location_label": "alternate", "evidence": "invented evidence B"},
            {**first, "level_label": "other level", "source": "parsed_description"},
        ],
    }

    for preserve in (True, False):
        assert _matches(gold, prediction, preserve_multiplicity=preserve)
        prediction["salary_bands"].append({**first, "period": "weekly"})
        assert not _matches(gold, prediction, preserve_multiplicity=preserve)
        prediction["salary_bands"].pop()
        assert not _matches(
            gold,
            {"salary_bands": [first, {**second, "period": "annual"}]},
            preserve_multiplicity=preserve,
        )
        assert not _matches(
            gold,
            {"salary_bands": [{**first, "max": "189.001"}, second]},
            preserve_multiplicity=preserve,
        )


@pytest.mark.parametrize("preserve", [False, True], ids=["set-policy", "bag-policy"])
def test_distinct_tiers_with_identical_core_values_expose_the_pending_scoring_decision(preserve):
    band = {"country": "CA", "min": "51", "max": "62", "currency": "CAD", "period": "hourly"}
    distinct_tiers = [
        {**band, "location_label": "Tier Flint", "level_label": "Level 3"},
        {**band, "location_label": "Tier Reed", "level_label": "Level 5"},
    ]
    gold = [_score_key("CA", "51.00", "62", "CAD", "hourly")] * 2

    assert _matches(gold, {"salary_bands": distinct_tiers}, preserve_multiplicity=preserve)
    assert _matches(gold, {"salary_bands": distinct_tiers[:1]}, preserve_multiplicity=preserve) == (
        not preserve
    )


@pytest.mark.parametrize("preserve", [False, True], ids=["set-policy", "bag-policy"])
def test_blind_ambiguity_slice_does_not_change_headline_denominator(preserve):
    band = {"country": "GB", "min": "185", "max": "204", "currency": "GBP", "period": "daily"}
    gold = {
        "invented-pay": [_score_key("GB", "185", "204", "GBP", "daily")],
        "invented-absent": [],
        "invented-ambiguous": [],
    }
    # Slice membership is a property of the invented JOA key, independent of operator outputs.
    ambiguous_keys = {"invented-ambiguous"}
    candidate = {
        "invented-pay": {"status": "ok", "salary_bands": [band]},
        "invented-absent": {"status": "review", "salary_bands": []},
        "invented-ambiguous": {"status": "ok", "salary_bands": [band]},
    }
    fictional_v2 = {
        "invented-pay": {"status": "ok", "salary_bands": [{**band, "period": "weekly"}]},
        "invented-absent": {"status": "no_salary", "salary_bands": []},
        "invented-ambiguous": {"status": "review", "salary_bands": []},
    }
    headline_keys = gold.keys() - ambiguous_keys

    def correct(arm, keys):
        return sum(_matches(gold[key], arm[key], preserve_multiplicity=preserve) for key in keys)

    assert len(headline_keys) == 2
    assert (correct(candidate, headline_keys), correct(fictional_v2, headline_keys)) == (2, 1)
    assert (
        100 * (correct(candidate, headline_keys) - correct(fictional_v2, headline_keys)) / 2 == 50
    )
    assert len(ambiguous_keys) == 1
    assert (correct(candidate, ambiguous_keys), correct(fictional_v2, ambiguous_keys)) == (0, 1)
