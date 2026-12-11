"""Pure salary extraction under the provisional, invented-fixture policy.

The runner validates snapshot shape and structured salary types before calling
``extract``. This module reads no files and uses no model or external service.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Any

_COUNTRIES = {
    "australia": "AU",
    "belgium": "BE",
    "canada": "CA",
    "denmark": "DK",
    "finland": "FI",
    "france": "FR",
    "germany": "DE",
    "ireland": "IE",
    "netherlands": "NL",
    "norway": "NO",
    "portugal": "PT",
    "spain": "ES",
    "sweden": "SE",
    "switzerland": "CH",
    "united kingdom": "GB",
    "united states": "US",
}
_REGIONS = {"british columbia": ("CA", "British Columbia"), "ontario": ("CA", "Ontario")}
SUPPORTED_COUNTRIES = frozenset(_COUNTRIES.values())
SUPPORTED_CURRENCIES = frozenset({"AUD", "CAD", "CHF", "DKK", "EUR", "GBP", "NOK", "SEK", "USD"})
MONEY_MIN = Decimal("0.000001")
MONEY_MAX_EXCLUSIVE = Decimal("1e12")
MONEY_MAX_DECIMAL_PLACES = 6
_PERIODS = {
    "per year": "annual",
    "annually": "annual",
    "per month": "monthly",
    "par mois": "monthly",
    "per hour": "hourly",
    "hourly": "hourly",
}
SUPPORTED_PERIODS = frozenset(_PERIODS.values())
_TRANSLATE = str.maketrans({"\u00a0": " ", "\u202f": " ", "–": "-", "—": "-"})
_CLAUSES = re.compile(r"[;\r\n]+|\.(?=\s|$)")
_NAMED_TIER = re.compile(r"(Tier [^,:|]{1,80}),\s*(Level [0-9]{1,3})", re.IGNORECASE)
_ANCILLARY = re.compile(
    r"(?:(?:annual |performance )*bonus|ote|"
    r"(?:relocation|equipment|travel) allowance|commission|equity)\b",
    re.IGNORECASE,
)
_CUE = r"(?:base\s+pay|base\s+salary|salary|salaire|pay)"
_PAY_HEADERS = frozenset({"base pay", "base salary", "salary", "salaire", "pay"})
_NUM = r"[0-9]{1,15}(?:[ ,.][0-9]{1,15}){0,14}k?"
_CURRENCY = r"[A-Z]{3}|[$€£¥¤]"
_CURRENCY_MARKER = "|".join(sorted(SUPPORTED_CURRENCIES))
_ELIGIBLE = re.compile(
    rf"\b(?:base\s+pay|salary|salaire)\b|(?:\b(?:{_CURRENCY_MARKER})|[$€£¥¤])\s*[0-9]",
    re.IGNORECASE,
)
_NO_STATED_PAY = re.compile(
    r"no (?:base )?(?:salary|pay)(?: (?:is )?(?:stated|listed|disclosed|provided))?"
    r"|(?:salary|pay)(?: is)? not (?:stated|listed|disclosed|provided)",
    re.IGNORECASE,
)
_PAY = re.compile(
    rf"(?:(?:remote\s+)?{_CUE}\s+)?(?:(?P<side>up\s+to|from)\s+)?"
    rf"(?P<currency>{_CURRENCY})\s*(?P<lower>{_NUM})"
    rf"(?:\s*(?:-|to)\s*(?:(?P<other>{_CURRENCY})\s*)?(?P<upper>{_NUM}))?\s+"
    r"(?P<period>per\s+year|annually|per\s+month|par\s+mois|per\s+hour|hourly)"
    r"(?:\s+\([1-9][0-9]?\s+hours/week\))?",
    re.IGNORECASE,
)
_ENGLISH = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")
_FRENCH = re.compile(r"(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:,[0-9]+)?")

_Band = dict[str, Any]
_Tier = tuple[str | None, str | None, str | None]


class _Review(ValueError):
    """A fixed reason for withholding all bands from an ambiguous listing."""


def _amount(token: str, *, french: bool) -> Decimal:
    thousands = token.lower().endswith("k")
    if thousands:
        token = token[:-1]
    grammar = _FRENCH if french else _ENGLISH
    if not grammar.fullmatch(token) or sum(char.isdigit() for char in token) > 15:
        raise _Review("ambiguous_amount")
    token = token.replace(" ", "").replace(",", "." if french else "")
    amount = Decimal(token)
    sign, digits, exponent = amount.as_tuple()
    assert isinstance(exponent, int)
    if thousands:
        exponent += 3
        amount = Decimal((sign, digits, exponent))
    if exponent < -MONEY_MAX_DECIMAL_PLACES or not MONEY_MIN <= amount < MONEY_MAX_EXCLUSIVE:
        raise _Review("ambiguous_amount")
    return amount


def _scope(header: str, countries: list[str]) -> _Tier:
    folded = header.casefold()
    country = header if header in SUPPORTED_COUNTRIES else _COUNTRIES.get(folded)
    location = None
    if folded in _REGIONS:
        country, location = _REGIONS[folded]
    if country:
        if countries and country not in countries:
            raise _Review("conflicting_scope")
        return country, location, None

    named = _NAMED_TIER.fullmatch(header)
    if named:
        return None, named[1], named[2]
    if header or len(countries) != 1:
        raise _Review("ambiguous_scope")
    return countries[0], None, None


def _currency(match: re.Match[str]) -> str:
    currency = match["currency"].upper()
    if match["other"] and match["other"].upper() != currency:
        raise _Review("mixed_currency")
    if currency not in SUPPORTED_CURRENCIES:
        raise _Review("ambiguous_currency")
    return currency


def _text_band(match: re.Match[str], tier: _Tier, currency: str, evidence: str) -> _Band:
    unit = " ".join(match["period"].lower().split())
    lower = _amount(match["lower"], french=unit == "par mois")
    upper = lower
    if match["upper"]:
        upper = _amount(match["upper"], french=unit == "par mois")
        if match["side"] or lower > upper:
            raise _Review("ambiguous_amount")
    side = match["side"].lower() if match["side"] else None

    country, location, level = tier
    band: _Band = {
        "country": country,
        "min": None if side and side != "from" else lower,
        "max": None if side == "from" else upper,
        "currency": currency,
        "period": _PERIODS[unit],
        "source": "parsed_description",
        "evidence": evidence,
    }
    if location is not None:
        band["location_tier"] = location
    if level is not None:
        band["level"] = level
    return band


def _salary_values(band: _Band) -> tuple[Decimal | None, Decimal | None, str, str]:
    return band["min"], band["max"], band["currency"], band["period"]


def _bands(row: dict[str, Any]) -> list[_Band]:
    bands: dict[_Tier, _Band] = {}
    countries = row.get("countries", [])
    if structured := row.get("structured_salary"):
        country = structured["country"]
        if countries and country not in countries:
            raise _Review("conflicting_scope")
        bands[country, None, None] = {
            **{key: structured[key] for key in ("country", "min", "max", "currency", "period")},
            "source": "structured_salary",
            "evidence": "/structured_salary",
        }

    unresolved_table = False
    for part in _CLAUSES.split(row["description_text"]):
        evidence = part.strip()
        if not evidence:
            continue
        view = unicodedata.normalize("NFC", evidence).translate(_TRANSLATE)
        header, separator, text = view.partition(":")
        if not separator:
            header, text = "", view
        header, text = header.strip(), text.strip()
        has_table_delimiter = "|" in view
        unresolved_table = unresolved_table or has_table_delimiter

        pay_header = header.casefold() in _PAY_HEADERS
        if pay_header:
            header = ""
        if _ANCILLARY.match(text) or _ANCILLARY.fullmatch(header) or _NO_STATED_PAY.fullmatch(text):
            continue
        match = _PAY.fullmatch(text)
        if match is None and not pay_header and not _ELIGIBLE.search(text):
            continue
        if has_table_delimiter or (unresolved_table and not header):
            raise _Review("ambiguous_scope")
        if match is None:
            raise _Review("unsupported_pay_syntax")

        # Money ambiguity takes precedence over location inference for the same clause.
        currency = _currency(match)
        tier = _scope(header, countries)
        if header:
            # Non-pay prose and generic salary labels never resolve a table header.
            unresolved_table = False
        band = _text_band(match, tier, currency, evidence)
        country, location, level = tier
        key = (
            country,
            location.casefold() if location else None,
            level.casefold() if level else None,
        )
        previous = bands.get(key)
        if previous is None:
            bands[key] = band
        elif previous["source"] != "structured_salary" and _salary_values(
            previous
        ) != _salary_values(band):
            raise _Review("conflicting_bands")

    ordered_keys = sorted(bands, key=lambda tier: tuple(part or "" for part in tier))
    return [bands[key] for key in ordered_keys]


def extract(row: dict[str, Any]) -> dict[str, Any]:
    """Return one versioned prediction for a structurally validated snapshot."""
    reason: str | None
    try:
        bands = _bands(row)
    except _Review as error:
        status, reason, bands = "review", str(error), []
    else:
        status, reason = ("ok", None) if bands else ("no_salary", "no_eligible_pay")
    return {
        "schema_version": "1",
        "listing_id": row["listing_id"],
        "input_version": row["input_version"],
        "status": status,
        "reason_code": reason,
        "salary_bands": bands,
    }
