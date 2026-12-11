from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from opentour_cell.pilot import salary_runner
from opentour_cell.pilot.salary_runner import SalaryBatchError, predict_jsonl, run_batch

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = FIXTURES / "joa_salary_invented_input.json"
GOLD = FIXTURES / "joa_salary_invented_expected.json"
SNAPSHOT = hashlib.sha256(b"fictional snapshot version").hexdigest()


def _line(**fields: Any) -> bytes:
    row = {
        "listing_id": "sentinel-fiction-001",
        "input_version": SNAPSHOT,
        "title": "Fictional rail inspector",
        "description_text": "Ireland: EUR 50k–65k per year",
        **fields,
    }
    return (json.dumps(row) + "\n").encode()


def _records(payload: bytes) -> list[Any]:
    return [
        json.loads(line, parse_float=Decimal, parse_int=Decimal) for line in payload.splitlines()
    ]


def _fixture_jsonl(path: Path) -> bytes:
    """Generate the runner's wire framing from an invented JSON array."""
    fixture = path.read_bytes()
    rows = json.loads(fixture)
    framed = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows
    ).encode()
    assert _records(framed) == json.loads(fixture, parse_float=Decimal, parse_int=Decimal), (
        "fixture records must preserve exact decimal amounts when framed as JSONL"
    )
    return framed


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _private_write(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    path.chmod(0o600)
    return path


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    return path


def test_all_invented_gold_records_and_canonical_output() -> None:
    raw = _fixture_jsonl(SOURCE)
    lines = raw.splitlines(keepends=True)
    expected = _records(_fixture_jsonl(GOLD))
    original = predict_jsonl(raw)
    assert len(expected) == 21
    assert _records(original) == expected
    gold_lines = json.loads(GOLD.read_bytes())
    gold_bytes = "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for row in gold_lines
    ).encode()
    assert original == gold_bytes
    permutations = (raw, b"".join(reversed(lines)), b"".join(lines[1::2] + lines[::2]))
    assert all(predict_jsonl(permutation) == original for permutation in permutations)
    assert _digest(permutations[0]) != _digest(permutations[1])
    assert original.endswith(b"\n") and not original.endswith(b"\n\n")
    assert b'"min":3099.95' in original and b'"min":"3099.95"' not in original


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (b"", "invalid_framing"),
        (b"\xef\xbb\xbf" + _line(), "invalid_framing"),
        (_line() + b"\n", "blank_row"),
        (b"[]\n", "invalid_record"),
        (b'{"listing_id":"a","listing_id":"b"}\n', "duplicate_key"),
        (b'{"structured_salary":{"min":2,"min":3}}\n', "duplicate_key"),
        (b'{"structured_salary":{"min":NaN}}\n', "invalid_json_number"),
        (b'{"structured_salary":{"min":1e}}\n', "invalid_json"),
        (b'{"structured_salary":{"min":1e99999}}\n', "invalid_json_number"),
        (b'{"structured_salary":{"min":' + b"9" * 129 + b"}}\n", "invalid_json_number"),
        (_line().replace(b'"title": "Fictional rail inspector", ', b""), "missing_field"),
        (_line(title=None), "invalid_text"),
        (_line(input_version="c" * 63), "invalid_identity"),
        (_line(input_version="z" * 64), "invalid_identity"),
        (_line(listing_id=""), "invalid_identity"),
        (_line(baseline_salary=None), "unknown_field"),
        (_line(provider="fictional"), "unknown_field"),
        (_line(source_url="https://example.invalid/"), "unknown_field"),
        (_line(location_text=123), "invalid_text"),
        (_line(structured_salary=[]), "invalid_structured_salary"),
        (_line(countries=["ZZ"]), "invalid_country_list"),
        (_line(description_text="\ud800"), "invalid_text"),
        (b'{"description_text":"\xff"}\n', "invalid_utf8"),
        (_line() + _line(input_version="e" * 64), "duplicate_listing"),
        (_line() + b'{"listing_id":\n', "invalid_json"),
        (b"\n", "blank_row"),
        (_line(description_text="x" * (128 * 1024)), "row_too_large"),
        (b"".join(_line(listing_id=f"fiction-{i:03d}") for i in range(101)), "too_many_rows"),
    ],
)
def test_invalid_transport_is_rejected(source: bytes, code: str) -> None:
    with pytest.raises(SalaryBatchError, match=f"^{code}$"):
        predict_jsonl(source)


def test_jsonl_accepts_crlf_and_an_unterminated_last_row(inbox: Path) -> None:
    first, last = _line(), _line(listing_id="opaque-last")
    expected = predict_jsonl(first + last)
    variant = first.rstrip(b"\n") + b"\r\n" + last.rstrip(b"\n")
    assert predict_jsonl(variant) == expected
    assert predict_jsonl((first + last).replace(b"\n", b"\r\n")) == expected
    _private_write(inbox / "in.jsonl", variant)
    receipt = run_batch(inbox, "in.jsonl", "out.jsonl", _digest(variant))
    assert receipt.input_sha256 == _digest(variant) != _digest(first + last)
    assert (inbox / "out.jsonl").read_bytes() == expected
    assert receipt.output_sha256 == _digest(expected)


def test_unterminated_record_counts_towards_max_rows() -> None:
    valid = b"".join(_line(listing_id=f"fiction-{index:03d}") for index in range(100))
    assert len(_records(predict_jsonl(valid.rstrip(b"\n")))) == 100
    invalid = valid + _line(listing_id="fiction-101").rstrip(b"\n")
    with pytest.raises(SalaryBatchError, match="^too_many_rows$"):
        predict_jsonl(invalid)


def test_exact_small_decimal_is_serialized_as_json_number() -> None:
    source = _line(
        countries=["CA"],
        description_text="Equipment can be supplied.",
        structured_salary={
            "country": "CA",
            "min": None,
            "max": 0.100001,
            "currency": "CAD",
            "period": "hourly",
        },
    )
    response = predict_jsonl(source)
    band = _records(response)[0]["salary_bands"][0]
    assert band["max"] == Decimal("0.100001")
    assert band["min"] is None
    assert b'"max":0.100001' in response


def test_snapshot_identity_and_nullable_metadata_round_trip_exactly() -> None:
    identity = {
        "listing_id": "opaque:/ñ+7=?",
        "input_version": SNAPSHOT.upper(),
    }
    source = _line(**identity, location_text=None, countries=[], structured_salary=None)
    (prediction,) = _records(predict_jsonl(source))
    assert {name: prediction[name] for name in identity} == identity


def test_vendor_metadata_numbers_are_not_interpreted_as_pay() -> None:
    source = _line(
        countries=["IE", "IE"],
        structured_salary={"metadata": ["SENTINEL"]},
    ).replace(b'"SENTINEL"', b"-9,1e999,0.00000001")
    (prediction,) = _records(predict_jsonl(source))
    assert prediction["status"] == "ok"
    assert prediction["salary_bands"][0]["country"] == "IE"
    assert prediction["salary_bands"][0]["source"] == "parsed_description"


@pytest.mark.parametrize(
    ("max_token", "expected_max"),
    [(b"6.7010000001e1", "67.010000001"), (b"67.010000000000", "67.01")],
)
def test_raw_structured_exponent_and_exact_decimal_are_preserved(
    max_token: bytes, expected_max: str
) -> None:
    source = (
        _line(
            countries=["IE"],
            description_text="Schedules railway track inspections.",
            structured_salary={
                "baseSalary": {
                    "currency": "EUR",
                    "value": {"minValue": "MINIMUM", "maxValue": "MAXIMUM", "unitText": "HOUR"},
                }
            },
        )
        .replace(b'"MINIMUM"', b"6.701e1")
        .replace(b'"MAXIMUM"', max_token)
    )
    response = predict_jsonl(source)
    (band,) = _records(response)[0]["salary_bands"]
    assert (band["min"], band["max"]) == (Decimal("67.01"), Decimal(expected_max))
    assert (band["source"], band["evidence"]) == (
        "structured",
        "/structured_salary/baseSalary/value",
    )
    assert b'"max":' + expected_max.encode() + b"," in response


def test_unrepresentable_vendor_pay_reviews_only_that_listing() -> None:
    source = _line(
        listing_id="fictional-unbounded-pay",
        countries=["IE"],
        description_text="Schedules railway track inspections.",
        structured_salary={
            "baseSalary": {"currency": "EUR", "value": {"value": "TOO_LARGE", "unitText": "HOUR"}}
        },
    ).replace(b'"TOO_LARGE"', b"1e99")
    rejected, accepted = _records(predict_jsonl(source + _line()))
    assert rejected["status"] == "review" and rejected["salary_bands"] == []
    assert accepted["status"] == "ok" and len(accepted["salary_bands"]) == 1


def test_forged_structured_pointer_does_not_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    real_extract = salary_runner.extract

    def mutate(row: dict[str, Any], vocabulary: salary_runner.Vocabulary) -> dict[str, Any]:
        result = real_extract(row, vocabulary)
        result["salary_bands"][0]["evidence"] = "/structured_salary/unrelated"
        return result

    monkeypatch.setattr(salary_runner, "extract", mutate)
    source = _line(
        countries=["IE"],
        description_text="Schedules railway track inspections.",
        structured_salary={
            "baseSalary": {"currency": "EUR", "value": {"value": 61, "unitText": "HOUR"}}
        },
    )
    with pytest.raises(SalaryBatchError, match="^invalid_evidence$"):
        predict_jsonl(source)


@pytest.mark.parametrize(
    ("location", "country", "currency"),
    [("Canada", "CA", "CAD"), ("United States", "US", "USD"), ("Australia", "AU", "AUD")],
)
def test_provisional_country_qualified_dollar(location: str, country: str, currency: str) -> None:
    source = _line(description_text=f"{location}: base pay $410–$465 per day", countries=[country])
    (band,) = _records(predict_jsonl(source))[0]["salary_bands"]
    assert (band["country"], band["currency"], band["period"]) == (country, currency, "daily")
    assert (band["min"], band["max"]) == (Decimal("410"), Decimal("465"))


def test_bare_dollar_with_no_unique_locale_still_abstains() -> None:
    source = _line(description_text="Base pay $410 per day", countries=["CA", "US"])
    result = _records(predict_jsonl(source))[0]
    assert result["status"] == "review" and result["salary_bands"] == []


def test_incorrect_evidence_stops_output(monkeypatch: pytest.MonkeyPatch) -> None:
    real_extract = salary_runner.extract

    def mutate(row: dict[str, Any], vocabulary: salary_runner.Vocabulary) -> dict[str, Any]:
        result = real_extract(row, vocabulary)
        result["salary_bands"][0]["evidence"] = "unrelated invented quote"
        return result

    monkeypatch.setattr(salary_runner, "extract", mutate)
    with pytest.raises(SalaryBatchError, match="^invalid_evidence$"):
        predict_jsonl(_line())


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_provisional_vendor_period_and_null_labels_are_preserved(period: str) -> None:
    source = _line(
        description_text="Invented assignment details.",
        countries=["CA"],
        structured_salary={
            "country": "CA",
            "min": 400,
            "max": 600,
            "currency": "CAD",
            "period": period,
        },
    )
    band = _records(predict_jsonl(source))[0]["salary_bands"][0]
    assert band["period"] == period
    assert band["location_label"] is None and band["level_label"] is None
    assert "location_tier" not in band and "level" not in band


def test_legacy_output_label_is_not_accepted_as_current_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_extract = salary_runner.extract

    def legacy_labels(row: dict[str, Any], vocabulary: salary_runner.Vocabulary) -> dict[str, Any]:
        result = real_extract(row, vocabulary)
        band = result["salary_bands"][0]
        band["location_tier"] = "invented region"
        return result

    monkeypatch.setattr(salary_runner, "extract", legacy_labels)
    with pytest.raises(SalaryBatchError, match="^unknown_field$"):
        predict_jsonl(_line())


@pytest.mark.parametrize(
    "text",
    [
        "Ireland: EUR 90k per year (OTE)",
        "Ireland: EUR 90k per year (includes commission)",
        "Ireland: EUR 90k per year (EUR 120k after bonus)",
        "Germany | Netherlands\nPosition details\nEUR 75k per year",
    ],
)
def test_review_findings_never_emit_an_unsupported_band(text: str) -> None:
    countries = ["DE"] if text.startswith("Germany") else ["IE"]
    result = _records(predict_jsonl(_line(description_text=text, countries=countries)))[0]
    assert result["status"] == "review"
    assert result["salary_bands"] == []


def test_cli_normal_entry_is_local_and_reports_only_count(inbox: Path) -> None:
    raw = _fixture_jsonl(SOURCE)
    _private_write(inbox / "input.jsonl", raw)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "opentour_cell.pilot.salary_runner",
            "--root",
            str(inbox),
            "--input",
            "input.jsonl",
            "--output",
            "predictions.jsonl",
            "--input-sha256",
            _digest(raw),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "predictions_written rows=21\n"
    assert result.stderr == ""
    output = inbox / "predictions.jsonl"
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert _records(output.read_bytes()) == _records(_fixture_jsonl(GOLD))
    assert sorted(p.name for p in inbox.iterdir()) == ["input.jsonl", "predictions.jsonl"]


def test_cli_runs_in_stdlib_only_zip_with_content_free_errors(inbox: Path) -> None:
    module_root = Path(salary_runner.__file__).parent.parent.parent
    artifact = inbox.parent / "synthetic-salary.pyz"
    with ZipFile(artifact, "w") as bundle:
        bundle.writestr(
            "__main__.py",
            "from opentour_cell.pilot.salary_runner import main\nraise SystemExit(main())\n",
        )
        for name in (
            "opentour_cell/__init__.py",
            "opentour_cell/pilot/__init__.py",
            "opentour_cell/pilot/salary_rules.py",
            "opentour_cell/pilot/salary_runner.py",
            "opentour_cell/pilot/salary_vendor.py",
        ):
            bundle.write(module_root / name, name)
    invocation = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        str(artifact),
        "--root",
        str(inbox),
        "--input",
        "input.jsonl",
        "--output",
        "predictions.jsonl",
        "--input-sha256",
    ]
    raw = _line(unknown="fictional-secret-canary")
    _private_write(inbox / "input.jsonl", raw)
    failed = subprocess.run(
        [*invocation, _digest(raw)], capture_output=True, text=True, check=False
    )
    assert (failed.returncode, failed.stdout, failed.stderr) == (1, "", "unknown_field row=1\n")
    assert not (inbox / "predictions.jsonl").exists()
    approved = _fixture_jsonl(SOURCE)
    _private_write(inbox / "input.jsonl", approved)
    shown = subprocess.run(
        [*invocation, _digest(approved)], capture_output=True, text=True, check=True
    )
    assert shown.stdout == "predictions_written rows=21\n" and shown.stderr == ""
    assert _records((inbox / "predictions.jsonl").read_bytes()) == _records(_fixture_jsonl(GOLD))


def test_manifest_mismatch_and_last_row_failure_leave_no_output(inbox: Path) -> None:
    raw = _line() + b'{"listing_id":\n'
    _private_write(inbox / "input.jsonl", raw)
    with pytest.raises(SalaryBatchError, match="^input_digest_mismatch$"):
        run_batch(inbox, "input.jsonl", "out.jsonl", "0" * 64)
    with pytest.raises(SalaryBatchError, match="^invalid_json$") as caught:
        run_batch(inbox, "input.jsonl", "out.jsonl", _digest(raw))
    assert caught.value.row == 2
    assert sorted(p.name for p in inbox.iterdir()) == ["input.jsonl"]


def test_symlink_ancestor_symlink_leaf_fifo_and_hardlink_are_rejected(inbox: Path) -> None:
    raw = _line()
    original = _private_write(inbox / "origin.jsonl", raw)
    (inbox / "linked.jsonl").symlink_to(original)
    (inbox.parent / "alias").symlink_to(inbox, target_is_directory=True)
    (inbox / "nested").mkdir(mode=0o700)
    (inbox.parent / "alias-ancestor").symlink_to(inbox, target_is_directory=True)
    os.link(original, inbox / "hard-link.jsonl")
    os.mkfifo(inbox / "fifo.jsonl", mode=0o600)
    for root, leaf, code in (
        (inbox.parent / "alias", "origin.jsonl", "local_io_failed"),
        (inbox.parent / "alias-ancestor" / "nested", "origin.jsonl", "local_io_failed"),
        (inbox, "linked.jsonl", "local_io_failed"),
        (inbox, "hard-link.jsonl", "private_file_required"),
        (inbox, "fifo.jsonl", "private_file_required"),
    ):
        with pytest.raises(SalaryBatchError, match=f"^{code}$"):
            run_batch(root, leaf, "out.jsonl", _digest(raw))
        assert not (root / "out.jsonl").exists()


def test_directory_permissions_and_escaped_output_are_rejected(inbox: Path) -> None:
    raw = _line()
    _private_write(inbox / "input.jsonl", raw)
    with pytest.raises(SalaryBatchError, match="^invalid_filename$"):
        run_batch(inbox, "input.jsonl", "../escaped.jsonl", _digest(raw))
    assert not (inbox.parent / "escaped.jsonl").exists()
    inbox.chmod(0o755)
    with pytest.raises(SalaryBatchError, match="^private_directory_required$"):
        run_batch(inbox, "input.jsonl", "out.jsonl", _digest(raw))
    assert not (inbox / "out.jsonl").exists()


def test_existing_output_and_concurrent_publish_do_not_replace(inbox: Path) -> None:
    raw = _line()
    _private_write(inbox / "input.jsonl", raw)
    existing = _private_write(inbox / "occupied.jsonl", b"prior")
    (inbox / "output-link.jsonl").symlink_to(existing)
    for existing_name in ("occupied.jsonl", "output-link.jsonl"):
        with pytest.raises(SalaryBatchError, match="^output_exists$"):
            run_batch(inbox, "input.jsonl", existing_name, _digest(raw))
    assert existing.read_bytes() == b"prior"

    def publish() -> str:
        try:
            return run_batch(inbox, "input.jsonl", "one.jsonl", _digest(raw)).output_sha256
        except SalaryBatchError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = [task.result() for task in (executor.submit(publish), executor.submit(publish))]
    assert sorted(outcomes) == sorted(["output_exists", _digest(predict_jsonl(raw))])
    assert (inbox / "one.jsonl").read_bytes() == predict_jsonl(raw)
    assert not list(inbox.glob(".salary-*"))


@pytest.mark.parametrize("fail_at", [1, 2])
def test_atomic_publication_failure_is_content_free(
    inbox: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    raw = _line()
    _private_write(inbox / "input.jsonl", raw)
    real_fsync = os.fsync
    calls = 0

    def fail_one_sync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise OSError("fictional internal detail")
        real_fsync(fd)

    monkeypatch.setattr(salary_runner.os, "fsync", fail_one_sync)
    code = "local_io_failed" if fail_at == 1 else "publication_unconfirmed"
    with pytest.raises(SalaryBatchError, match=f"^{code}$"):
        run_batch(inbox, "input.jsonl", "out.jsonl", _digest(raw))
    assert not list(inbox.glob(".salary-*"))
    if fail_at == 1:
        assert not (inbox / "out.jsonl").exists()
    else:
        assert (inbox / "out.jsonl").read_bytes() == predict_jsonl(raw)
