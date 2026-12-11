"""Invented guard cases for provisional heading and compensation handling."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from opentour_cell.pilot.salary_runner import predict_jsonl


def _snapshot(
    description: str, *countries: str, structured_salary: dict[str, Any] | None = None
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "listing_id": "invented-heading",
        "input_version": hashlib.sha256(description.encode()).hexdigest(),
        "title": "Fictional heading example",
        "description_text": description,
        "countries": list(countries),
    }
    if structured_salary is not None:
        row["structured_salary"] = structured_salary
    encoded = (json.dumps(row) + "\n").encode()
    result: dict[str, Any] = json.loads(predict_jsonl(encoded))
    return result


@pytest.mark.parametrize(
    ("description", "country"),
    [
        ("Commission:\nEUR 620 per week", "IE"),
        ("Minimum wage plus increments:\nEUR 15 per hour", "IE"),
        ("Net compensation:\nEUR 2,850 per month", "FR"),
        ("France: EUR 73k per year. This is net.", "FR"),
        ("France: EUR 80k per year. Includes commission.", "FR"),
        ("Ireland: EUR 79k per year. This is OTE.", "IE"),
        ("Commission:\nIreland:\nEUR 635 per week", "IE"),
        ("Net compensation:\nIreland:\nEUR 650 per week", "IE"),
        ("Ireland: EUR 81k per year. This is net pay.", "IE"),
        ("Ireland: EUR 83k per year. This includes annual bonus.", "IE"),
        ("Canada:\nUSD 71k per year", "US"),
        ("Australia:\n$82k per year", "US"),
    ],
)
def test_unclear_or_non_base_heading_cannot_emit_a_base_band(
    description: str, country: str
) -> None:
    result = _snapshot(description, country)
    assert result["status"] in {"review", "no_salary"}
    assert result["salary_bands"] == []


@pytest.mark.parametrize(
    ("description", "country"),
    [
        ("France: EUR 71k–86k per year. This figure is net pay.", "FR"),
        ("Ireland: EUR 69k–81k per year. The stated range is OTE.", "IE"),
        ("Ontario: CAD 75k–94k per year. The above amount includes commission.", "CA"),
        ("France: EUR 71k–86k per year. This figure is net pay after deductions.", "FR"),
        ("Ireland: EUR 69k–81k per year. That amount is OTE at target.", "IE"),
        (
            "Ontario: CAD 75k–94k per year. The stated range includes commission on each sale.",
            "CA",
        ),
        (
            "Ireland: EUR 67,190–84,980 per year. "
            "The stated amount includes commissions for early renewals.",
            "IE",
        ),
        (
            "France: EUR 71k–86k per year. That range includes performance bonuses each quarter.",
            "FR",
        ),
        (
            "Ireland: EUR 65k–79k per year. "
            "The stated amount includes an annual bonus based on delivery.",
            "IE",
        ),
    ],
)
def test_retrospective_nonbase_statement_marks_previous_range_for_review(
    description: str, country: str
) -> None:
    result = _snapshot(description, country)
    assert result["status"] == "review"
    assert result["reason_code"] == "unsupported_pay_syntax"
    assert result["salary_bands"] == []


@pytest.mark.parametrize(
    ("description", "country"),
    [
        (
            "United Kingdom: GBP 72,400–87,800 per year. "
            "This figure is total cash compensation, inclusive of commission.",
            "GB",
        ),
        ("Total cash compensation:\nUnited Kingdom: GBP 70,800–84,400 per year", "GB"),
        (
            "Total cash compensation (includes commission):\nUnited Kingdom: GBP 72k–86k per year",
            "GB",
        ),
        (
            "Total cash compensation, which includes performance bonuses:\n"
            "United Kingdom: GBP 72k–86k per year",
            "GB",
        ),
        (
            "Ireland: EUR 60k–65k per year. "
            "This figure is total cash compensation, which includes performance bonuses.",
            "IE",
        ),
        (
            "Ireland: EUR 68k–82k per year. "
            "This is total cash compensation, which includes performance bonuses.",
            "IE",
        ),
    ],
)
def test_total_cash_compensation_requires_review(description: str, country: str) -> None:
    result = _snapshot(description, country)
    assert result["status"] == "review"
    assert result["reason_code"] in {"unsupported_pay_syntax", "ambiguous_scope"}
    assert result["salary_bands"] == []


def test_base_salary_with_separate_allowance_stays_eligible() -> None:
    base = "United Kingdom: base salary GBP 71,400–83,400 per year"
    result = _snapshot(f"{base}. Equipment allowance: GBP 630 per year.", "GB")
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert (band["min"], band["max"], band["evidence"]) == (71400, 83400, base)


@pytest.mark.parametrize(
    "description",
    ["Includes commission on each sale.", "Includes an annual bonus based on delivery."],
)
def test_subjectless_ancillary_detail_does_not_qualify_base_salary(description: str) -> None:
    base = "Ireland: base salary EUR 58k–63k per year"
    result = _snapshot(f"{base}. {description}", "IE")
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert (band["min"], band["max"], band["evidence"]) == (58000, 63000, base)


@pytest.mark.parametrize(
    "other_sentence",
    [
        "What is total cash compensation?",
        "What is net pay?",
        "This is net new headcount for the Dublin office.",
        "This figure is net new headcount for the Dublin office.",
    ],
)
def test_unrelated_statement_does_not_qualify_base_salary(other_sentence: str) -> None:
    base = "Ireland: base salary EUR 58k–63k per year"
    result = _snapshot(f"{base}. {other_sentence}", "IE")
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert (band["min"], band["max"], band["evidence"]) == (58000, 63000, base)


@pytest.mark.parametrize(
    ("description", "country", "location", "level"),
    [
        ("Ontario:\nCAD 61 per hour", "CA", "Ontario", None),
        ("Tier Birch, Level 4:\nEUR 67k per year", "FR", "Tier Birch", "Level 4"),
    ],
)
def test_adjacent_explicit_heading_is_preserved_in_band(
    description: str, country: str, location: str, level: str | None
) -> None:
    result = _snapshot(description, country)
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert (band["location_label"], band["level_label"]) == (location, level)
    assert band["evidence"] in description


def test_unsupported_currency_suffix_is_review_when_pay_is_visible() -> None:
    result = _snapshot("France: 66 000 EUR per year", "FR")
    assert result["status"] == "review"
    assert result["salary_bands"] == []


def test_exact_structured_duplicate_of_net_pay_does_not_supply_base_pay() -> None:
    result = _snapshot(
        "France: EUR 2,940 per month (net)",
        "FR",
        structured_salary={
            "country": "FR",
            "min": 2940,
            "max": 2940,
            "currency": "EUR",
            "period": "monthly",
        },
    )
    assert result["status"] in {"review", "no_salary"}
    assert result["salary_bands"] == []
