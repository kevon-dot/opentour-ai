"""Invented regression cases for raw structured fallback and its evidence."""

from decimal import Decimal
from typing import Any

import pytest
from opentour_cell.pilot.salary_rules import (
    DEFAULT_VOCABULARY,
    extract,
    normalized_structured_bands,
)

_NO_BASE_PAY = "Maintain the community observatory and report findings every Friday."
_LEVER = {
    "currency": "GBP",
    "min": Decimal("18.1751250370"),
    "max": None,
    "interval": "per-hour-wage",
}
_SCHEMA = {
    "@type": "MonetaryAmount",
    "currency": "EUR",
    "value": {
        "@type": "QuantitativeValue",
        "value": 471,
        "unitText": "DAY",
    },
}
_SMARTRECRUITERS = {"currency": "CHF", "min": None, "max": 1463, "period": "WEEKLY"}
_ASHBY_COMPONENT = {
    "compensationType": "Salary",
    "interval": "1 MONTH",
    "currencyCode": "CAD",
    "minValue": 6200,
    "maxValue": 6890,
}
_ASHBY = {"summaryComponents": [_ASHBY_COMPONENT]}


def _listing(
    pay: object,
    *,
    description: str = _NO_BASE_PAY,
    countries: tuple[str, ...] = ("GB",),
) -> dict[str, Any]:
    return {
        "listing_id": "invented-vendor-listing",
        "input_version": "b" * 64,
        "title": "Observatory support",
        "description_text": description,
        "location_text": None,
        "countries": list(countries),
        "structured_salary": pay,
    }


@pytest.mark.parametrize(
    "pay, wrapper, countries, amount, currency, period, path",
    [
        (
            _LEVER,
            "salaryRange",
            ("GB", "GB"),
            (Decimal("18.1751250370"), None),
            "GBP",
            "hourly",
            "",
        ),
        (_SCHEMA, "baseSalary", ("FR",), (471, 471), "EUR", "daily", "/value"),
        (
            _SMARTRECRUITERS,
            "compensation",
            ("CH",),
            (None, 1463),
            "CHF",
            "weekly",
            "",
        ),
        (_ASHBY, "compensation", ("CA",), (6200, 6890), "CAD", "monthly", "/summaryComponents/0"),
    ],
)
@pytest.mark.parametrize("wrapped", [False, True])
def test_documented_pay_shapes_preserve_native_amount_and_source(
    pay: dict[str, Any],
    wrapper: str,
    countries: tuple[str, ...],
    amount: tuple[Decimal | int | None, Decimal | int | None],
    currency: str,
    period: str,
    path: str,
    wrapped: bool,
) -> None:
    row = _listing({wrapper: pay} if wrapped else pay, countries=countries)
    result = extract(row)
    assert result["status"] == "ok"
    (band,) = result["salary_bands"]
    assert band == {
        "country": countries[0],
        "min": amount[0],
        "max": amount[1],
        "currency": currency,
        "period": period,
        "source": "structured",
        "evidence": "/structured_salary" + (f"/{wrapper}" if wrapped else "") + path,
        "location_label": None,
        "level_label": None,
    }
    assert all(isinstance(band[x], Decimal) for x in ("min", "max") if band[x] is not None)
    assert result["salary_bands"] == normalized_structured_bands(row, DEFAULT_VOCABULARY)
    assert result == extract(row)


def test_ashby_uses_specific_tiers_and_ignores_summary_and_ancillary_components() -> None:
    result = extract(
        _listing(
            {
                "compensation": {
                    "compensationTiers": [
                        {
                            "title": "Ontario",
                            "components": [
                                {"compensationType": "Bonus", "minValue": Decimal("100.50")},
                                _ASHBY_COMPONENT,
                            ],
                        },
                        {
                            "title": "British Columbia",
                            "components": [
                                {
                                    **_ASHBY_COMPONENT,
                                    "interval": "1 WEEK",
                                    "minValue": 1245,
                                    "maxValue": 1490,
                                },
                            ],
                        },
                    ],
                    "summaryComponents": [{**_ASHBY_COMPONENT, "minValue": 1300, "maxValue": 7190}],
                },
            },
            countries=("CA",),
        )
    )
    assert result["status"] == "ok"
    assert [
        (band["location_label"], band["min"], band["max"], band["period"], band["evidence"])
        for band in result["salary_bands"]
    ] == [
        (
            "British Columbia",
            1245,
            1490,
            "weekly",
            "/structured_salary/compensation/compensationTiers/1/components/0",
        ),
        (
            "Ontario",
            6200,
            6890,
            "monthly",
            "/structured_salary/compensation/compensationTiers/0/components/1",
        ),
    ]


def test_ashby_equal_amounts_in_two_explicit_levels_remain_two_bands() -> None:
    result = extract(
        _listing(
            {
                "compensationTiers": [
                    {"title": "Level 5", "components": [_ASHBY_COMPONENT]},
                    {"title": "Level 6", "components": [_ASHBY_COMPONENT]},
                ]
            },
            countries=("CA",),
        )
    )
    assert result["status"] == "ok"
    assert [
        (band["country"], band["level_label"], band["min"], band["max"])
        for band in result["salary_bands"]
    ] == [("CA", "Level 5", 6200, 6890), ("CA", "Level 6", 6200, 6890)]


def test_unknown_or_bad_structured_data_cannot_override_text_or_add_a_tier() -> None:
    description = "Germany: EUR 57,125 to 68,375 per year. UK: GBP 3,825 per month."
    expected = extract(_listing(None, description=description, countries=("GB", "DE")))
    assert expected["status"] == "ok"
    assert [
        (band["country"], band["min"], band["period"], band["source"])
        for band in expected["salary_bands"]
    ] == [
        ("DE", 57125, "annual", "parsed_description"),
        ("GB", 3825, "monthly", "parsed_description"),
    ]
    for pay in (
        {"salaryRange": {"wrong": "shape"}},
        {"compensationTiers": [{"title": "France", "components": [_ASHBY_COMPONENT]}]},
    ):
        assert extract(_listing(pay, description=description, countries=("GB", "DE"))) == expected


def test_unknown_currency_in_explicit_text_does_not_use_structured_fallback() -> None:
    result = extract(
        _listing(
            _LEVER,
            description="United Kingdom: $560 to $720 per week",
        )
    )
    assert result["status"] == "review"
    assert result["reason_code"] == "ambiguous_currency"
    assert not result["salary_bands"]


def test_ambiguous_explicit_tier_does_not_leak_clear_or_structured_bands() -> None:
    result = extract(
        _listing(
            _LEVER,
            countries=("GB", "CH"),
            description="UK: GBP 630 per week. Base pay $600 to $700 per week.",
        )
    )
    assert result["status"] == "review"
    assert not result["salary_bands"]


def test_source_identical_net_pay_does_not_become_base_pay() -> None:
    row = _listing(
        {"min": 719, "max": 719, "currency": "CHF", "period": "WEEKLY"},
        description="Switzerland: CHF 719 per week (net)",
        countries=("CH",),
    )
    assert extract(row)["status"] == "no_salary"
    row["description_text"] += ". Switzerland: CHF 743 per week (gross)"
    (band,) = extract(row)["salary_bands"]
    assert (band["source"], band["min"]) == ("parsed_description", 743)


@pytest.mark.parametrize(
    ("pay", "countries", "reason"),
    [
        (_SCHEMA, ("GB", "FR"), "ambiguous_scope"),
        (_SCHEMA, (), "ambiguous_scope"),
        ({**_LEVER, "interval": "bi-week-salary"}, ("GB",), "unsupported_structured_period"),
        ({**_LEVER, "min": True}, ("GB",), "ambiguous_amount"),
        ({**_LEVER, "min": "425.50"}, ("GB",), "ambiguous_amount"),
        ({**_LEVER, "min": 0}, ("GB",), "ambiguous_amount"),
        ({**_LEVER, "min": 12, "max": 11}, ("GB",), "ambiguous_amount"),
        ({**_LEVER, "min": None}, ("GB",), "ambiguous_amount"),
        ({**_LEVER, "currency": "GBp"}, ("GB",), "ambiguous_currency"),
        ({"salaryRange": _LEVER, "baseSalary": _SCHEMA}, ("GB",), "unsupported_structured_salary"),
        ({"maxValue": 4400}, ("GB",), "unsupported_structured_salary"),
        (
            {"currency": "EUR", "value": {"value": 472, "minValue": 460, "unitText": "DAY"}},
            ("FR",),
            "ambiguous_amount",
        ),
    ],
)
def test_malformed_or_ambiguous_vendor_pay_requires_review(
    pay: object, countries: tuple[str, ...], reason: str
) -> None:
    result = extract(_listing(pay, countries=countries))
    assert result["status"] == "review"
    assert result["reason_code"] == reason
    assert not result["salary_bands"]


def test_ashby_excludes_bonus_or_equity_without_a_salary_component() -> None:
    result = extract(
        _listing({"summaryComponents": [{"compensationType": "EquityPercentage", "minValue": 0}]})
    )
    assert result["status"] == "no_salary"
    assert not result["salary_bands"]
