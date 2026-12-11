"""Pure salary extraction under the provisional, invented-fixture policy.

The runner validates snapshot shape and structured salary types before calling
``extract``. This module reads no files and uses no model or external service.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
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
_DOLLAR_CURRENCIES = {"AU": "AUD", "CA": "CAD", "US": "USD"}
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
    "per day": "daily",
    "daily": "daily",
    "per week": "weekly",
    "weekly": "weekly",
}
SUPPORTED_PERIODS = frozenset(_PERIODS.values())
_SCALE_EXPONENTS = {"k": 3, "m": 6}
_TRANSLATE = str.maketrans({"\u00a0": " ", "\u202f": " ", "–": "-", "—": "-"})
_CLAUSES = re.compile(r"[;\r\n]+|\.(?=\s|$)")
_NAMED_TIER = re.compile(r"(Tier [^,:|]{1,80}),\s*(Level [0-9]{1,3})", re.IGNORECASE)
_ANCILLARY = re.compile(
    r"(?:(?:annual |performance )*bonus|ote|stipends?|"
    r"(?:(?:relocation|equipment|travel|housing) )?allowances?|commissions?|equity)\b",
    re.IGNORECASE,
)
_NET_HEADING = re.compile(
    r"net(?:[- ]only)?(?:\s+(?:base\s+)?(?:salary|pay|compensation))?|take-home\s+pay",
    re.IGNORECASE,
)
_MINIMUM_PLUS = re.compile(r"minimum wage\s+(?:plus\b|\+)", re.IGNORECASE)
_RETRO_NONBASE = re.compile(
    r"(?:(?:this|that|the (?:stated|above) (?:amount|pay))\s+is\s+(?:net(?:\s+(?:only|pay))?|ote)"
    r"|(?:(?:this|that)(?:\s+(?:amount|pay))?\s+)?includes\s+"
    r"(?:(?:(?:annual|performance)\s+)?bonus|commission|equity))",
    re.IGNORECASE,
)
_CUE = r"(?:base\s+pay|base\s+salary|salary|salaire|pay)"
_PAY_HEADER = re.compile(rf"(?:(?P<basis>gross|net)\s+)?{_CUE}", re.IGNORECASE)
_SUMMARY_HEADER = re.compile(
    r"overall(?:\s+(?:salary|pay|summary))?(?:\s+range)?|salary\s+summary|untiered\s+summary",
    re.IGNORECASE,
)
_NUM = r"[0-9]{1,15}(?:[ ,.][0-9]{1,15}){0,14}[km]?"
_CURRENCY = r"[A-Z]{3}|[$€£¥¤]"
_CURRENCY_MARKER = "|".join(sorted(SUPPORTED_CURRENCIES))
_ELIGIBLE = re.compile(
    rf"\b(?:base\s+pay|salary|salaire)\b"
    rf"|(?:\b(?:{_CURRENCY_MARKER})|[$€£¥¤])\s*[0-9]"
    rf"|[0-9][km]?\s*(?:\b(?:{_CURRENCY_MARKER})\b|[$€£¥¤])",
    re.IGNORECASE,
)
_NO_STATED_PAY = re.compile(
    r"no (?:base )?(?:salary|pay)(?: (?:is )?(?:stated|listed|disclosed|provided))?"
    r"|(?:salary|pay)(?: is)? not (?:stated|listed|disclosed|provided)",
    re.IGNORECASE,
)
_PAY = re.compile(
    rf"(?:(?P<leading_basis>gross|net)\s+)?(?:(?:remote\s+)?{_CUE}:?\s+)?"
    r"(?:(?P<cue_basis>gross|net)\s+)?(?:(?P<side>up\s+to|from)\s+)?"
    rf"(?P<currency>{_CURRENCY})\s*(?P<lower>{_NUM})"
    rf"(?:\s*(?:-|to)\s*(?:(?P<other>{_CURRENCY})\s*)?(?P<upper>{_NUM}))?\s+"
    r"(?:(?P<amount_basis>gross|net)\s+)?"
    r"(?P<period>per\s+(?:year|month|hour|day|week)|par\s+mois|annually|hourly|daily|weekly)"
    r"(?:\s+(?P<trailing_basis>gross|net|\(gross\)|\(net\)))?"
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
    scale = _SCALE_EXPONENTS.get(token[-1].lower(), 0)
    if scale:
        token = token[:-1]
    grammar = _FRENCH if french else _ENGLISH
    if not grammar.fullmatch(token) or sum(char.isdigit() for char in token) > 15:
        raise _Review("ambiguous_amount")
    token = token.replace(" ", "").replace(",", "." if french else "")
    amount = Decimal(token)
    sign, digits, exponent = amount.as_tuple()
    assert isinstance(exponent, int)
    if scale:
        exponent += scale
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


def _currency(match: re.Match[str], country: str | None = None) -> str:
    currency = match["currency"].upper()
    other = match["other"].upper() if match["other"] else None
    if "$" in (currency, other):
        inferred = _DOLLAR_CURRENCIES.get(country or "")
        if inferred is None:
            raise _Review("ambiguous_currency")
        if currency == "$":
            currency = inferred
        if other == "$":
            other = inferred
    if other and other != currency:
        raise _Review("mixed_currency")
    if currency not in SUPPORTED_CURRENCIES:
        raise _Review("ambiguous_currency")
    return currency


def _scope_and_currency(
    match: re.Match[str], header: str, countries: list[str]
) -> tuple[_Tier, str]:
    if "$" not in match.group("currency", "other"):
        # Explicit currency does not borrow from or depend on the location's default.
        currency = _currency(match)
        return _scope(header, countries), currency

    try:
        tier = _scope(header, countries)
    except _Review as error:
        if str(error) == "ambiguous_scope":
            raise _Review("ambiguous_currency") from None
        raise
    return tier, _currency(match, tier[0])


def _is_net_only(match: re.Match[str], header: re.Match[str] | None) -> bool:
    markers = match.group("leading_basis", "cue_basis", "amount_basis", "trailing_basis")
    bases = {marker.strip("()").lower() for marker in markers if marker}
    if header and header["basis"]:
        bases.add(header["basis"].lower())
    if len(bases) > 1:
        raise _Review("unsupported_pay_syntax")
    return "net" in bases


def _text_band(match: re.Match[str], tier: _Tier, currency: str, evidence: str) -> _Band:
    unit = " ".join(match["period"].lower().split())
    lower = _amount(match["lower"], french=unit == "par mois")
    upper = lower
    if upper_token := match["upper"]:
        upper = _amount(upper_token, french=unit == "par mois")
        if match["side"] or lower > upper:
            raise _Review("ambiguous_amount")
        upper_scale = _SCALE_EXPONENTS.get(upper_token[-1].lower(), 0)
        if upper_scale and match["lower"][-1].lower() not in _SCALE_EXPONENTS:
            sign, digits, exponent = upper.as_tuple()
            assert isinstance(exponent, int)
            # An omitted lower suffix can support two non-descending ranges.
            if lower <= Decimal((sign, digits, exponent - upper_scale)):
                raise _Review("ambiguous_amount")
    side = match["side"].lower() if match["side"] else None

    country, location, level = tier
    return {
        "country": country,
        "min": None if side and side != "from" else lower,
        "max": None if side == "from" else upper,
        "currency": currency,
        "period": _PERIODS[unit],
        "source": "parsed_description",
        "evidence": evidence,
        "location_label": location,
        "level_label": level,
    }


def _salary_values(band: _Band) -> tuple[Decimal | None, Decimal | None, str, str]:
    return band["min"], band["max"], band["currency"], band["period"]


def _clause_spans(text: str) -> Iterator[tuple[int, int]]:
    start = 0
    for delimiter in _CLAUSES.finditer(text):
        yield start, delimiter.start()
        start = delimiter.end()
    yield start, len(text)


def _nonbase_heading(heading: str) -> bool:
    return bool(
        _ANCILLARY.fullmatch(heading)
        or _NET_HEADING.fullmatch(heading)
        or _MINIMUM_PLUS.match(heading)
    )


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
            "location_label": None,
            "level_label": None,
        }

    unresolved_table = False
    saw_untiered_summary = False
    saw_explicit_tier = False
    corroborated_net = False
    corroborated_base = False
    different_base = False
    description = row["description_text"]
    clauses = [
        (start, end) for start, end in _clause_spans(description) if description[start:end].strip()
    ]
    pending_heading: tuple[str, int] | None = None
    heading_interrupted = False
    for index, (start, end) in enumerate(clauses):
        evidence = description[start:end].strip()
        view = unicodedata.normalize("NFC", evidence).translate(_TRANSLATE)
        header, separator, text = view.partition(":")
        if not separator:
            header, text = "", view
        header, text = header.strip(), text.strip()
        has_table_delimiter = "|" in view
        unresolved_table = unresolved_table or has_table_delimiter

        if (header and not text) or (
            not separator
            and (
                _ANCILLARY.fullmatch(view)
                or _NET_HEADING.fullmatch(view)
                or (_MINIMUM_PLUS.match(view) and not _ELIGIBLE.search(view))
            )
        ):
            heading = header or view
            new_pay_header = _PAY_HEADER.fullmatch(heading)
            if pending_heading and (
                _nonbase_heading(pending_heading[0])
                or (new_pay_header and not new_pay_header["basis"])
            ):
                heading_interrupted = True
            else:
                pending_heading = (heading, start)
                heading_interrupted = False
            continue

        pay_header = _PAY_HEADER.fullmatch(header)
        if pay_header:
            header = ""
        if _ANCILLARY.match(text) or _ANCILLARY.fullmatch(header):
            # A clause opening with ancillary pay can still contain an explicit base offer.
            if re.search(r"\b(?:base (?:salary|pay)|gross (?:salary|pay))\b", text, re.IGNORECASE):
                raise _Review("unsupported_pay_syntax")
            heading_interrupted = pending_heading is not None
            continue
        if _NO_STATED_PAY.fullmatch(text):
            heading_interrupted = pending_heading is not None
            continue
        match = _PAY.fullmatch(text)
        if match is None and not pay_header and not _ELIGIBLE.search(text):
            heading_interrupted = pending_heading is not None
            continue
        attached_header = ""
        if pending_heading:
            attached_header, heading_start = pending_heading
            pending_heading = None
            if heading_interrupted:
                if not header or _nonbase_heading(attached_header):
                    raise _Review("ambiguous_scope")
                attached_header = ""
            elif not header:
                evidence = description[heading_start:end].strip()

        if _MINIMUM_PLUS.match(attached_header) or _MINIMUM_PLUS.match(header or text):
            raise _Review("unsupported_pay_syntax")
        if _ANCILLARY.fullmatch(attached_header):
            if pay_header or re.match(r"(?:gross\s+|base\s+(?:pay|salary))", text, re.IGNORECASE):
                raise _Review("unsupported_pay_syntax")
            continue

        attached_pay_header = _PAY_HEADER.fullmatch(attached_header)
        if (
            not header
            and attached_header
            and not (attached_pay_header or _NET_HEADING.fullmatch(attached_header))
        ):
            header = attached_header
        pay_header = pay_header or attached_pay_header
        net_header = bool(_NET_HEADING.fullmatch(header) or _NET_HEADING.fullmatch(attached_header))
        if _NET_HEADING.fullmatch(header):
            header = ""
        if match and (_is_net_only(match, pay_header) or net_header):
            if structured:
                try:
                    net_tier, net_currency = _scope_and_currency(match, header, countries)
                    net_band = _text_band(match, net_tier, net_currency, evidence)
                except _Review:
                    pass
                else:
                    if net_tier == (structured["country"], None, None) and _salary_values(
                        net_band
                    ) == _salary_values(structured):
                        corroborated_net = True
            continue
        if has_table_delimiter or (unresolved_table and not header):
            raise _Review("ambiguous_scope")
        if match is None:
            raise _Review("unsupported_pay_syntax")
        if _SUMMARY_HEADER.fullmatch(header):
            saw_untiered_summary = True
            continue

        if index + 1 < len(clauses):
            following_start, following_end = clauses[index + 1]
            if _RETRO_NONBASE.fullmatch(description[following_start:following_end].strip()):
                raise _Review("unsupported_pay_syntax")

        tier, currency = _scope_and_currency(match, header, countries)
        if header:
            # Non-pay prose and generic salary labels never resolve a table header.
            unresolved_table = False
        band = _text_band(match, tier, currency, evidence)
        if header:
            saw_explicit_tier = True
        country, location, level = tier
        key = (
            country,
            location.casefold() if location else None,
            level.casefold() if level else None,
        )
        previous = bands.get(key)
        if previous is None:
            bands[key] = band
        elif previous["source"] == "structured_salary":
            if _salary_values(previous) == _salary_values(band):
                corroborated_base = True
            else:
                different_base = True
        elif _salary_values(previous) != _salary_values(band):
            raise _Review("conflicting_bands")

    if structured and corroborated_net and not corroborated_base:
        if different_base:
            raise _Review("conflicting_bands")
        del bands[structured["country"], None, None]
    if saw_untiered_summary and not saw_explicit_tier:
        raise _Review("ambiguous_scope")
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
