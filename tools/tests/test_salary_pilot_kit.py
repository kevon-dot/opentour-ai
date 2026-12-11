"""Check committed-blob packaging and isolated replay on an invented listing."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from tools import build_salary_pilot_kit as kit


@pytest.mark.parametrize(
    ("failed_sync", "expected_code", "output_exists"),
    [
        ("file", "candidate_package_publish_failed", False),
        ("directory", "candidate_package_publication_unconfirmed", True),
    ],
)
def test_failed_package_sync_withholds_success_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failed_sync: str,
    expected_code: str,
    output_exists: bool,
) -> None:
    package = b"invented complete test archive"
    output = tmp_path / "kit.zip"
    sync = os.fsync
    observed = []

    def fail_one_sync(fd: int) -> None:
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        observed.append(kind)
        if kind == failed_sync:
            raise OSError("invented filesystem detail")
        sync(fd)

    monkeypatch.setattr(kit, "build", lambda root, revision: package)
    monkeypatch.setattr(os, "fsync", fail_one_sync)
    monkeypatch.setattr(sys, "argv", ["builder", "--revision", "0" * 40, str(output)])
    with pytest.raises(SystemExit) as failure:
        kit.main()
    assert failure.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == expected_code + "\n"
    assert observed == (["file", "directory"] if output_exists else ["file"])
    assert list(tmp_path.iterdir()) == ([output] if output_exists else [])
    if output_exists:
        assert output.read_bytes() == package


def test_reproducible_salary_kit_and_isolated_replay(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    isolated = [sys.executable, "-I", "-S", "-B"]
    command = [*isolated, str(root / "tools/build_salary_pilot_kit.py"), "--revision"]
    first, second = tmp_path / "first.zip", tmp_path / "second.zip"
    environment = {**os.environ, "GIT_DIR": str(tmp_path / "unrelated-missing-repository")}
    for target in (first, second):
        digest = subprocess.check_output(
            [*command, revision, str(target)], cwd=tmp_path, env=environment, text=True
        ).strip()
        assert digest == hashlib.sha256(target.read_bytes()).hexdigest()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    payload = first.read_bytes()
    assert payload == second.read_bytes()

    for selected, target in ((revision[:12], tmp_path / "abbreviated.zip"), (revision, first)):
        failed = subprocess.run(
            [*command, selected, str(target)], cwd=tmp_path, capture_output=True, check=False
        )
        assert failed.returncode == 2 and not failed.stdout
    assert first.read_bytes() == payload
    assert not (tmp_path / "abbreviated.zip").exists()

    modules = {
        "opentour_cell/__init__.py",
        "opentour_cell/pilot/__init__.py",
        "opentour_cell/pilot/salary_rules.py",
        "opentour_cell/pilot/salary_runner.py",
        "opentour_cell/pilot/salary_vendor.py",
    }
    with ZipFile(BytesIO(payload)) as archive:
        assert archive.namelist() == ["PROVENANCE.json", "SHA256SUMS", "opentour-salary.pyz"]
        covered = ("PROVENANCE.json", "opentour-salary.pyz")
        assert archive.read("SHA256SUMS") == "".join(
            f"{hashlib.sha256(archive.read(name)).hexdigest()}  {name}\n" for name in covered
        ).encode("ascii")
        manifest = json.loads(archive.read("PROVENANCE.json"))
        assert manifest["source_commit"] == revision
        assert manifest["artifact_kind"] == "synthetic_candidate_package"
        zipapp = archive.read("opentour-salary.pyz")
    with ZipFile(BytesIO(zipapp)) as archive:
        assert archive.namelist() == sorted({"__main__.py", *modules})
        assert set(manifest["module_sha256"]) == modules
        for name in modules:
            blob = subprocess.check_output(
                ["git", "show", f"{revision}:services/cell-runtime/src/{name}"], cwd=root
            )
            assert archive.read(name) == blob
            assert manifest["module_sha256"][name] == hashlib.sha256(blob).hexdigest()

    executable = tmp_path / "opentour-salary.pyz"
    executable.write_bytes(zipapp)
    assert (
        subprocess.check_output(
            [*isolated, str(executable), "--version"], cwd=tmp_path, env={}, text=True
        ).strip()
        == f"opentour-salary {revision}"
    )
    inbox = tmp_path / "inbox"
    inbox.mkdir(mode=0o700)
    row = {
        "listing_id": "fictional-kit-case",
        "input_version": hashlib.sha256(b"fictional kit snapshot").hexdigest(),
        "title": "Fictional boat dispatcher",
        "description_text": "Schedules boat departures.",
        "location_text": None,
        "countries": ["IE"],
        "structured_salary": {
            "baseSalary": {"currency": "EUR", "value": {"value": 54000, "unitText": "YEAR"}}
        },
    }
    source = (json.dumps(row) + "\n").encode("utf-8")
    input_file = inbox / "invented.jsonl"
    input_file.write_bytes(source)
    input_file.chmod(0o600)
    result = subprocess.check_output(
        [
            *isolated,
            str(executable),
            "--root",
            str(inbox),
            "--input",
            input_file.name,
            "--input-sha256",
            hashlib.sha256(source).hexdigest(),
            "--output",
            "predictions.jsonl",
        ],
        cwd=tmp_path,
        env={},
    )
    assert result == b"predictions_written rows=1\n"
    prediction = json.loads((inbox / "predictions.jsonl").read_bytes())
    assert prediction["listing_id"] == row["listing_id"]
    assert prediction["status"] == "ok"
    assert prediction["salary_bands"][0]["min"] == 54000
    assert prediction["salary_bands"][0]["source"] == "structured"
    assert prediction["salary_bands"][0]["evidence"] == "/structured_salary/baseSalary/value"
