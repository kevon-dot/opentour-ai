"""Run the offline salary rules on one local JSONL snapshot batch.

The caller provides the SHA-256 of the approved input and an owner-only run
directory. This command does not transfer files, score against JOA data, or
establish the host's offline and custody controls.
An optional approved vocabulary file has its own independently agreed SHA-256.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn

from opentour_cell.pilot.salary_rules import (
    ASSIGNED_COUNTRY_CODES,
    DEFAULT_VOCABULARY,
    MONEY_MAX_EXCLUSIVE,
    MONEY_MIN,
    SUPPORTED_PERIODS,
    Vocabulary,
    extract,
    normalized_structured_bands,
)

Json = dict[str, Any]
MAX_ROWS = 100
MAX_LINE_BYTES = 128 * 1024
MAX_BATCH_BYTES = 16 * 1024 * 1024
MAX_VOCABULARY_BYTES = 4096
MAX_NUMBER_BYTES = 128
MAX_NUMBER_EXPONENT = 4096
VOCABULARY_VERSION = "opentour.salary.vocabulary.v1"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_SNAPSHOT_DIGEST = re.compile(r"[A-Fa-f0-9]{64}")
_CURRENCY_CODE = re.compile(r"[A-Z]{3}")
_BAD_TEXT = re.compile(r"[\x00\ud800-\udfff]")
_INPUT_REQUIRED = {"listing_id", "input_version", "title", "description_text"}
_INPUT_OPTIONAL = {"location_text", "countries", "structured_salary"}
_BAND = {"country", "min", "max", "currency", "period"}
_BAND_LABELS = {"location_label", "level_label"}
_REVIEW_REASONS = {
    "ambiguous_amount",
    "ambiguous_currency",
    "ambiguous_scope",
    "conflicting_bands",
    "conflicting_scope",
    "mixed_currency",
    "unsupported_pay_syntax",
    "unsupported_structured_period",
    "unsupported_structured_salary",
}


class SalaryBatchError(ValueError):
    """A fixed, content-free diagnostic for a rejected batch or file operation."""

    def __init__(self, code: str, row: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.row = row


@dataclass(frozen=True)
class SalaryReceipt:
    rows: int
    input_sha256: str
    output_sha256: str
    vocabulary_sha256: str | None = None


def _unique_keys(pairs: list[tuple[str, Any]]) -> Json:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise SalaryBatchError("duplicate_key")
    return values


def _reject_constant(_: str) -> NoReturn:
    raise SalaryBatchError("invalid_json_number")


def _parse_number(token: str) -> Decimal:
    # Raw vendor metadata can contain signed values and exponent notation. Salary
    # bounds are checked after interpretation, before a value can be emitted.
    if len(token) > MAX_NUMBER_BYTES:
        raise SalaryBatchError("invalid_json_number")
    try:
        amount = Decimal(token)
    except InvalidOperation:
        raise SalaryBatchError("invalid_json_number") from None
    if abs(int(amount.as_tuple().exponent)) > MAX_NUMBER_EXPONENT:
        raise SalaryBatchError("invalid_json_number")
    return amount


def _money_token(amount: Decimal) -> str:
    if not amount.is_finite() or not MONEY_MIN <= amount < MONEY_MAX_EXCLUSIVE:
        raise SalaryBatchError("invalid_band")
    # Check the exponent before formatting to bound allocation.
    if int(amount.as_tuple().exponent) < -MAX_NUMBER_EXPONENT:
        raise SalaryBatchError("invalid_band")
    token = format(amount, "f")
    return token.rstrip("0").rstrip(".") if "." in token else token


def _canonical(value: Any) -> str:
    if isinstance(value, Decimal):
        return _money_token(value)
    if value is None or isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                json.dumps(key, ensure_ascii=False) + ":" + _canonical(value[key])
                for key in sorted(value)
            )
            + "}"
        )
    raise SalaryBatchError("invalid_output_type")


def _text(value: object, *, nonempty: bool = False) -> bool:
    return isinstance(value, str) and (bool(value) or not nonempty) and not _BAD_TEXT.search(value)


def _fields(record: object, required: set[str], optional: set[str]) -> Json:
    if not isinstance(record, dict):
        raise SalaryBatchError("invalid_record")
    if not required <= record.keys():
        raise SalaryBatchError("missing_field")
    if record.keys() - required - optional:
        raise SalaryBatchError("unknown_field")
    return record


def read_vocabulary(payload: bytes) -> Vocabulary:
    """Read exact code lists from a reviewed private export-vocabulary file."""
    if len(payload) > MAX_VOCABULARY_BYTES:
        raise SalaryBatchError("invalid_vocabulary")
    try:
        data = json.loads(
            payload.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_reject_constant
        )
        shape = _fields(data, {"schema_version", "countries", "currencies"}, set())
    except (ValueError, RecursionError):
        raise SalaryBatchError("invalid_vocabulary") from None
    countries, currencies = shape["countries"], shape["currencies"]
    if (
        shape["schema_version"] != VOCABULARY_VERSION
        or not isinstance(countries, list)
        or not countries
        or any(
            not isinstance(code, str) or code not in ASSIGNED_COUNTRY_CODES for code in countries
        )
        or len(set(countries)) != len(countries)
        or not isinstance(currencies, list)
        or not currencies
        or any(
            not isinstance(code, str)
            or not _CURRENCY_CODE.fullmatch(code)
            or code in {"XTS", "XXX"}
            for code in currencies
        )
        or len(set(currencies)) != len(currencies)
    ):
        raise SalaryBatchError("invalid_vocabulary")
    # Currency assignment and salary eligibility are checked during vocabulary approval.
    return Vocabulary(frozenset(countries), frozenset(currencies))


def _band(record: Json, vocabulary: Vocabulary, *, allow_country_null: bool = False) -> None:
    country = record["country"]
    if (country is not None or not allow_country_null) and (
        not isinstance(country, str) or country not in vocabulary.countries
    ):
        raise SalaryBatchError("invalid_band")
    for field, allowed in (("currency", vocabulary.currencies), ("period", SUPPORTED_PERIODS)):
        if not isinstance(record[field], str) or record[field] not in allowed:
            raise SalaryBatchError("invalid_band")
    lower, upper = record["min"], record["max"]
    if lower is None and upper is None:
        raise SalaryBatchError("invalid_band")
    for value in (lower, upper):
        if value is not None:
            if not isinstance(value, Decimal):
                raise SalaryBatchError("invalid_band")
            _money_token(value)
    if lower is not None and upper is not None and lower > upper:
        raise SalaryBatchError("invalid_band")


def _read_row(raw: bytes, vocabulary: Vocabulary) -> Json:
    if not raw.strip():
        raise SalaryBatchError("blank_row")
    if len(raw) > MAX_LINE_BYTES:
        raise SalaryBatchError("row_too_large")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_int=_parse_number,
            parse_float=_parse_number,
            parse_constant=_reject_constant,
        )
    except UnicodeDecodeError:
        raise SalaryBatchError("invalid_utf8") from None
    except (json.JSONDecodeError, RecursionError):
        raise SalaryBatchError("invalid_json") from None
    row = _fields(value, _INPUT_REQUIRED, _INPUT_OPTIONAL)
    if (
        not _text(row["listing_id"], nonempty=True)
        or not isinstance(row["input_version"], str)
        or not _SNAPSHOT_DIGEST.fullmatch(row["input_version"])
    ):
        raise SalaryBatchError("invalid_identity")
    for key in ("description_text", "title"):
        if not _text(row[key]):
            raise SalaryBatchError("invalid_text")
    if row.get("location_text") is not None and not _text(row["location_text"]):
        raise SalaryBatchError("invalid_text")
    if "countries" in row:
        countries = row["countries"]
        if not isinstance(countries, list) or any(
            not isinstance(c, str) or c not in vocabulary.countries for c in countries
        ):
            raise SalaryBatchError("invalid_country_list")
    if row.get("structured_salary") is not None and not isinstance(row["structured_salary"], dict):
        raise SalaryBatchError("invalid_structured_salary")
    return row


def _rows(payload: bytes, vocabulary: Vocabulary) -> list[Json]:
    if len(payload) > MAX_BATCH_BYTES:
        raise SalaryBatchError("batch_too_large")
    if not payload or payload.startswith(b"\xef\xbb\xbf"):
        raise SalaryBatchError("invalid_framing")
    if payload.count(b"\n") + (not payload.endswith(b"\n")) > MAX_ROWS:
        raise SalaryBatchError("too_many_rows")
    rows = []
    seen = set()
    for line_number, raw in enumerate(payload.removesuffix(b"\n").split(b"\n"), start=1):
        try:
            row = _read_row(raw.removesuffix(b"\r"), vocabulary)
            if row["listing_id"] in seen:
                raise SalaryBatchError("duplicate_listing")
            seen.add(row["listing_id"])
            rows.append(row)
        except SalaryBatchError as error:
            raise SalaryBatchError(error.code, line_number) from None
    return rows


def _check_prediction(prediction: Json, source: Json, vocabulary: Vocabulary) -> None:
    _fields(
        prediction,
        {"schema_version", "listing_id", "input_version", "status", "reason_code", "salary_bands"},
        set(),
    )
    if prediction["schema_version"] != "1" or any(
        prediction[key] != source[key] for key in ("listing_id", "input_version")
    ):
        raise SalaryBatchError("invalid_prediction_identity")
    status, reason, bands = (
        prediction["status"],
        prediction["reason_code"],
        prediction["salary_bands"],
    )
    if not isinstance(bands, list):
        raise SalaryBatchError("invalid_prediction_status")
    if status == "ok":
        valid_status = bool(bands) and reason is None
    elif status == "review":
        valid_status = not bands and isinstance(reason, str) and reason in _REVIEW_REASONS
    else:
        valid_status = status == "no_salary" and not bands and reason == "no_eligible_pay"
    if not valid_status:
        raise SalaryBatchError("invalid_prediction_status")
    seen = set()
    structured: list[dict[str, Any]] | None = None
    for value in bands:
        band = _fields(value, _BAND | _BAND_LABELS | {"source", "evidence"}, set())
        for field in _BAND_LABELS:
            if band[field] is not None and not _text(band[field], nonempty=True):
                raise SalaryBatchError("invalid_band")
        _band(
            band,
            vocabulary,
            allow_country_null=any(band[field] is not None for field in _BAND_LABELS),
        )
        origin, evidence = band["source"], band["evidence"]
        if origin == "parsed_description":
            supported = (
                isinstance(evidence, str)
                and bool(evidence)
                and evidence == evidence.strip()
                and evidence in source["description_text"]
            )
        elif origin == "structured":
            if structured is None:
                try:
                    structured = normalized_structured_bands(source, vocabulary)
                except ValueError:
                    raise SalaryBatchError("invalid_evidence") from None
            supported = band in structured
        else:
            supported = False
        if not supported:
            raise SalaryBatchError("invalid_evidence")
        tier = (
            band["country"],
            (band["location_label"] or "").casefold(),
            (band["level_label"] or "").casefold(),
        )
        if tier in seen:
            raise SalaryBatchError("duplicate_prediction_tier")
        seen.add(tier)


def predict_jsonl(payload: bytes, vocabulary: Vocabulary = DEFAULT_VOCABULARY) -> bytes:
    """Validate the whole input and return one canonical, exact-decimal row per listing."""
    rows = _rows(payload, vocabulary)
    output = []
    for row in sorted(rows, key=lambda item: (item["listing_id"], item["input_version"])):
        prediction = extract(row, vocabulary)
        _check_prediction(prediction, row, vocabulary)
        line = (_canonical(prediction) + "\n").encode("utf-8")
        if len(line) > MAX_LINE_BYTES + 1:
            raise SalaryBatchError("prediction_too_large")
        output.append(line)
    result = b"".join(output)
    if len(result) > MAX_BATCH_BYTES:
        raise SalaryBatchError("prediction_too_large")
    return result


def _leaf(name: str) -> None:
    if not _ID.fullmatch(name):
        raise SalaryBatchError("invalid_filename")


@contextmanager
def _directory(root: Path) -> Iterator[int]:
    if root.anchor != "/" or root == Path("/") or ".." in root.parts:
        raise SalaryBatchError("absolute_private_directory_required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        found = os.fstat(fd)
        if found.st_uid != os.geteuid() or found.st_mode & 0o077:
            raise SalaryBatchError("private_directory_required")
        yield fd
    finally:
        os.close(fd)


def _snapshot_version(found: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        found.st_size,
        found.st_mtime_ns,
        found.st_ctime_ns,
        found.st_nlink,
        found.st_uid,
        found.st_mode,
    )


def _read_file(directory: int, leaf: str, limit: int = MAX_BATCH_BYTES) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(leaf, flags, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        found = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(found.st_mode)
            or found.st_uid != os.geteuid()
            or found.st_nlink != 1
            or found.st_mode & 0o077
            or found.st_size > limit
        ):
            raise SalaryBatchError("private_file_required")
        payload = source.read(limit + 1)
        if len(payload) != found.st_size or _snapshot_version(
            os.fstat(source.fileno())
        ) != _snapshot_version(found):
            raise SalaryBatchError("source_changed")
    return payload


def _publish(directory: int, leaf: str, payload: bytes) -> None:
    temporary = ".salary-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o600, dir_fd=directory)
    published = False
    try:
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(
                    temporary,
                    leaf,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=False,
                )
            except FileExistsError:
                raise SalaryBatchError("output_exists") from None
            published = True
        finally:
            os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)
    except OSError as error:
        if published:
            raise SalaryBatchError("publication_unconfirmed") from error
        raise


def run_batch(
    root: Path,
    input_name: str,
    output_name: str,
    input_sha256: str,
    *,
    vocabulary_name: str | None = None,
    vocabulary_sha256: str | None = None,
) -> SalaryReceipt:
    """Read, validate and atomically publish one batch within an approved local root."""
    _leaf(input_name)
    _leaf(output_name)
    if input_name == output_name:
        raise SalaryBatchError("input_output_collision")
    if not _DIGEST.fullmatch(input_sha256):
        raise SalaryBatchError("invalid_input_digest")
    if (vocabulary_name is None) != (vocabulary_sha256 is None):
        raise SalaryBatchError("incomplete_vocabulary_binding")
    if vocabulary_name is not None and vocabulary_sha256 is not None:
        _leaf(vocabulary_name)
        if vocabulary_name in {input_name, output_name}:
            raise SalaryBatchError("vocabulary_filename_collision")
        if not _DIGEST.fullmatch(vocabulary_sha256):
            raise SalaryBatchError("invalid_vocabulary_digest")
    vocabulary = DEFAULT_VOCABULARY
    try:
        with _directory(root) as directory:
            if vocabulary_name is not None and vocabulary_sha256 is not None:
                raw_vocabulary = _read_file(directory, vocabulary_name, MAX_VOCABULARY_BYTES)
                if not hmac.compare_digest(
                    hashlib.sha256(raw_vocabulary).hexdigest(), vocabulary_sha256
                ):
                    raise SalaryBatchError("vocabulary_digest_mismatch")
                vocabulary = read_vocabulary(raw_vocabulary)
            source = _read_file(directory, input_name)
            observed_digest = hashlib.sha256(source).hexdigest()
            if not hmac.compare_digest(observed_digest, input_sha256):
                raise SalaryBatchError("input_digest_mismatch")
            predictions = predict_jsonl(source, vocabulary)
            _publish(directory, output_name, predictions)
    except OSError:
        raise SalaryBatchError("local_io_failed") from None
    return SalaryReceipt(
        rows=predictions.count(b"\n"),
        input_sha256=observed_digest,
        output_sha256=hashlib.sha256(predictions).hexdigest(),
        vocabulary_sha256=vocabulary_sha256,
    )


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "invalid_arguments\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description="Run offline salary rules against one local batch.")
    parser.add_argument("--root", required=True, type=Path, help="Absolute owner-only directory")
    parser.add_argument("--input", required=True, help="Input JSONL leaf name")
    parser.add_argument("--output", required=True, help="New output JSONL leaf name")
    parser.add_argument("--input-sha256", required=True, help="Expected raw input SHA-256")
    parser.add_argument("--vocabulary", help="Approved vocabulary JSON leaf name")
    parser.add_argument("--vocabulary-sha256", help="Independently confirmed vocabulary SHA-256")
    args = parser.parse_args(argv)
    try:
        result = run_batch(
            args.root,
            args.input,
            args.output,
            args.input_sha256,
            vocabulary_name=args.vocabulary,
            vocabulary_sha256=args.vocabulary_sha256,
        )
    except SalaryBatchError as error:
        detail = f" row={error.row}" if error.row is not None else ""
        print(f"{error.code}{detail}", file=sys.stderr)
        return 1
    print(f"predictions_written rows={result.rows}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
