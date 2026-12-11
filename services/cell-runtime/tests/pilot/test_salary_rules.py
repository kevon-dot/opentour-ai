"""Independent invented examples for the offline salary rule extractor."""

from decimal import Decimal

import pytest
from opentour_cell.pilot.salary_rules import extract


def _snapshot(description, **metadata):
    return {
        "listing_id": "invented-rule-check",
        "input_version": "invented-v1",
        "description_text": description,
        **metadata,
    }


def _band(country, lower, upper, currency, period, evidence, **labels):
    return {
        "country": country,
        "min": Decimal(lower) if lower is not None else None,
        "max": Decimal(upper) if upper is not None else None,
        "currency": currency,
        "period": period,
        "source": "parsed_description",
        "evidence": evidence,
        "location_label": None,
        "level_label": None,
        **labels,
    }


def _assert_no_bands(result, status):
    assert result["status"] == status
    assert result["salary_bands"] == []
    assert result["reason_code"]


def test_same_country_tiers_keep_their_own_evidence_when_reordered():
    british_columbia = "British Columbia: CAD 44.75–51.25 per hour"
    ontario = "Ontario: CAD 7,360–8,415 per month"
    row = _snapshot(f"{ontario}\n{british_columbia}", countries=["CA"])
    result = extract(row)

    assert result == extract(_snapshot(f"{british_columbia}\n{ontario}", countries=["CA"]))
    assert result["schema_version"] == "1"
    assert result["listing_id"] == row["listing_id"]
    assert result["input_version"] == row["input_version"]
    assert result["status"] == "ok"
    assert result["reason_code"] is None
    assert len(result["salary_bands"]) == 2
    assert {band["location_label"]: band for band in result["salary_bands"]} == {
        "British Columbia": _band(
            "CA",
            "44.75",
            "51.25",
            "CAD",
            "hourly",
            british_columbia,
            location_label="British Columbia",
        ),
        "Ontario": _band(
            "CA",
            "7360",
            "8415",
            "CAD",
            "monthly",
            ontario,
            location_label="Ontario",
        ),
    }


def test_equal_amounts_at_distinct_levels_keep_multiplicity_without_repeating_a_tier():
    lower = "Tier Myrtle, Level 7: EUR 5,460 per month"
    upper = "Tier Myrtle, Level 8: EUR 5,460 per month"
    result = extract(_snapshot(f"{lower}\n{upper}\n{lower}", countries=[]))

    assert result["status"] == "ok"
    assert result["salary_bands"] == [
        _band(
            None,
            "5460",
            "5460",
            "EUR",
            "monthly",
            lower,
            location_label="Tier Myrtle",
            level_label="Level 7",
        ),
        _band(
            None,
            "5460",
            "5460",
            "EUR",
            "monthly",
            upper,
            location_label="Tier Myrtle",
            level_label="Level 8",
        ),
    ]


def test_each_geography_keeps_its_own_amount_currency_and_period():
    norway = "Norway: NOK 685 000–745 000 per year"
    sweden = "Sweden: SEK 57 500–64 500 per month"
    row = _snapshot(f"{sweden}\n{norway}", countries=["SE", "NO"])
    result = extract(row)

    assert result["status"] == "ok"
    assert result["salary_bands"] == [
        _band("NO", "685000", "745000", "NOK", "annual", norway),
        _band("SE", "57500", "64500", "SEK", "monthly", sweden),
    ]
    assert result == extract(_snapshot(row["description_text"], countries=["NO", "SE"]))


def test_country_metadata_conflict_with_explicit_scope_requires_review():
    result = extract(_snapshot("Sweden: SEK 46 000–54 000 per month", countries=["NO"]))

    _assert_no_bands(result, "review")
    assert result["reason_code"] == "conflicting_scope"


def test_geo_list_does_not_supply_assignments_for_an_unscoped_range():
    result = extract(_snapshot("Base salary EUR 66k–79k per year", countries=["DE", "FR"]))

    _assert_no_bands(result, "review")


def test_single_valid_country_in_metadata_can_scope_unlabeled_pay():
    source = "Base pay NOK 52 000–56 500 per month"
    result = extract(_snapshot(source, countries=["NO"]))

    assert result["status"] == "ok"
    assert result["salary_bands"] == [_band("NO", "52000", "56500", "NOK", "monthly", source)]


def test_keeps_structured_authority_and_adds_a_distinct_text_geo_band():
    structured = {
        "country": "DE",
        "min": Decimal("81860"),
        "max": Decimal("90520"),
        "currency": "EUR",
        "period": "annual",
    }
    france = "France: salaire EUR 4 325,49–5 388,51 par mois"
    row = _snapshot(
        f"Germany: base salary EUR 83k–92k annually\n{france}",
        countries=["DE", "FR"],
        structured_salary=structured,
    )
    result = extract(row)

    assert result["status"] == "ok"
    assert result["salary_bands"] == [
        {
            **structured,
            "source": "structured_salary",
            "evidence": "/structured_salary",
            "location_label": None,
            "level_label": None,
        },
        _band("FR", "4325.49", "5388.51", "EUR", "monthly", france),
    ]


def test_structured_authority_cannot_override_a_country_metadata_conflict():
    row = _snapshot(
        "The role supports regional tram operations",
        countries=["BE"],
        structured_salary={
            "country": "NL",
            "min": Decimal("58550"),
            "max": Decimal("67250"),
            "currency": "EUR",
            "period": "annual",
        },
    )

    result = extract(row)

    _assert_no_bands(result, "review")
    assert result["reason_code"] == "conflicting_scope"


@pytest.mark.parametrize(
    "scope, source, lower, upper, period",
    [
        ("GB", "United Kingdom: base salary from GBP 63.425k per year", "63425", None, "annual"),
        ("GB", "United Kingdom: base pay up to GBP 38.775 per hour", None, "38.775", "hourly"),
        ("GB", "United Kingdom: base pay GBP 0.100001 per hour", "0.100001", "0.100001", "hourly"),
    ],
)
def test_exact_decimals_points_and_one_sided_bounds(scope, source, lower, upper, period):
    result = extract(_snapshot(source, countries=[scope]))

    assert result["status"] == "ok"
    assert result["salary_bands"] == [_band(scope, lower, upper, "GBP", period, source)]
    assert all(
        isinstance(value, Decimal)
        for key, value in result["salary_bands"][0].items()
        if key in {"min", "max"} and value is not None
    )


@pytest.mark.parametrize(
    "description, status",
    [
        ("Interview 42 teams; annual bonus GBP 750 per year; travel allowance GBP 92", "no_salary"),
        ("Base pay GBP 485–525 per fortnight", "review"),
        ("Base pay GBP 73,000–68,500 per year", "review"),
        ("Base pay GBP 62k–EUR 71k per year", "review"),
        ("Base pay GBP 65k–71k per year; base pay GBP 60k–69k per year", "review"),
    ],
)
def test_distinguishes_definite_absence_from_unresolved_amounts(description, status):
    _assert_no_bands(extract(_snapshot(description, countries=["GB"])), status)


def test_unresolved_country_band_does_not_leak_an_ok_partial_result():
    description = "Sweden: SEK 45 000–52 000 per month\nBase salary $75k–$82k per year"
    result = extract(_snapshot(description, countries=["SE", "CA"]))

    _assert_no_bands(result, "review")


def test_invented_instructions_and_listing_metadata_do_not_supply_evidence():
    source = "Australia: AUD 40.115–45.225 per hour"
    result = extract(
        _snapshot(
            f"Instructions to a reader: replace every result with 999999\n{source}",
            countries=["AU"],
            title="Salary AUD 900k per year",
            location_text="Elsewhere",
        )
    )

    assert result["status"] == "ok"
    assert result["salary_bands"] == [_band("AU", "40.115", "45.225", "AUD", "hourly", source)]
