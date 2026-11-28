"""Offline release and lifecycle checks for the customer-host executable."""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

HOST = Path(__file__).resolve().parents[2] / "integrations/worker-host"


def load(name):
    spec = importlib.util.spec_from_file_location(name, HOST / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = load("build_launcher")
launcher = load("host_launcher")


def fixture_zip(path, changes=None):
    files = {
        "PROVENANCE.json": json.dumps(
            {
                "source_repository": "kevon-dot/opentour-ai",
                "python_version": "3.12.16",
                "source_commit": "a" * 40,
                "platform_root_pin_bundled": False,
            }
        ).encode(),
        "opentour-slack.pyz": b"generated archive",
    }
    if changes:
        files.update(changes)
    listing = "".join(
        hashlib.sha256(raw).hexdigest() + "  " + name + "\n" for name, raw in sorted(files.items())
    )
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.writestr("SHA256SUMS", listing)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_release_reproducibility_inventory_and_foreign_pin(tmp_path):
    kit = tmp_path / "worker.zip"
    digest = fixture_zip(kit)
    a, b = tmp_path / "first", tmp_path / "second"
    first = builder.build(kit, digest, a)
    assert builder.build(kit, digest, b) == first
    release, meta, files = launcher.package(a)
    assert release == first and meta["source_commit"] == "a" * 40
    assert (launcher.HOST / "opentour-cycle.service").as_posix() in files
    assert b"ExecStartPre=" in files[(launcher.HOST / "opentour-cycle.service").as_posix()]
    probe = subprocess.run(
        [sys.executable, "-I", str(a), "version"], capture_output=True, check=True
    )
    assert json.loads(probe.stdout)["release_sha256"] == first
    with pytest.raises(ValueError):
        builder.build(kit, "f" * 64, tmp_path / "no-output")
    assert not (tmp_path / "no-output").exists()


@pytest.mark.parametrize("name", ["../outside", "/out", "x//alias", "x/./alias", "x\\y"])
def test_untrusted_member_is_never_staged(tmp_path, name):
    kit, app = tmp_path / "worker.zip", tmp_path / "pilot"
    builder.build(kit, fixture_zip(kit, {name: b"generated"}), app)
    with pytest.raises(launcher.Hold, match="unsafe_archive_path"):
        launcher.package(app)


def test_partial_activation_rolls_back_only_new_units(tmp_path, monkeypatch):
    units = tmp_path / "units"
    release = tmp_path / "release"
    units.mkdir()
    (release / launcher.HOST).mkdir(parents=True)
    monkeypatch.setattr(launcher, "UNITS", units)
    monkeypatch.setattr(launcher, "CURRENT", tmp_path / "current")
    previous, failed = "generated-previous.service", "generated-new.service"
    monkeypatch.setattr(launcher, "SERVICES", (previous, failed))
    ops = []

    def run(argv):
        ops.append(argv[1:])
        if argv[1] == "enable":
            return subprocess.CompletedProcess(argv, 1, b"")
        if argv[1] in ("is-enabled", "is-active"):
            return subprocess.CompletedProcess(argv, 0 if argv[-1] == previous else 1, b"")
        return subprocess.CompletedProcess(argv, 0, b"")

    monkeypatch.setattr(launcher, "run", run)
    with pytest.raises(launcher.Hold, match="systemd_operation_failed"):
        launcher.activate(release)
    assert ["stop", failed] in ops and ["disable", failed] in ops
    assert ["stop", previous] not in ops and ["disable", previous] not in ops


def test_existing_manual_unit_is_untouched(tmp_path, monkeypatch):
    manual = tmp_path / launcher.SERVICES[0]
    manual.write_text("generated existing unit")
    monkeypatch.setattr(launcher, "CURRENT", tmp_path / "current")
    monkeypatch.setattr(launcher, "UNITS", tmp_path)
    with pytest.raises(launcher.Hold, match="existing_installation_conflict"):
        launcher.activate(tmp_path / "elsewhere")
    assert manual.read_text() == "generated existing unit" and not launcher.CURRENT.exists()


def test_damaged_installed_member_denied_before_uninstall(tmp_path, monkeypatch):
    # Simulate ownership only. The Linux systemd witness checks actual OS ownership.
    lstat = os.lstat

    def owned(path, *, directory=False):
        assert path.is_dir() if directory else path.is_file()
        assert not path.is_symlink() and not lstat(path).st_mode & 0o022

    monkeypatch.setattr(launcher, "trusted", owned)
    monkeypatch.setattr(launcher, "RELEASES", tmp_path)
    release = tmp_path / "generated"
    files = {"one/nested": b"v1"}
    launcher.stage(release, files)
    launcher.stage(release, files)
    with pytest.raises(launcher.Hold, match="installed_release_changed"):
        launcher.stage(release, {"one/nested": b"v2"})
    (release / "one/nested").write_text("changed")
    with pytest.raises(launcher.Hold):
        launcher.uninstall(release, files)
    assert release.exists()
    shutil.rmtree(release)


def test_runtime_requires_vendor_archive_and_installed_bytes(tmp_path, monkeypatch):
    import tarfile

    root = tmp_path / "opt"
    python = root / "python/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"generated runtime")
    package = root / "python-runtime.tgz"
    with tarfile.open(package, "w:gz") as archive:
        archive.add(root / "python", "python")
    expected = hashlib.sha256(package.read_bytes()).hexdigest()
    monkeypatch.setattr(launcher, "PREFIX", root)
    monkeypatch.setattr(launcher, "PYTHON", python)
    monkeypatch.setattr(launcher, "trusted", lambda *args, **kwargs: None)
    assert launcher.runtime_ready({launcher.platform.machine(): expected})
    assert not launcher.runtime_ready({launcher.platform.machine(): "f" * 64})
    python.write_bytes(b"changed runtime")
    assert not launcher.runtime_ready({launcher.platform.machine(): expected})
