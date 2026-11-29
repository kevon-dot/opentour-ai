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


@pytest.fixture
def manager(tmp_path, monkeypatch):
    units, release = tmp_path / "units", tmp_path / "release"
    units.mkdir()
    (release / launcher.HOST).mkdir(parents=True)
    previous, new = "generated-previous.service", "generated-new.service"
    names = (previous, new)
    state = {name: [name == previous, name == previous] for name in names}
    ops = []
    faults = {}
    monkeypatch.setattr(launcher, "UNITS", units)
    monkeypatch.setattr(launcher, "CURRENT", tmp_path / "current")
    monkeypatch.setattr(launcher, "SERVICES", names)
    monkeypatch.setattr(launcher, "socket_unit", lambda _: "generated-slack.service")

    def run(argv):
        _, action, *args = argv
        ops.append([action, *args])
        code, output = 0, b""
        if action == "show":
            name, prop, _ = args
            if prop == "--property=FragmentPath" and (units / name).is_symlink():
                output = os.fsencode(release / launcher.HOST / name)
            elif prop == "--property=DropInPaths":
                output = faults.get("drop", "").encode()
        if action in ("is-enabled", "is-active"):
            is_active = action == "is-active"
            if not state[args[-1]][0 if is_active else 1]:
                code = 3 if is_active else 1
        if action == "enable":
            for name in names:
                state[name][:] = [True, True]
            error = faults.get("enable")
            if isinstance(error, Exception):
                raise error
            code = error or 0
        if action in ("stop", "disable"):
            if faults.get("rollback"):
                raise OSError("generated disconnected manager")
            state[args[-1]][0 if action == "stop" else 1] = False
        return subprocess.CompletedProcess(argv, code, output)

    monkeypatch.setattr(launcher, "run", run)
    return release, state, ops, faults


@pytest.mark.parametrize(
    "failure", [1, OSError("generated unavailable"), subprocess.TimeoutExpired("systemctl", 30)]
)
def test_partial_activation_rolls_back_only_new_units(manager, failure):
    release, state, ops, faults = manager
    faults["enable"] = failure
    with pytest.raises((launcher.Hold, OSError, subprocess.TimeoutExpired)):
        launcher.activate(release)
    for name, flags in state.items():
        previous = name == "generated-previous.service"
        assert flags == [previous, previous]
        assert (["stop", name] in ops) == (not previous)
        assert (["disable", name] in ops) == (not previous)
    assert release.with_suffix(".slack-unit").read_text() == "generated-slack.service\n"


def test_partial_activation_without_confirmed_rollback_holds(manager):
    release, _, _, faults = manager
    faults.update(enable=1, rollback=True)
    with pytest.raises(launcher.Hold, match="systemd_state_unconfirmed_check_owned_cycle"):
        launcher.activate(release)


def test_effective_unit_requires_approved_fragment_without_dropins(manager):
    release, _, ops, faults = manager
    faults["drop"] = "/etc/systemd/system/generated-new.service.d/manual.conf"
    with pytest.raises(launcher.Hold, match="unexpected_effective_service"):
        launcher.activate(release)
    assert all(call[0] != "enable" for call in ops)
    assert not os.path.lexists(launcher.CURRENT)
    del faults["drop"]
    launcher.activate(release)
    assert ["enable", "--now", *launcher.SERVICES] in ops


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
        archive.add(python, "python/bin/python3", recursive=False)
    expected = hashlib.sha256(package.read_bytes()).hexdigest()
    monkeypatch.setattr(launcher, "PREFIX", root)
    monkeypatch.setattr(launcher, "PYTHON", python)

    def trusted(path, *, directory=False):
        if path.is_relative_to(root):
            launcher.require(
                not path.is_symlink() and not path.lstat().st_mode & 0o022,
                "insecure fixture",
            )

    monkeypatch.setattr(launcher, "trusted", trusted)
    assert launcher.runtime_ready({launcher.platform.machine(): expected})
    assert not launcher.runtime_ready({launcher.platform.machine(): "f" * 64})
    python.parent.chmod(0o777)
    assert not launcher.runtime_ready({launcher.platform.machine(): expected})
    python.parent.chmod(0o755)
    extra = root / "python/lib/generated-neutral.txt"
    extra.parent.mkdir()
    extra.touch(mode=0o644)
    assert launcher.runtime_ready({launcher.platform.machine(): expected})
    extra.chmod(0o666)
    assert not launcher.runtime_ready({launcher.platform.machine(): expected})
    extra.unlink()
    extra.symlink_to(package)
    assert not launcher.runtime_ready({launcher.platform.machine(): expected})
    extra.unlink()
    extra.parent.chmod(0o777)
    assert not launcher.runtime_ready({launcher.platform.machine(): expected})
    extra.parent.chmod(0o755)
    python.write_bytes(b"changed runtime")
    assert not launcher.runtime_ready({launcher.platform.machine(): expected})


def test_socket_requires_actual_venv_entry_and_enrolled_operands(tmp_path, monkeypatch):
    venv, data, release = (tmp_path / name for name in ("venv", "data", "release"))
    python = tmp_path / "python3"
    python.touch()
    (venv / "bin").mkdir(parents=True)
    interpreter = venv / "bin/python"
    interpreter.symlink_to(python)
    monkeypatch.setattr(launcher, "VENV", venv)
    monkeypatch.setattr(launcher, "DATA", data)
    monkeypatch.setattr(launcher, "PYTHON", python)
    args = list(
        map(
            os.fsencode,
            [interpreter, "-I", "-B", "opentour-slack.pyz", "slack", data / "slack.json"],
        )
    )
    assert launcher.socket_command(args, release, python, release)
    assert launcher.socket_command(args + [b"--auto-flush-zapier"], release, python, release)
    for other in (
        [os.fsencode(python), *args[1:]],
        [*args[:3], b"generated.py", *args[3:]],
        [*args[:3], b"--auto-flush-zapier", *args[3:]],
        [*args[:-1], b"foreign.json"],
        [*args, b"extra"],
        [args[0], b"-B", b"-B", *args[3:]],
    ):
        assert not launcher.socket_command(other, release, python, release)
    assert not launcher.socket_command(args, data, python, release)
    assert not launcher.socket_command(args, release, tmp_path / "foreign", release)


@pytest.mark.parametrize(
    "state,rc,allowed",
    [
        (b"active", 0, False),
        (b"activating", 0, False),
        (b"", 1, False),
        (b"inactive", 0, True),
        (b"failed", 0, True),
    ],
)
def test_uninstall_confirms_bound_socket_stopped_even_if_binding_changed(
    tmp_path, monkeypatch, state, rc, allowed
):
    release = tmp_path / "release"
    release.mkdir()
    prior = release.with_suffix(".slack-unit")
    prior.write_text("old.service")
    monkeypatch.setattr(launcher, "validate", lambda *_: None)
    monkeypatch.setattr(launcher, "UNITS", tmp_path / "units")
    monkeypatch.setattr(launcher, "CURRENT", tmp_path / "current")
    monkeypatch.setattr(
        launcher, "socket_unit", lambda path: "old.service" if path == prior else "new.service"
    )
    ops = []

    def run(args):
        ops.append(args)
        previous = args[2] == "old.service"
        return subprocess.CompletedProcess(
            args, rc if previous else 0, state if previous else b"inactive"
        )

    monkeypatch.setattr(launcher, "run", run)
    if allowed:
        launcher.uninstall(release, {})
        assert not prior.exists()
        assert {args[2] for args in ops} == {"old.service", "new.service"}
    else:
        with pytest.raises(launcher.Hold, match="workspace_admin_stop_external_socket"):
            launcher.uninstall(release, {})
        assert prior.exists() and release.exists()
    assert all(args[1] == "show" for args in ops)


def test_private_environments_require_site_and_protect_optional_cycle(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    site, cycle = config / "site.env", config / "cycle.env"
    monkeypatch.setattr(launcher, "SITE_ENV", site)

    def trusted(path, *, directory=False):
        if path.is_relative_to(config):
            launcher.require(
                not path.is_symlink() and not path.lstat().st_mode & 0o022, "insecure fixture"
            )

    monkeypatch.setattr(launcher, "trusted", trusted)
    assert not launcher.private_environments()
    site.touch(mode=0o600)
    assert launcher.private_environments()
    cycle.touch(mode=0o600)
    assert launcher.private_environments()
    cycle.chmod(0o644)
    assert not launcher.private_environments()
    cycle.unlink()
    cycle.symlink_to(site)
    assert not launcher.private_environments()
    cycle.unlink()
    config.chmod(0o777)
    assert not launcher.private_environments()


def test_service_uses_enrolled_venv_and_hash_locked_dependencies(tmp_path, monkeypatch):
    release = tmp_path / "pilot-releases/release"
    (release / "integrations/slack").mkdir(parents=True)
    venv = tmp_path / "pilot-venv"
    base = tmp_path / "python"
    controller = load("controller_check")
    (release / "integrations/slack/requirements.txt").write_text("slack-sdk==3.47.0\n")
    from types import SimpleNamespace

    actual = SimpleNamespace(version="3.47.0", locate_file=lambda _: venv)
    monkeypatch.setattr(controller.sys, "prefix", str(venv))
    monkeypatch.setattr(controller.sys, "base_prefix", str(base))
    monkeypatch.setattr(controller.sys, "version_info", (3, 12, 16))
    monkeypatch.setattr(controller.metadata, "distribution", lambda _: actual)
    # Metadata mismatch rejects before any optional native import is needed by repository pytest.
    actual.version = "0.0"
    with pytest.raises(ValueError, match="dependency_mismatch"):
        controller.runtime(release)
    actual.version = "3.47.0"
    actual.locate_file = lambda _: base
    with pytest.raises(ValueError, match="dependency_mismatch"):
        controller.runtime(release)
    monkeypatch.setattr(controller.sys, "prefix", str(base))
    with pytest.raises(ValueError, match="foreign_controller_interpreter"):
        controller.runtime(release)


@pytest.mark.parametrize(
    "setting",
    ["explicit_recipient", "approval_requests", "zapier", "zapier_destination_sha256", "hook"],
)
def test_training_registry_refuses_delivery_configuration(monkeypatch, setting):
    from types import SimpleNamespace

    controller = load("controller_check")
    monkeypatch.delenv("OPENTOUR_ZAPIER_HOOK_URL", raising=False)
    config = SimpleNamespace(
        explicit_recipient=False,
        approval_requests=False,
        zapier=False,
        zapier_destination_sha256="",
    )
    controller.check_delivery(controller.PUBLIC_TRAINING_REGISTRY, config)
    if setting == "hook":
        monkeypatch.setenv("OPENTOUR_ZAPIER_HOOK_URL", "configured")
    elif setting == "zapier_destination_sha256":
        config.zapier_destination_sha256 = "a" * 64
    else:
        setattr(config, setting, True)
    with pytest.raises(ValueError, match="training_only_delivery_configured"):
        controller.check_delivery(controller.PUBLIC_TRAINING_REGISTRY, config)
    controller.check_delivery("generated-standard-registry", config)


def qualified_real_runtime_and_dependency_hold(release):
    """Offline Linux qualification invoked explicitly with a disposable staged release and venv."""
    root = release.parent.parent
    venv, base = root / "pilot-venv", root / "python"
    script = release / launcher.HOST / "controller_check.py"

    def probe(binary):
        return subprocess.run(
            [str(binary), "-I", "-B", str(script), "--runtime"], check=False
        ).returncode

    assert probe(venv / "bin/python") == 0
    assert probe(base / "bin/python3") == 1
    dist = next((venv / "lib/python3.12/site-packages").glob("slack_sdk-*.dist-info"))
    saved = dist.with_suffix(".offline-qualification")
    dist.rename(saved)
    try:
        assert probe(venv / "bin/python") == 1
    finally:
        saved.rename(dist)
    assert probe(venv / "bin/python") == 0


def test_venv_rejects_writable_directory_foreign_link_and_wrong_base(tmp_path, monkeypatch):
    prefix = tmp_path / "opt"
    venv = prefix / "pilot-venv"
    release = prefix / "pilot-releases/release"
    checker = release / launcher.HOST / "controller_check.py"
    checker.parent.mkdir(parents=True)
    checker.touch()
    base = prefix / "python/bin/python3"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"generated interpreter")
    binary = venv / "bin/python"
    binary.parent.mkdir(parents=True)
    binary.symlink_to(base)
    packages = venv / "lib/python3.12/site-packages"
    packages.mkdir(parents=True)
    monkeypatch.setattr(launcher, "PREFIX", prefix)
    monkeypatch.setattr(launcher, "VENV", venv)
    monkeypatch.setattr(launcher, "PYTHON", base)

    def trusted(path, *, directory=False):
        if path.is_relative_to(prefix):
            launcher.require(not path.lstat().st_mode & 0o022, "insecure fixture")

    monkeypatch.setattr(launcher, "trusted", trusted)
    monkeypatch.setattr(launcher, "controller_probe", lambda *_: subprocess.CompletedProcess([], 0))
    assert launcher.venv_ready(release)
    packages.chmod(0o777)
    assert not launcher.venv_ready(release)
    packages.chmod(0o755)
    foreign = tmp_path / "foreign"
    foreign.touch()
    ref = packages / "foreign"
    ref.symlink_to(foreign)
    assert not launcher.venv_ready(release)
    ref.unlink()
    binary.unlink()
    binary.write_bytes(b"wrong interpreter")
    assert not launcher.venv_ready(release)
