"""Read the captured salary fields from documented vendor posting shapes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_ROOT = "/structured_salary"
_LEVER_PERIODS = {
    "per-hour-wage": "hourly",
    "per-day-wage": "daily",
    "per-week-salary": "weekly",
    "per-month-salary": "monthly",
    "per-year-salary": "annual",
}
_SCHEMA_PERIODS = {
    "HOUR": "hourly",
    "DAY": "daily",
    "WEEK": "weekly",
    "MONTH": "monthly",
    "YEAR": "annual",
}
_ASHBY_PERIODS = {f"1 {unit}": period for unit, period in _SCHEMA_PERIODS.items()}
_SMARTRECRUITERS_PERIODS = {
    "HOURLY": "hourly",
    "DAILY": "daily",
    "WEEKLY": "weekly",
    "MONTHLY": "monthly",
    "YEARLY": "annual",
}
_NORMALIZED_KEYS = {"country", "min", "max", "currency", "period"}
_WRAPPERS = ("salaryRange", "compensation", "baseSalary")


class StructuredSalaryError(ValueError):
    """The captured salary is present but cannot be used safely."""


@dataclass(frozen=True)
class CapturedBand:
    """A vendor band before common country, currency and amount validation."""

    lower: object
    upper: object
    currency: object
    period: object
    evidence: str
    tier_title: str | None = None
    country: object = None


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise StructuredSalaryError("unsupported_structured_salary")
    return value


def _array(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise StructuredSalaryError("unsupported_structured_salary")
    return value


def _period(value: object, periods: dict[str, str]) -> str:
    if not isinstance(value, str) or value not in periods:
        raise StructuredSalaryError("unsupported_structured_period")
    return periods[value]


def _lever(pay: dict[str, Any], path: str) -> list[CapturedBand]:
    return [
        CapturedBand(
            pay.get("min"),
            pay.get("max"),
            pay.get("currency"),
            _period(pay.get("interval"), _LEVER_PERIODS),
            path,
        )
    ]


def _smartrecruiters(pay: dict[str, Any], path: str) -> list[CapturedBand]:
    return [
        CapturedBand(
            pay.get("min"),
            pay.get("max"),
            pay.get("currency"),
            _period(pay.get("period"), _SMARTRECRUITERS_PERIODS),
            path,
        )
    ]


def _schema(pay: dict[str, Any], path: str) -> list[CapturedBand]:
    measure = _object(pay.get("value"))
    if pay.get("@type", "MonetaryAmount") != "MonetaryAmount" or (
        measure.get("@type", "QuantitativeValue") != "QuantitativeValue"
    ):
        raise StructuredSalaryError("unsupported_structured_salary")
    point = measure.get("value")
    lower, upper = measure.get("minValue"), measure.get("maxValue")
    if point is not None:
        if lower is not None or upper is not None:
            raise StructuredSalaryError("ambiguous_amount")
        lower = upper = point
    return [
        CapturedBand(
            lower,
            upper,
            pay.get("currency"),
            _period(measure.get("unitText"), _SCHEMA_PERIODS),
            f"{path}/value",
        )
    ]


def _ashby_components(value: object, path: str, title: str | None) -> list[CapturedBand]:
    bands = []
    for index, item in enumerate(_array(value)):
        component = _object(item)
        kind = component.get("compensationType")
        if not isinstance(kind, str):
            raise StructuredSalaryError("unsupported_structured_salary")
        if kind == "Salary":
            bands.append(
                CapturedBand(
                    component.get("minValue"),
                    component.get("maxValue"),
                    component.get("currencyCode"),
                    _period(component.get("interval"), _ASHBY_PERIODS),
                    f"{path}/{index}",
                    tier_title=title,
                )
            )
    return bands


def _ashby(pay: dict[str, Any], path: str) -> list[CapturedBand]:
    tiers = _array(pay.get("compensationTiers", []))
    if not tiers:
        return _ashby_components(
            pay.get("summaryComponents", []), f"{path}/summaryComponents", None
        )

    # A summary can combine distinct tiers. Use the original tier components.
    bands = []
    for index, item in enumerate(tiers):
        tier = _object(item)
        title = tier.get("title")
        if title is not None and (
            not isinstance(title, str)
            or not title
            or title != title.strip()
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in title)
        ):
            raise StructuredSalaryError("ambiguous_scope")
        bands.extend(
            _ashby_components(
                tier.get("components"), f"{path}/compensationTiers/{index}/components", title
            )
        )
    return bands


def _compensation(pay: dict[str, Any], path: str) -> list[CapturedBand]:
    if {"compensationTiers", "summaryComponents"} & pay.keys():
        return _ashby(pay, path)
    return _smartrecruiters(pay, path)


def captured_salary_bands(value: object) -> list[CapturedBand]:
    """Read either a captured field value or its documented enclosing property."""
    if value is None:
        return []
    pay = _object(value)
    wrappers = [key for key in _WRAPPERS if key in pay]
    if len(wrappers) > 1:
        raise StructuredSalaryError("unsupported_structured_salary")
    if wrappers:
        key = wrappers[0]
        nested = _object(pay[key])
        path = f"{_ROOT}/{key}"
        return {"salaryRange": _lever, "compensation": _compensation, "baseSalary": _schema}[key](
            nested, path
        )
    if pay.keys() == _NORMALIZED_KEYS:
        if pay["country"] is None:
            raise StructuredSalaryError("ambiguous_scope")
        return [
            CapturedBand(
                pay["min"],
                pay["max"],
                pay["currency"],
                pay["period"],
                _ROOT,
                country=pay["country"],
            )
        ]
    # The export intentionally has no provider ID. Recognize native field shapes.
    indicators = {
        "ashby": bool({"compensationTiers", "summaryComponents"} & pay.keys()),
        "lever": "interval" in pay,
        "schema": "value" in pay,
        "smartrecruiters": "period" in pay,
    }
    if sum(indicators.values()) != 1:
        raise StructuredSalaryError("unsupported_structured_salary")
    adapter = {
        "ashby": _ashby,
        "lever": _lever,
        "schema": _schema,
        "smartrecruiters": _smartrecruiters,
    }
    return adapter[next(name for name, present in indicators.items() if present)](pay, _ROOT)
