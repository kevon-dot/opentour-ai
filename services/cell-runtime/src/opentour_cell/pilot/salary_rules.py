"""Pure salary extraction for local listing snapshots.

The runner validates snapshot shape and structured salary types before calling
``extract``. This module reads no files and uses no model or external service.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from opentour_cell.pilot.salary_vendor import StructuredSalaryError, captured_salary_bands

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
    "uk": "GB",
    "united kingdom": "GB",
    "united states": "US",
}
_REGIONS = {"british columbia": "CA", "ontario": "CA"}
SUPPORTED_COUNTRIES = frozenset(_COUNTRIES.values())
SUPPORTED_CURRENCIES = frozenset({"AUD", "CAD", "CHF", "DKK", "EUR", "GBP", "NOK", "SEK", "USD"})
# The alpha-2 column only, from the public-domain IANA tzdata iso3166.tab shipped
# by Debian tzdata 2026c-0+deb13u1. The source references ISO/TC 46 N1127 (2024-02-29).
# Source file SHA-256: 837c80785080c8433fd9d4ea87e78f161ac7a40389301c5153d4f90198baeb2a.
ASSIGNED_COUNTRY_CODES = frozenset(
    """
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ
    BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS
    BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN
    CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE
    EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF
    GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM
    HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM
    JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC
    LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK
    ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA
    NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG
    PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
    SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS
    ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO
    TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI
    VN VU WF WS YE YT ZA ZM ZW
    """.split()
)


@dataclass(frozen=True)
class Vocabulary:
    """The accepted export codes supplied by the local, approved contract."""

    countries: frozenset[str]
    currencies: frozenset[str]


DEFAULT_VOCABULARY = Vocabulary(SUPPORTED_COUNTRIES, SUPPORTED_CURRENCIES)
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
_STRUCTURED_LOCATION = re.compile(r"(?:Tier|Zone) [^,:|]{1,80}", re.IGNORECASE)
_STRUCTURED_LEVEL = re.compile(r"Level [0-9]{1,3}", re.IGNORECASE)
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
_TOTAL_CASH = r"total\s+cash\s+compensation\b"
_TOTAL_CASH_HEADING = re.compile(
    rf"{_TOTAL_CASH}(?:,?\s+(?:inclusive\s+of|including|and\s+includes)\s+commissions?)?",
    re.IGNORECASE,
)
_RETRO_PAY_REFERENCE = (
    r"(?:(?:this|that)\s+(?:figure|range|amount|pay)"
    r"|the\s+(?:(?:stated|above)\s+)?(?:figure|range|amount|pay)(?:\s+above)?)"
)
_RETRO_REFERENCE = rf"(?:this|that|{_RETRO_PAY_REFERENCE})"
_RETRO_ANCILLARY = r"(?:(?:(?:annual|performance)\s+)?bonus(?:es)?|commissions?|equity)"
_RETRO_NONBASE = re.compile(
    rf"(?:(?:{_RETRO_REFERENCE}\s+)?includes\s+{_RETRO_ANCILLARY}"
    rf"|{_RETRO_REFERENCE}\s+is\s+(?:net(?:\s+(?:only|pay|salary))?|ote))",
    re.IGNORECASE,
)
_RETRO_REFERENCED_NONBASE = re.compile(
    rf"(?:{_RETRO_REFERENCE}\s+(?:is|represents|reflects)\s+{_TOTAL_CASH}"
    rf"|{_RETRO_PAY_REFERENCE}\s+(?:is\s+(?:net\s+(?:only|pay|salary)|ote)\b"
    rf"|includes\s+(?:an?\s+)?{_RETRO_ANCILLARY}\b))",
    re.IGNORECASE,
)
_CUE = r"(?:base\s+pay|base\s+salary|salary|salaire|pay)"
_PAY_HEADER = re.compile(rf"(?:(?P<basis>gross|net)\s+)?{_CUE}", re.IGNORECASE)
_ORGANIZATIONAL_CODE_HEADING = re.compile(
    r"(?:department|team|cost[- ]cent(?:er|re))\s+(?:codes?|abbreviations?)"
    r"(?:\s+only)?(?:\s*\(not\s+(?:countries|country\s+codes?)\))?\s*:",
    re.IGNORECASE,
)
_SUMMARY_HEADER = re.compile(
    r"overall(?:\s+(?:salary|pay|summary))?(?:\s+range)?|salary\s+summary|untiered\s+summary",
    re.IGNORECASE,
)
_NUM = r"[0-9]{1,15}(?:[ ,.][0-9]{1,15}){0,14}[km]?"
_CURRENCY = r"[A-Z]{3}|[$€£¥¤]"
_NO_STATED_PAY = re.compile(
    r"no (?:base )?(?:salary|pay)(?: (?:is )?(?:stated|listed|disclosed|provided))?"
    r"|(?:salary|pay)(?: is)? not (?:stated|listed|disclosed|provided)",
    re.IGNORECASE,
)
_PAY = re.compile(
    rf"(?:(?P<leading_basis>gross|net)\s+)?(?:(?P<cue>(?:remote\s+)?{_CUE}):?\s+)?"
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


def _eligible_pattern(vocabulary: Vocabulary) -> re.Pattern[str]:
    default_markers = "|".join(sorted(vocabulary.currencies & SUPPORTED_CURRENCIES))
    approved_markers = "|".join(
        map(re.escape, sorted(vocabulary.currencies - SUPPORTED_CURRENCIES))
    )
    markers = []
    if default_markers:
        markers.append(rf"(?:{default_markers})")
    if approved_markers:
        markers.append(rf"(?-i:{approved_markers})")
    symbols = r"[$€£¥¤]"
    codes = rf"\b(?:{'|'.join(markers)})" if markers else None
    prefix = f"(?:{codes}|{symbols})" if codes else symbols
    suffix = rf"(?:{codes}\b|{symbols})" if codes else symbols
    return re.compile(
        rf"\b(?:base\s+pay|salary|salaire)\b|{prefix}\s*[0-9]|[0-9][km]?\s*{suffix}",
        re.IGNORECASE,
    )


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


def _scope(header: str, countries: list[str], vocabulary: Vocabulary) -> _Tier:
    folded = header.casefold()
    country = header if header in vocabulary.countries else _COUNTRIES.get(folded)
    location = None
    if folded in _REGIONS:
        country = _REGIONS[folded]
        location = header
    if country:
        if country not in vocabulary.countries:
            raise _Review("ambiguous_scope")
        if countries and country not in countries:
            raise _Review("conflicting_scope")
        return country, location, None

    named = _NAMED_TIER.fullmatch(header)
    if named:
        return None, named[1], named[2]
    if header or len(countries) != 1 or countries[0] not in vocabulary.countries:
        raise _Review("ambiguous_scope")
    return countries[0], None, None


def _currency(
    match: re.Match[str], vocabulary: Vocabulary, *, country: str | None = None, anchored: bool
) -> str:
    raw_currency, raw_other = match.group("currency", "other")
    currency = raw_currency.upper()
    other = raw_other.upper() if raw_other else None
    for token, code in ((raw_currency, currency), (raw_other, other)):
        if code in vocabulary.currencies and code not in SUPPORTED_CURRENCIES:
            if token != code or not anchored:
                raise _Review("ambiguous_currency")
    if "$" in (currency, other):
        inferred = _DOLLAR_CURRENCIES.get(country or "")
        if inferred is None or inferred not in vocabulary.currencies:
            raise _Review("ambiguous_currency")
        if currency == "$":
            currency = inferred
        if other == "$":
            other = inferred
    if other and other != currency:
        raise _Review("mixed_currency")
    if currency not in vocabulary.currencies:
        raise _Review("ambiguous_currency")
    return currency


def _scope_and_currency(
    match: re.Match[str],
    header: str,
    countries: list[str],
    vocabulary: Vocabulary,
    *,
    pay_header: bool,
) -> tuple[_Tier, str]:
    tokens = match.group("currency", "other")
    uses_dollar = "$" in tokens
    unfamiliar = any(
        token
        and token.upper() in vocabulary.currencies
        and token.upper() not in SUPPORTED_CURRENCIES
        for token in tokens
    )
    named_pay = bool(match["cue"] or pay_header)
    if not uses_dollar and (not unfamiliar or not header):
        # Explicit currency does not borrow from or depend on the location's default.
        currency = _currency(match, vocabulary, anchored=named_pay)
        return _scope(header, countries, vocabulary), currency

    try:
        tier = _scope(header, countries, vocabulary)
    except _Review as error:
        if uses_dollar and str(error) == "ambiguous_scope":
            raise _Review("ambiguous_currency") from None
        raise
    anchored = named_pay or (bool(header) and tier[0] is not None)
    return tier, _currency(match, vocabulary, country=tier[0], anchored=anchored)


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
        or _TOTAL_CASH_HEADING.match(heading)
    )


def _country_codes(row: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(row.get("countries", [])))


def _structured_scope(
    country: object, title: str | None, countries: list[str], vocabulary: Vocabulary
) -> _Tier:
    if country is not None:
        if not isinstance(country, str) or country not in vocabulary.countries:
            raise _Review("ambiguous_scope")
        if countries and country not in countries:
            raise _Review("conflicting_scope")
        return country, None, None
    if title:
        sole_country = countries[0] if len(countries) == 1 else None
        if named := _NAMED_TIER.fullmatch(title):
            return sole_country, named[1], named[2]
        if _STRUCTURED_LOCATION.fullmatch(title):
            return sole_country, title, None
        if _STRUCTURED_LEVEL.fullmatch(title):
            return sole_country, None, title
    return _scope(title or "", countries, vocabulary)


def _structured_bound(value: object) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, (int, Decimal)) or isinstance(value, bool):
        raise _Review("ambiguous_amount")
    amount = Decimal(value)
    if not amount.is_finite() or not MONEY_MIN <= amount < MONEY_MAX_EXCLUSIVE:
        raise _Review("ambiguous_amount")
    return amount


def _tier_key(tier: _Tier) -> _Tier:
    country, location, level = tier
    return country, location.casefold() if location else None, level.casefold() if level else None


def _store_band(bands: dict[_Tier, _Band], tier: _Tier, band: _Band) -> None:
    key = _tier_key(tier)
    if (previous := bands.get(key)) is None:
        bands[key] = band
    elif _salary_values(previous) != _salary_values(band):
        raise _Review("conflicting_bands")


def _ordered_bands(bands: dict[_Tier, _Band]) -> list[_Band]:
    ordered_keys = sorted(bands, key=lambda tier: tuple(part or "" for part in tier))
    return [bands[key] for key in ordered_keys]


def normalized_structured_bands(row: dict[str, Any], vocabulary: Vocabulary) -> list[_Band]:
    """Normalize captured base pay and retain its exact source path."""
    countries = _country_codes(row)
    bands: dict[_Tier, _Band] = {}
    for captured in captured_salary_bands(row.get("structured_salary")):
        country, location, level = _structured_scope(
            captured.country, captured.tier_title, countries, vocabulary
        )
        currency, period = captured.currency, captured.period
        if not isinstance(currency, str) or currency not in vocabulary.currencies:
            raise _Review("ambiguous_currency")
        if not isinstance(period, str) or period not in SUPPORTED_PERIODS:
            raise _Review("unsupported_structured_period")
        lower, upper = _structured_bound(captured.lower), _structured_bound(captured.upper)
        if (lower is None and upper is None) or (
            lower is not None and upper is not None and lower > upper
        ):
            raise _Review("ambiguous_amount")
        _store_band(
            bands,
            (country, location, level),
            {
                "country": country,
                "min": lower,
                "max": upper,
                "currency": currency,
                "period": period,
                "source": "structured",
                "evidence": captured.evidence,
                "location_label": location,
                "level_label": level,
            },
        )
    return _ordered_bands(bands)


def _bands(row: dict[str, Any], vocabulary: Vocabulary) -> list[_Band]:
    bands: dict[_Tier, _Band] = {}
    countries = _country_codes(row)
    unresolved_table = False
    saw_untiered_summary = False
    saw_explicit_tier = False
    net_bands: dict[_Tier, set[tuple[Decimal | None, Decimal | None, str, str]]] = {}
    eligible = _eligible_pattern(vocabulary)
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
                or (_MINIMUM_PLUS.match(view) and not eligible.search(view))
                or _TOTAL_CASH_HEADING.fullmatch(view)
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
        if match is None and not pay_header and not eligible.search(text):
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
        if _TOTAL_CASH_HEADING.match(attached_header) or _TOTAL_CASH_HEADING.match(header):
            raise _Review("unsupported_pay_syntax")
        if _ANCILLARY.fullmatch(attached_header):
            if pay_header or re.match(r"(?:gross\s+|base\s+(?:pay|salary))", text, re.IGNORECASE):
                raise _Review("unsupported_pay_syntax")
            continue

        attached_pay_header = _PAY_HEADER.fullmatch(attached_header)
        scope_index = index
        if (
            not header
            and attached_header
            and not (attached_pay_header or _NET_HEADING.fullmatch(attached_header))
        ):
            header = attached_header
            scope_index = index - 1
        pay_header = pay_header or attached_pay_header
        net_header = bool(_NET_HEADING.fullmatch(header) or _NET_HEADING.fullmatch(attached_header))
        if _NET_HEADING.fullmatch(header):
            header = ""
        if match and (_is_net_only(match, pay_header) or net_header):
            if row.get("structured_salary") is not None:
                try:
                    net_tier, net_currency = _scope_and_currency(
                        match, header, countries, vocabulary, pay_header=bool(pay_header)
                    )
                    net_band = _text_band(match, net_tier, net_currency, evidence)
                except _Review:
                    pass
                else:
                    net_bands.setdefault(_tier_key(net_tier), set()).add(_salary_values(net_band))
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
            following = description[following_start:following_end].strip()
            if _RETRO_NONBASE.fullmatch(following) or _RETRO_REFERENCED_NONBASE.match(following):
                raise _Review("unsupported_pay_syntax")

        tier, currency = _scope_and_currency(
            match, header, countries, vocabulary, pay_header=bool(pay_header)
        )
        # Only the clause directly introducing this code can qualify it. A later
        # country heading or unrelated clause ends the organizational context.
        if not countries and header in vocabulary.countries and scope_index > 0:
            prior_start, prior_end = clauses[scope_index - 1]
            prior = unicodedata.normalize("NFC", description[prior_start:prior_end].strip())
            if _ORGANIZATIONAL_CODE_HEADING.fullmatch(prior.translate(_TRANSLATE)):
                raise _Review("ambiguous_scope")
        if header:
            # Non-pay prose and generic salary labels never resolve a table header.
            unresolved_table = False
        band = _text_band(match, tier, currency, evidence)
        if header:
            saw_explicit_tier = True
        _store_band(bands, tier, band)

    if saw_untiered_summary and not saw_explicit_tier:
        raise _Review("ambiguous_scope")
    if bands:
        return _ordered_bands(bands)

    # Only a listing with no accepted text band reaches structured fallback.
    return [
        band
        for band in normalized_structured_bands(row, vocabulary)
        if _salary_values(band)
        not in net_bands.get(
            _tier_key((band["country"], band["location_label"], band["level_label"])), set()
        )
    ]


def extract(row: dict[str, Any], vocabulary: Vocabulary = DEFAULT_VOCABULARY) -> dict[str, Any]:
    """Return one versioned prediction for a structurally validated snapshot."""
    reason: str | None
    try:
        bands = _bands(row, vocabulary)
    except (_Review, StructuredSalaryError) as error:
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
