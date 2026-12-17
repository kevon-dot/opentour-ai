"""Invented export compatibility and digest-binding checks."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from opentour_cell.pilot.salary_runner import (
    VOCABULARY_VERSION,
    SalaryBatchError,
    predict_jsonl,
    read_vocabulary,
    run_batch,
)

_INVENTED_VOCABULARY = {
    "schema_version": VOCABULARY_VERSION,
    "countries": ["AL", "JP", "NZ", "TR", "US"],
    "currencies": ["ALL", "JPY", "NZD", "TRY", "USD"],
}


def _jsonl(*rows: dict[str, Any]) -> bytes:
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


def _row(identity: str, description: str, countries: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "listing_id": identity,
        "input_version": hashlib.sha256(f"fictional snapshot {identity}".encode()).hexdigest(),
        "title": "Fictional compatibility role",
        "description_text": description,
        "countries": countries,
        **extra,
    }


def _private(root: Path, name: str, payload: bytes) -> str:
    path = root / name
    path.write_bytes(payload)
    path.chmod(0o600)
    return hashlib.sha256(payload).hexdigest()


def _heading_prediction(description: str, *countries: str, **extra: Any) -> dict[str, Any]:
    vocabulary = read_vocabulary(
        _jsonl({**_INVENTED_VOCABULARY, "countries": ["IT", "HR", "QA", "US"]})
    )
    source = _jsonl(_row("invented-heading", description, list(countries), **extra))
    prediction: dict[str, Any] = json.loads(predict_jsonl(source, vocabulary))
    return prediction


@pytest.mark.parametrize(
    "description",
    [
        "Department codes (not countries):\nIT: Base pay USD 535 per day",
        "Team codes:\nQA:\nBase salary: USD 87k per year",
        "COST-CENTER CODE:\r\nHR:\r\nUSD 420 per day",
        "Cost–center codes:\nIT: USD 515 per day",
        "Cost—centre codes:\nHR:\nUSD 515 per day",
        "Cost centre codes:\nIT: USD 83k per year",
        "United States: USD 97k per year. Department abbreviations:\nHR: USD 90k per year",
    ],
)
def test_organizational_code_does_not_supply_a_country(description: str) -> None:
    result = _heading_prediction(
        description,
        structured_salary={
            "country": "US",
            "currency": "USD",
            "period": "annual",
            "min": 89000,
            "max": None,
        },
    )
    assert (result["status"], result["reason_code"]) == ("review", "ambiguous_scope")
    assert result["salary_bands"] == []


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "Country codes (not departments):\n",
        "Department codes:\nCountry codes:\n",
        "Team codes:\nSee the separate directory.\n",
        "The team codes are listed elsewhere.\n",
    ],
)
@pytest.mark.parametrize("separator", [" ", "\n"])
def test_country_code_stays_local_to_its_section(prefix: str, separator: str) -> None:
    evidence = f"IT:{separator}Base pay USD 535 per day"
    result = _heading_prediction(prefix + evidence)
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert (band["country"], band["min"], band["evidence"]) == ("IT", 535, evidence)


def test_organizational_heading_preserves_country_metadata_checks() -> None:
    description = "Department codes:\nIT: USD 535 per day"
    matched = _heading_prediction(description, "IT")
    assert matched["salary_bands"][0]["country"] == "IT"
    conflict = _heading_prediction(description, "US")
    assert conflict["reason_code"] == "conflicting_scope"
    assert conflict["salary_bands"] == []


def test_explicit_admitted_codes_preserve_scope_and_currency() -> None:
    vocabulary = read_vocabulary(_jsonl(_INVENTED_VOCABULARY))
    source = _jsonl(
        _row("fixture-01", "NZ: Base salary NZD 97k per year", ["NZ"]),
        _row("fixture-02", "JP: USD 335 per day", ["JP"]),
        _row(
            "fixture-03",
            "Invented role details.",
            ["JP"],
            structured_salary={
                "country": "JP",
                "currency": "JPY",
                "period": "monthly",
                "min": 410000,
                "max": None,
            },
        ),
        _row("fixture-04", "Base salary JPY 427k per month", ["JP"]),
        _row("fixture-05", "NZ: NZD 99k per year\nJP: JPY 415k per month", ["NZ", "JP"]),
    )
    output = [json.loads(line) for line in predict_jsonl(source, vocabulary).splitlines()]
    assert [row["status"] for row in output] == ["ok"] * 5
    assert [
        [(band["country"], band["currency"], band["min"]) for band in row["salary_bands"]]
        for row in output
    ] == [
        [("NZ", "NZD", 97000)],
        [("JP", "USD", 335)],
        [("JP", "JPY", 410000)],
        [("JP", "JPY", 427000)],
        [("JP", "JPY", 415000), ("NZ", "NZD", 99000)],
    ]
    with pytest.raises(SalaryBatchError, match="^invalid_country_list$"):
        predict_jsonl(source)


@pytest.mark.parametrize(
    ("text", "countries"),
    [
        ("Try 30 per week.", ["TR"]),
        ("ALL 12 per day.", ["AL"]),
        ("LYTTELTON: NZD 106k per year", ["NZ"]),
        ("NZ: $115k per year", ["NZ"]),
        ("Base salary JPY 415k per month", ["JP", "NZ"]),
        ("JP: ZZZ 519 per day", ["JP"]),
        ("US: USD 519 per day", ["NZ"]),
    ],
)
def test_vocabulary_does_not_supply_scope_or_new_dollar_aliases(
    text: str, countries: list[str]
) -> None:
    vocabulary = read_vocabulary(_jsonl(_INVENTED_VOCABULARY))
    row = _row("not-a-positive", text, countries)
    prediction = json.loads(predict_jsonl(_jsonl(row), vocabulary))
    assert prediction["status"] in {"review", "no_salary"}
    assert prediction["salary_bands"] == []


@pytest.mark.parametrize(
    "payload",
    [
        _jsonl({**_INVENTED_VOCABULARY, "schema_version": "unexpected"}),
        _jsonl({**_INVENTED_VOCABULARY, "countries": ["ZZ"]}),
        _jsonl({**_INVENTED_VOCABULARY, "countries": ["NZ", "NZ"]}),
        _jsonl({**_INVENTED_VOCABULARY, "currencies": ["NZD", "NZD"]}),
        _jsonl({**_INVENTED_VOCABULARY, "currencies": ["jpy"]}),
        _jsonl({**_INVENTED_VOCABULARY, "currencies": ["XXX"]}),
        _jsonl({**_INVENTED_VOCABULARY, "currencies": ["XTS"]}),
        _jsonl({**_INVENTED_VOCABULARY, "countries": []}),
        _jsonl({**_INVENTED_VOCABULARY, "aliases": {"$": "NZD"}}),
        _jsonl(_INVENTED_VOCABULARY).replace(b'"countries":', b'"countries":[],"countries":'),
        b"\xff",
        b" " * 4097,
    ],
)
def test_invalid_vocabulary_fails_closed(payload: bytes) -> None:
    with pytest.raises(SalaryBatchError, match="^invalid_vocabulary$"):
        read_vocabulary(payload)


def test_configured_scope_never_emits_unlisted_structured_currency() -> None:
    vocabulary = read_vocabulary(_jsonl(_INVENTED_VOCABULARY))
    source = _jsonl(
        _row(
            "synthetic-unknown",
            "No stated pay.",
            ["NZ"],
            structured_salary={
                "country": "NZ",
                "currency": "ZZZ",
                "period": "annual",
                "min": 10000,
                "max": 20000,
            },
        )
    )
    prediction = json.loads(predict_jsonl(source, vocabulary))
    assert prediction["status"] == "review"
    assert prediction["salary_bands"] == []


def test_cli_binds_private_vocabulary_before_opening_input(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    vocab = _jsonl(_INVENTED_VOCABULARY)
    expected = _private(private, "vocabulary.json", vocab)
    input_digest = hashlib.sha256(b"invented unavailable input").hexdigest()
    prefix = [
        sys.executable,
        "-B",
        "-m",
        "opentour_cell.pilot.salary_runner",
        "--root",
        str(private),
        "--input",
        "input.jsonl",
        "--output",
        "out.jsonl",
    ]
    _private(private, "vocabulary.json", vocab + b" ")
    failed = subprocess.run(
        [
            *prefix,
            "--input-sha256",
            input_digest,
            "--vocabulary",
            "vocabulary.json",
            "--vocabulary-sha256",
            expected,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (failed.returncode, failed.stdout, failed.stderr) == (
        1,
        "",
        "vocabulary_digest_mismatch\n",
    )
    assert not (private / "out.jsonl").exists()

    _private(private, "vocabulary.json", vocab)
    input_digest = _private(
        private, "input.jsonl", _jsonl(_row("invented", "NZ: NZD 123k per year", ["NZ"]))
    )
    accepted = subprocess.run(
        [
            *prefix,
            "--input-sha256",
            input_digest,
            "--vocabulary",
            "vocabulary.json",
            "--vocabulary-sha256",
            expected,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert accepted.stdout == "predictions_written rows=1\n" and accepted.stderr == ""
    assert json.loads((private / "out.jsonl").read_bytes())["salary_bands"][0]["currency"] == "NZD"


def test_batch_requires_paired_vocabulary_and_keeps_bound_digest(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    vocabulary = _private(private, "vocab.json", _jsonl(_INVENTED_VOCABULARY))
    source = _private(
        private, "input.jsonl", _jsonl(_row("invented", "NZ: NZD 123k per year", ["NZ"]))
    )
    with pytest.raises(SalaryBatchError, match="^incomplete_vocabulary_binding$"):
        run_batch(private, "input.jsonl", "out.jsonl", source, vocabulary_name="vocab.json")
    (private / "linked.json").symlink_to("vocab.json")
    with pytest.raises(SalaryBatchError, match="^local_io_failed$"):
        run_batch(
            private,
            "input.jsonl",
            "out.jsonl",
            source,
            vocabulary_name="linked.json",
            vocabulary_sha256=vocabulary,
        )
    assert not (private / "out.jsonl").exists()
    receipt = run_batch(
        private,
        "input.jsonl",
        "out.jsonl",
        source,
        vocabulary_name="vocab.json",
        vocabulary_sha256=vocabulary,
    )
    assert receipt.rows == 1
    assert receipt.vocabulary_sha256 == vocabulary
