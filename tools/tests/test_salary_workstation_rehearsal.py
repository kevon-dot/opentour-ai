"""Invented kit and rejection controls for the standalone workstation rehearsal."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]
INTERPRETER = [sys.executable, "-I", "-S", "-B"]
REHEARSAL = ROOT / "tools/rehearse_salary_pilot_workstation.py"


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _zip(payloads: dict[str, bytes], *, prefix: bytes = b"", executable: str = "") -> bytes:
    stream = io.BytesIO()
    stream.write(prefix)
    with ZipFile(stream, "w", ZIP_STORED) as archive:
        for name, payload in sorted(payloads.items()):
            entry = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (0o100755 if name == executable else 0o100644) << 16
            archive.writestr(entry, payload)
    return stream.getvalue()


@pytest.fixture(scope="module")
def built_kit(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    kit = tmp_path_factory.mktemp("salary-kit") / "invented.zip"
    subprocess.run(
        [
            *INTERPRETER,
            str(ROOT / "tools/build_salary_pilot_kit.py"),
            "--revision",
            revision,
            str(kit),
        ],
        capture_output=True,
        check=True,
    )
    return kit, revision


@pytest.fixture
def private_root(tmp_path: Path) -> Path:
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    return root


def _run(root: Path, kit: Path, sha: str, revision: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            *INTERPRETER,
            str(REHEARSAL),
            "--kit",
            str(kit),
            "--kit-sha256",
            sha,
            "--revision",
            revision,
            "--root",
            str(root),
        ],
        cwd=root.parent,
        env={},
        text=True,
        capture_output=True,
        check=False,
    )


def _assert_reject(result: subprocess.CompletedProcess[str], code: str) -> None:
    assert result.returncode == 2
    assert result.stdout == ""
    assert json.loads(result.stderr) == {"status": "error", "code": code}


def test_rehearsal_executes_only_invented_checks_and_removes_scratch(
    built_kit: tuple[Path, str], private_root: Path
) -> None:
    kit, revision = built_kit
    digest = _digest(kit.read_bytes())
    result = _run(private_root, kit, digest, revision)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["status"] == "pass"
    assert evidence["fixture_kind"] == "generated"
    assert evidence["invented_rows"] >= 3
    assert evidence["checks"] == {
        "archive_integrity": True,
        "isolated_runtime": True,
        "prediction_evidence": True,
        "vocabulary_digest_gate": True,
        "publication_no_clobber": True,
        "input_rejection": True,
        "path_rejection": True,
    }
    assert result.stdout.count("\n") == 1
    assert list(private_root.iterdir()) == []
    assert _digest(kit.read_bytes()) == digest


def test_outer_digest_is_checked_before_archive_decoding(
    built_kit: tuple[Path, str], private_root: Path
) -> None:
    kit, revision = built_kit
    corrupt = private_root.parent / "invalid.zip"
    corrupt.write_bytes(b"invented invalid zip content")
    wrong = _run(private_root, corrupt, _digest(kit.read_bytes()), revision)
    _assert_reject(wrong, "kit_digest_mismatch")
    matching = _run(private_root, corrupt, _digest(corrupt.read_bytes()), revision)
    _assert_reject(matching, "archive_invalid")
    assert list(private_root.iterdir()) == []


@pytest.mark.parametrize(
    ("member", "expected_error"),
    [
        ("unexpected-invented-member.txt", "archive_invalid"),
        ("opentour_cell/pilot/salary_rules.py", "provenance_mismatch"),
        ("__main__.py", "provenance_mismatch"),
    ],
)
def test_inner_member_tampering_rejects_even_with_valid_outer_checksums(
    built_kit: tuple[Path, str], private_root: Path, member: str, expected_error: str
) -> None:
    kit, revision = built_kit
    with ZipFile(kit) as outer:
        provenance = outer.read("PROVENANCE.json")
        with ZipFile(io.BytesIO(outer.read("opentour-salary.pyz"))) as inner:
            payloads = {name: inner.read(name) for name in inner.namelist()}
    payloads[member] = payloads.get(member, b"") + b"\n# invented tamper marker\n"
    fixtures_in_kit = _zip(payloads, prefix=b"#!/usr/bin/env python3\n")
    checksums = (
        f"{_digest(provenance)}  PROVENANCE.json\n{_digest(fixtures_in_kit)}  opentour-salary.pyz\n"
    ).encode()
    fake = private_root.parent / "unexpected.zip"
    fake.write_bytes(
        _zip(
            {
                "PROVENANCE.json": provenance,
                "SHA256SUMS": checksums,
                "opentour-salary.pyz": fixtures_in_kit,
            },
            executable="opentour-salary.pyz",
        )
    )
    _assert_reject(_run(private_root, fake, _digest(fake.read_bytes()), revision), expected_error)
    assert list(private_root.iterdir()) == []


def test_identity_mismatch_cannot_open_rehearsal(
    built_kit: tuple[Path, str], private_root: Path
) -> None:
    kit, revision = built_kit
    other_revision = ("0" if revision[0] != "0" else "1") + revision[1:]
    _assert_reject(
        _run(private_root, kit, _digest(kit.read_bytes()), other_revision),
        "provenance_mismatch",
    )
    assert list(private_root.iterdir()) == []


def test_group_readable_scratch_holds_rehearsal(
    built_kit: tuple[Path, str], private_root: Path
) -> None:
    kit, revision = built_kit
    private_root.chmod(0o750)
    _assert_reject(
        _run(private_root, kit, _digest(kit.read_bytes()), revision),
        "scratch_not_private",
    )
    assert list(private_root.iterdir()) == []


def test_symlinked_scratch_root_holds_rehearsal(
    built_kit: tuple[Path, str], private_root: Path
) -> None:
    kit, revision = built_kit
    link = private_root.parent / "alias"
    link.symlink_to(private_root, target_is_directory=True)
    _assert_reject(_run(link, kit, _digest(kit.read_bytes()), revision), "scratch_not_private")
    assert list(private_root.iterdir()) == []
