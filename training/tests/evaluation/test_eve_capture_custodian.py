"""Exercise the installed custodian command against generated private source and model fixtures."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_capture_custodian as cli
from opentour_training.training import eve_dev_capture as capture
from opentour_training.training import eve_sft as eve
from test_eve_scan_capture import INTAKE, MAXIMUM, _model_bytes
from test_eve_scan_capture import inference as inference
from test_eve_scan_capture import site as site


def substitute_directory(stage, service, handoff, monkeypatch, destination):
    original = getattr(cli.scan, stage)

    def substitute(*args):
        result = original(*args)
        original_dir = handoff.with_name("original-handoff")
        handoff.rename(original_dir)
        if destination == "worker":
            handoff.symlink_to(service.directory, target_is_directory=True)
        else:
            handoff.mkdir(mode=0o700)
        return result

    monkeypatch.setattr(cli.scan, stage, substitute)


def write(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


@pytest.fixture
def command(tmp_path, site, monkeypatch):
    owner, handoff = tmp_path.resolve() / "owner", tmp_path.resolve() / "handoff"
    owner.mkdir(mode=0o700)
    handoff.mkdir(mode=0o700)
    site.service.directory = owner

    def open_scan(directory, org, workspace, channel):
        if (directory, org, workspace, channel) != (owner, "org", "team", "channel"):
            raise ValueError("denied foreign scope")
        return site.service

    monkeypatch.setitem(
        sys.modules,
        "opentour_cell.pilot.eve_scan",
        SimpleNamespace(open_eve_scan_service=open_scan),
    )
    write(handoff / "manifest.json", eb.manifest_to_json(site.manifest))
    argv = [
        "--directory",
        str(owner),
        "--handoff-dir",
        str(handoff),
        "--actor",
        "owner",
        "--organization",
        "org",
        "--workspace",
        "team",
        "--channel",
        "channel",
        "--intake-revision",
        INTAKE,
        "--manifest-digest",
        site.manifest.manifest_digest,
        "--max-new-tokens",
        str(MAXIMUM),
    ]
    return handoff, argv


def test_prepare_capture_assess_and_redelivery(command, site, inference, capsys):
    handoff, args = command
    for _ in range(2):
        assert cli.main(["prepare", *args]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "state": "prepared",
            "evidence_tier": "generated",
        }
    source = handoff / "request.json"
    assert source.stat().st_mode & 0o777 == 0o600
    request = source.read_bytes()
    assert all(
        s not in request
        for s in (
            b"private-development-reference",
            b"private-metadata",
            b"reserved-family",
            b"hidden-answer",
        )
    )
    weights = handoff / "weights"
    weights.mkdir()
    for name in eve.MODEL_FILES:
        (weights / name).write_bytes(_model_bytes(name))
    capture.capture(source, hashlib.sha256(request).hexdigest(), weights, handoff / "capture.json")
    write(handoff / "development-judgments.json", [asdict(row) for row in site.key])
    for _ in range(2):
        assert cli.main(["assess", *args]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "state": "assessed",
            "evidence_tier": "generated",
        }
    finding = handoff / "assessment.json"
    result = json.loads(finding.read_bytes())
    assert finding.stat().st_mode & 0o777 == 0o600
    assert (
        result["verified"] == 3
        and result["fixes"] == 1
        and result["material_recurring_residual"] is True
    )
    assert "dev-0" not in finding.read_text() and result["evidence_tier"] == "generated"


@pytest.mark.parametrize(
    "bad",
    [
        "actor",
        "scope",
        "source",
        "manifest",
        "tokens",
        "park",
        "scope_drift",
        "world_readable",
        "symlink",
        "hardlink",
        "oversized",
        "public_directory",
        "inside_owner",
        "unconfigured",
        "replace_worker",
        "replace_sibling",
        "conflict",
        "duplicate_key",
        "malformed_cli",
    ],
)
def test_unsafe_or_stale_preparation_never_publishes(command, site, capsys, monkeypatch, bad):
    handoff, args = command
    manifest = handoff / "manifest.json"
    if bad in ("actor", "scope", "source", "manifest", "tokens"):
        arg = {
            "actor": "--actor",
            "scope": "--channel",
            "source": "--intake-revision",
            "manifest": "--manifest-digest",
            "tokens": "--max-new-tokens",
        }[bad]
        args[args.index(arg) + 1] = "30" if bad == "tokens" else "private-sentinel"
    elif bad == "park":
        site.watch["state"] = "parked"
    elif bad == "scope_drift":
        original = cli.scan.prepare_current_scan

        def drift(*a):
            req = original(*a)
            site.watch["generation"] += 1
            return req

        monkeypatch.setattr(cli.scan, "prepare_current_scan", drift)
    elif bad == "world_readable":
        manifest.chmod(0o644)
    elif bad in ("symlink", "hardlink"):
        fn = handoff / "other.json"
        manifest.rename(fn)
        if bad == "symlink":
            manifest.symlink_to(fn)
        else:
            manifest.hardlink_to(fn)
    elif bad == "oversized":
        monkeypatch.setattr(cli, "LIMIT", manifest.stat().st_size - 1)
    elif bad == "inside_owner":
        handoff.rename(site.service.directory / "inside")
        args[args.index("--handoff-dir") + 1] = str(site.service.directory / "inside")
    elif bad.startswith("replace_"):
        substitute_directory("prepare_current_scan", site.service, handoff, monkeypatch, bad[8:])
    elif bad == "unconfigured":
        monkeypatch.setitem(
            sys.modules,
            "opentour_cell.pilot.eve_scan",
            SimpleNamespace(open_eve_scan_service=lambda *_: None),
        )
    elif bad == "public_directory":
        handoff.chmod(0o755)
    elif bad == "conflict":
        write(handoff / "request.json", {"old": "private-sentinel"})
    elif bad == "duplicate_key":
        manifest.write_text('{"body":{},"body":{}}')
    else:
        args += ["--private-sentinel", "private-value"]
    assert cli.main(["prepare", *args]) == 2
    reported = capsys.readouterr()
    assert json.loads(reported.out) == {"state": "held"} and not reported.err
    if bad == "conflict":
        assert json.loads((handoff / "request.json").read_bytes()) == {"old": "private-sentinel"}
    else:
        assert not (handoff / "request.json").exists()
        assert not (handoff.with_name("original-handoff") / "request.json").exists()
        assert not (site.service.directory / "request.json").exists()


@pytest.mark.parametrize(
    "bad",
    [
        "no_request",
        "changed_request",
        "extra_judgment",
        "protected_key",
        "bad_boolean",
        "duplicate_case",
        "malformed_receipt",
        "withdrawal_before_publish",
        "replace_worker",
        "replace_sibling",
    ],
)
def test_assessment_holds_and_scrubs_diagnostics(
    command, site, inference, capsys, monkeypatch, bad
):
    handoff, args = command
    assert cli.main(["prepare", *args]) == 0
    capsys.readouterr()
    source = handoff / "request.json"
    weights = handoff / "weights"
    weights.mkdir()
    for name in eve.MODEL_FILES:
        (weights / name).write_bytes(_model_bytes(name))
    capture.capture(
        source, hashlib.sha256(source.read_bytes()).hexdigest(), weights, handoff / "capture.json"
    )
    key = [asdict(row) for row in site.key]
    if bad == "no_request":
        source.unlink()
    elif bad == "changed_request":
        source.write_text("{}")
    elif bad == "extra_judgment":
        key[0]["private-sentinel"] = "unrelated"
    elif bad == "protected_key":
        key[0]["case_id"] = "reserved"
    elif bad == "bad_boolean":
        key[0]["disputed"] = "false"
    elif bad == "duplicate_case":
        key[0] = key[1]
    elif bad.startswith("replace_"):
        substitute_directory("assess_current_scan", site.service, handoff, monkeypatch, bad[8:])
    elif bad == "malformed_receipt":
        (handoff / "capture.json").write_text("{private-sentinel}")
    else:
        original = cli.scan.assess_current_scan

        def withdraw(*a):
            r = original(*a)
            site.watch["state"] = "parked"
            return r

        monkeypatch.setattr(cli.scan, "assess_current_scan", withdraw)
    write(handoff / "development-judgments.json", key)
    assert cli.main(["assess", *args]) == 2
    reported = capsys.readouterr()
    assert json.loads(reported.out) == {"state": "held"} and not reported.err
    assert not (handoff / "assessment.json").exists()
    assert not (handoff.with_name("original-handoff") / "assessment.json").exists()
    assert not (site.service.directory / "assessment.json").exists()
