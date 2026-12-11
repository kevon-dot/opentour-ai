"""Verify a salary kit and rehearse it locally using only built-in invented cases.

The isolated interpreter check covers Python startup and process environment.
Host egress, private storage, and custody require separate verification.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn
from zipfile import ZIP_STORED, BadZipFile, ZipFile, ZipInfo

PYTHON = (3, 12, 16)
KIT_LIMIT = 2 * 1024 * 1024
MODULE_LIMIT = 256 * 1024
FORMAT = "opentour.salary-candidate-package.v1"
PYZ = "opentour-salary.pyz"
SHEBANG = b"#!/usr/bin/env python3\n"
MODULES = (
    "opentour_cell/__init__.py",
    "opentour_cell/pilot/__init__.py",
    "opentour_cell/pilot/salary_rules.py",
    "opentour_cell/pilot/salary_runner.py",
    "opentour_cell/pilot/salary_vendor.py",
)
CHECKS = (
    "archive_integrity",
    "isolated_runtime",
    "prediction_evidence",
    "vocabulary_digest_gate",
    "publication_no_clobber",
    "input_rejection",
    "path_rejection",
)


class RehearsalError(ValueError):
    """A fixed, content-free failure code."""


def _require(condition: object, code: str) -> None:
    if not condition:
        raise RehearsalError(code)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _read_regular(path: Path, limit: int, code: str) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_size <= limit, code)
        payload = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        _require(
            len(payload) == before.st_size
            and (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
            code,
        )
        return payload


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate members")
    return result


def _reject_number(_: str) -> NoReturn:
    raise ValueError("nonfinite number")


def _json(payload: bytes, error: str) -> Any:
    try:
        return json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_members,
            parse_float=Decimal,
            parse_constant=_reject_number,
        )
    except (ValueError, RecursionError):
        raise RehearsalError(error) from None


def _archive(
    payload: bytes, sizes: dict[str, int], *, executable: str = "", prefix: bytes = b""
) -> dict[str, bytes]:
    # Reproduce the committed builder's ZIP layout as well as checking member bytes.
    rebuilt = io.BytesIO()
    rebuilt.write(prefix)
    try:
        with ZipFile(io.BytesIO(payload)) as source, ZipFile(rebuilt, "w", ZIP_STORED) as canonical:
            _require(source.namelist() == sorted(sizes), "archive_invalid")
            members = {}
            for name in sorted(sizes):
                info = source.getinfo(name)
                _require(
                    info.compress_type == ZIP_STORED
                    and info.file_size == info.compress_size
                    and info.file_size <= sizes[name]
                    and not info.flag_bits,
                    "archive_invalid",
                )
                data = source.read(info)
                members[name] = data
                entry = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                entry.create_system = 3
                entry.external_attr = (0o100755 if name == executable else 0o100644) << 16
                canonical.writestr(entry, data)
    except RehearsalError:
        raise
    except (BadZipFile, NotImplementedError, RuntimeError, EOFError, ValueError, struct.error):
        raise RehearsalError("archive_invalid") from None
    _require(rebuilt.getvalue() == payload, "archive_invalid")
    return members


def _verified_zipapp(path: Path, digest: str, revision: str) -> bytes:
    outer = _read_regular(path, KIT_LIMIT, "kit_file_invalid")
    _require(hmac.compare_digest(_sha256(outer), digest), "kit_digest_mismatch")
    files = _archive(
        outer, {"PROVENANCE.json": 4096, "SHA256SUMS": 512, PYZ: KIT_LIMIT}, executable=PYZ
    )
    checksums = "".join(
        f"{_sha256(files[name])}  {name}\n" for name in ("PROVENANCE.json", PYZ)
    ).encode("ascii")
    _require(hmac.compare_digest(files["SHA256SUMS"], checksums), "archive_invalid")
    modules = _archive(
        files[PYZ], {"__main__.py": 4096, **dict.fromkeys(MODULES, MODULE_LIMIT)}, prefix=SHEBANG
    )
    launcher = f"""import sys

if sys.version_info[:3] != {PYTHON!r}:
    print("pinned_python_required", file=sys.stderr)
    raise SystemExit(2)
if sys.argv[1:] == ["--version"]:
    print("opentour-salary {revision}")
    raise SystemExit(0)

from opentour_cell.pilot.salary_runner import main
raise SystemExit(main())
""".encode()
    _require(modules["__main__.py"] == launcher, "provenance_mismatch")
    expected = {
        "schema_version": FORMAT,
        "artifact_kind": "synthetic_candidate_package",
        "source_commit": revision,
        "python_version": ".".join(map(str, PYTHON)),
        "module_sha256": {name: _sha256(modules[name]) for name in MODULES},
    }
    _require(
        _json(files["PROVENANCE.json"], "provenance_mismatch") == expected, "provenance_mismatch"
    )
    return files[PYZ]


def _private_root(root: Path) -> None:
    _require(
        root.anchor == "/" and root != Path("/") and ".." not in root.parts, "scratch_not_private"
    )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "scratch_not_private")
    except OSError:
        raise RehearsalError("scratch_not_private") from None
    finally:
        os.close(fd)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


def _run(work: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(work / PYZ), *arguments],
        cwd=work,
        env={},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=15,
    )


def _response(
    result: subprocess.CompletedProcess[bytes], code: int, out: bytes = b"", err: bytes = b""
) -> None:
    _require(
        (result.returncode, result.stdout, result.stderr) == (code, out, err), "rehearsal_failed"
    )


def _fixtures() -> tuple[bytes, bytes, list[dict[str, Any]]]:
    statements = (
        ("invented-01", "JP:\nJPY 7800–9600 per day", "JP", "ok", None),
        ("invented-02", "Commission:\nIE:\nEUR 420 per week", "IE", "review", "ambiguous_scope"),
        ("invented-03", "ALL 18 per day", "AL", "review", "ambiguous_currency"),
    )
    rows = []
    expected = []
    for listing, evidence, country, status, reason in statements:
        identity = {"listing_id": listing, "input_version": _sha256(evidence.encode())}
        rows.append(
            {
                **identity,
                "title": "Fictional rehearsal role",
                "description_text": evidence,
                "countries": [country],
                "location_text": None,
                "structured_salary": None,
            }
        )
        bands = (
            [
                {
                    "country": "JP",
                    "min": 7800,
                    "max": 9600,
                    "currency": "JPY",
                    "period": "daily",
                    "source": "parsed_description",
                    "evidence": evidence,
                    "location_label": None,
                    "level_label": None,
                }
            ]
            if status == "ok"
            else []
        )
        expected.append(
            {
                **identity,
                "schema_version": "1",
                "status": status,
                "reason_code": reason,
                "salary_bands": bands,
            }
        )
    source = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
    vocabulary = (
        b'{"schema_version":"opentour.salary.vocabulary.v1",'
        b'"countries":["AL","IE","JP"],"currencies":["ALL","EUR","JPY"]}\n'
    )
    return source, vocabulary, expected


def _rehearse(work: Path, zipapp: bytes, revision: str) -> int:
    _write_private(work / PYZ, zipapp)
    _response(_run(work, "--version"), 0, f"opentour-salary {revision}\n".encode())
    inbox = work / "inbox"
    inbox.mkdir(mode=0o700)
    source, vocabulary, expected = _fixtures()
    _write_private(inbox / "input.jsonl", source)
    _write_private(inbox / "vocabulary.json", vocabulary)
    vocab_digest = _sha256(vocabulary)
    common = ("--root", str(inbox), "--vocabulary", "vocabulary.json")

    def invoke(
        input_name: str, payload: bytes, output_name: str, binding: str = vocab_digest
    ) -> subprocess.CompletedProcess[bytes]:
        return _run(
            work,
            *common,
            "--input",
            input_name,
            "--input-sha256",
            _sha256(payload),
            "--output",
            output_name,
            "--vocabulary-sha256",
            binding,
        )

    _response(
        invoke("missing.jsonl", source, "withheld.jsonl", "0" * 64),
        1,
        err=b"vocabulary_digest_mismatch\n",
    )
    ready = f"predictions_written rows={len(expected)}\n".encode()
    _response(invoke("input.jsonl", source, "predictions.jsonl"), 0, ready)
    output = inbox / "predictions.jsonl"
    original = _read_regular(output, 32768, "rehearsal_failed")
    _require(original.endswith(b"\n"), "rehearsal_failed")
    _require(
        [_json(row, "rehearsal_failed") for row in original[:-1].split(b"\n")] == expected,
        "rehearsal_failed",
    )
    _response(invoke("input.jsonl", source, output.name), 1, err=b"output_exists\n")
    _require(_read_regular(output, 32768, "rehearsal_failed") == original, "rehearsal_failed")
    reversed_source = b"".join(reversed(source.splitlines(keepends=True)))
    _write_private(inbox / "reversed.jsonl", reversed_source)
    _response(invoke("reversed.jsonl", reversed_source, "repeated.jsonl"), 0, ready)
    _require(
        _read_regular(inbox / "repeated.jsonl", 32768, "rehearsal_failed") == original,
        "rehearsal_failed",
    )

    malformed = b'{"listing_id":"invented","listing_id":"duplicate"}\n'
    _write_private(inbox / "invalid.jsonl", malformed)
    _response(invoke("invalid.jsonl", malformed, "withheld.jsonl"), 1, err=b"duplicate_key row=1\n")
    guard = work / "guard.jsonl"
    _write_private(guard, b"invented guard\n")
    _response(invoke("input.jsonl", source, "../guard.jsonl"), 1, err=b"invalid_filename\n")
    _require(guard.read_bytes() == b"invented guard\n", "rehearsal_failed")
    _require(not os.path.lexists(inbox / "withheld.jsonl"), "rehearsal_failed")
    return len(expected)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise RehearsalError("invalid_arguments")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument("--kit", required=True, type=Path)
    parser.add_argument("--kit-sha256", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--root", required=True, type=Path)
    try:
        args = parser.parse_args(argv)
        _require(sys.version_info[:3] == PYTHON, "pinned_python_required")
        _require(
            re.fullmatch(r"[0-9a-f]{64}", args.kit_sha256)
            and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.revision),
            "invalid_arguments",
        )
        zipapp = _verified_zipapp(args.kit, args.kit_sha256, args.revision)
        _private_root(args.root)
        with tempfile.TemporaryDirectory(prefix=".salary-rehearsal-", dir=args.root) as scratch:
            count = _rehearse(Path(scratch), zipapp, args.revision)
    except (RehearsalError, OSError, subprocess.TimeoutExpired) as error:
        if isinstance(error, RehearsalError):
            code = str(error)
        elif isinstance(error, subprocess.TimeoutExpired):
            code = "rehearsal_failed"
        else:
            code = "local_io_failed"
        print(json.dumps({"status": "error", "code": code}, sort_keys=True), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": "pass",
                "fixture_kind": "generated",
                "invented_rows": count,
                "checks": dict.fromkeys(CHECKS, True),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
