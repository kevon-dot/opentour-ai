"""Install the verified EVE controller release on its customer-owned Linux host."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import platform
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any
from zipfile import BadZipFile, ZipFile

PREFIX = Path("/opt/opentour")
RELEASES = PREFIX / "pilot-releases"
CURRENT = RELEASES / "current"
UNITS = Path("/etc/systemd/system")
DATA = Path("/var/lib/opentour-worker")
PYTHON = PREFIX / "python/bin/python3"
VENV = PREFIX / "pilot-venv"
SITE_ENV = Path("/etc/opentour-worker/site.env")
SERVICES = ("opentour-cycle.service",)
SOCKET_BINDING = Path("/etc/opentour-worker/slack-unit")
HOST = Path("integrations/worker-host")
SYSTEMCTL = "/usr/bin/systemctl"


class Hold(ValueError):
    pass


def require(condition: object, code: str) -> None:
    if not condition:
        raise Hold(code)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def trusted(path: Path, *, directory: bool = False) -> None:
    s = path.lstat()
    require(
        (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode) and s.st_nlink == 1)
        and s.st_uid == 0
        and not s.st_mode & 0o022,
        "root_owned_install_path_required",
    )


def root_directory(path: Path) -> None:
    if not path.exists():
        path.mkdir(mode=0o755)
        path.chmod(0o755)
    trusted(path, directory=True)


def package(filename: Path) -> tuple[str, dict[str, Any], dict[str, bytes]]:
    content = filename.read_bytes()
    with ZipFile(io.BytesIO(content)) as launcher:
        manifest = json.loads(launcher.read("release.json"))
        require(
            set(launcher.namelist()) == set(manifest["files"]) | {"release.json"}
            and len(launcher.namelist()) == len(set(launcher.namelist())),
            "invalid_launcher_inventory",
        )
        files = {name: launcher.read(name) for name in manifest["files"]}
    require(
        all(sha(data) == manifest["files"][name] for name, data in files.items()),
        "launcher_digest_mismatch",
    )
    worker = files.pop("worker.zip")
    files.pop("__main__.py")
    require(sha(worker) == manifest["worker_sha256"], "worker_zip_digest_mismatch")
    with ZipFile(io.BytesIO(worker)) as kit:
        require(len(kit.namelist()) == len(set(kit.namelist())), "duplicate_kit_entry")
        entries = {name: kit.read(name) for name in kit.namelist()}
    inventory = {}
    for line in entries["SHA256SUMS"].decode("ascii").splitlines():
        value, name = line.split("  ", 1)
        require(name not in inventory, "duplicate_kit_entry")
        inventory[name] = value
    require(
        inventory == {n: sha(d) for n, d in entries.items() if n != "SHA256SUMS"},
        "kit_manifest_mismatch",
    )
    meta = json.loads(entries["PROVENANCE.json"])
    require(
        re.fullmatch(r"[0-9a-f]{40}", meta["source_commit"])
        and meta["python_version"] == "3.12.16"
        and meta["source_repository"] == "kevon-dot/opentour-ai",
        "wrong_worker_release",
    )
    for name, data in files.items():
        target = (HOST / name).as_posix()
        require(target not in entries or entries[target] == data, "host_asset_conflict")
        if name in SERVICES:
            data = data.replace(b"/opt/opentour/current/", b"/opt/opentour/pilot-releases/current/")
            data = data.replace(
                b"/opt/opentour/python/bin/python3 ", b"/opt/opentour/pilot-venv/bin/python "
            )
            preflight = (
                b"Type=exec\nExecStartPre=/opt/opentour/pilot-venv/bin/python -I -B "
                b"/opt/opentour/pilot-releases/current/integrations/worker-host/controller_check.py\n"
            )
            data = data.replace(b"ExecStart=", preflight + b"ExecStart=", 1)
        entries[target] = data
    for name in entries:
        path = PurePosixPath(name)
        require(
            name == path.as_posix()
            and not path.is_absolute()
            and ".." not in path.parts
            and name != "."
            and "\\" not in name,
            "unsafe_archive_path",
        )
    return sha(content), meta, entries


def validate(release: Path, files: dict[str, bytes]) -> None:
    trusted(release, directory=True)
    known = set()
    for path in release.rglob("*"):
        if path.is_dir():
            trusted(path, directory=True)
        else:
            trusted(path)
            name = path.relative_to(release).as_posix()
            require(
                name in files and sha(path.read_bytes()) == sha(files[name]),
                "installed_release_changed",
            )
            known.add(name)
    require(known == set(files), "installed_release_incomplete")


def stage(release: Path, files: dict[str, bytes]) -> None:
    if release.exists():
        validate(release, files)
        return
    with tempfile.TemporaryDirectory(dir=RELEASES) as tmp:
        root = Path(tmp) / "payload"
        root.mkdir(mode=0o755)
        for name, data in files.items():
            dst = root / name
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            dst.write_bytes(data)
            dst.chmod(0o644)
        for directory in (root, *[item for item in root.rglob("*") if item.is_dir()]):
            directory.chmod(0o755)
        os.rename(root, release)


def run(args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        args,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def trusted_parents(path: Path, checked: set[Path]) -> None:
    for parent in reversed(path.parents):
        if parent not in checked:
            trusted(parent, directory=True)
            checked.add(parent)


def runtime_ready(digests: dict[str, str]) -> bool:
    """Verify the vendor interpreter, libraries and standard library against its pinned archive."""
    archive = PREFIX / "python-runtime.tgz"
    if not archive.is_file() or not PYTHON.is_file():
        return False
    try:
        checked: set[Path] = set()
        vendor_entries: set[Path] = set()
        trusted_parents(archive, checked)
        trusted(archive)
        with archive.open("rb") as source:
            checksum = hashlib.sha256()
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                checksum.update(chunk)
            if checksum.hexdigest() != digests.get(platform.machine()):
                return False
            source.seek(0)
            with tarfile.open(fileobj=source, mode="r|gz") as vendor:
                for member in vendor:
                    dst = PREFIX / member.name
                    vendor_entries.add(dst)
                    trusted_parents(dst, checked)
                    if member.isdir():
                        trusted(dst, directory=True)
                    elif member.issym():
                        if not dst.is_symlink() or dst.readlink() != Path(member.linkname):
                            return False
                    elif member.isfile():
                        trusted(dst)
                        expected = vendor.extractfile(member)
                        if expected is None or sha(expected.read()) != sha(dst.read_bytes()):
                            return False
                    else:
                        return False
        # Existing files outside the archive can also reach the service's Python import path.
        # Only the pinned archive may introduce symlinks. Extra data must remain root-owned.
        for dst in (PREFIX / "python").rglob("*"):
            if dst not in vendor_entries:
                trusted(dst, directory=dst.is_dir())
        return True
    except (OSError, Hold, tarfile.TarError):
        return False


def venv_ready(release: Path) -> bool:
    python = VENV / "bin/python"
    if not python.is_file() or not (release / HOST / "controller_check.py").is_file():
        return False
    try:
        checked: set[Path] = set()
        trusted_parents(python, checked)
        for path in VENV.rglob("*"):
            if path.is_symlink():
                target = path.resolve(strict=True)
                require(
                    target.is_relative_to(VENV) or target.is_relative_to(PREFIX / "python"),
                    "foreign_venv_file",
                )
                trusted_parents(target, checked)
                trusted(target, directory=target.is_dir())
            else:
                trusted(path, directory=path.is_dir())
        # The venv may symlink or copy its base executable. Pin either form.
        if sha(python.read_bytes()) != sha(PYTHON.read_bytes()):
            return False
        return controller_probe(release, "--runtime").returncode == 0
    except (Hold, OSError, subprocess.SubprocessError):
        return False


def controller_probe(release: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return run(
        [
            "/usr/sbin/runuser",
            "-u",
            "opentour-worker",
            "--",
            str(VENV / "bin/python"),
            "-I",
            "-B",
            str(release / HOST / "controller_check.py"),
            *args,
        ]
    )


def enrol_customer(
    release: Path, meta: dict[str, Any], digests: dict[str, str], engagement: str, fingerprint: str
) -> dict[str, Any]:
    require(meta.get("platform_root_pin_bundled") is True, "approved_registry_root_required")
    require(DATA.is_mount(), "private_worker_mount_required")
    require(runtime_ready(digests) and venv_ready(release), "verified_worker_runtime_required")
    result = controller_probe(release, "--pin-customer", engagement, fingerprint)
    expected = {"anchor_revision": 1, "public_key_sha256": fingerprint}
    require(
        result.returncode == 0
        and result.stdout.strip() == json.dumps(expected, sort_keys=True).encode(),
        "customer_anchor_unconfirmed",
    )
    return expected


def socket_unit(binding: Path) -> str | None:
    if not os.path.lexists(binding):
        return None
    trusted_parents(binding, set())
    trusted(binding)
    name = binding.read_text().strip()
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9@_.-]{0,126}\.service", name) and name not in SERVICES,
        "invalid_slack_unit_binding",
    )
    return name


def socket_command(args: list[bytes], cwd: Path, exe: Path, release: Path) -> bool:
    if args[-1:] == [b"--auto-flush-zapier"]:
        args = args[:-1]
    if len(args) != 6 or sorted(args[1:3]) != [b"-B", b"-I"] or args[4] != b"slack":
        return False
    interpreter = cwd / os.fsdecode(args[0])
    return (
        interpreter.parent.parent.resolve() == VENV.resolve()
        and interpreter.resolve() == exe.resolve()
        and exe.resolve() in {(VENV / "bin/python").resolve(), PYTHON.resolve()}
        and (cwd / os.fsdecode(args[3])).resolve() == release / "opentour-slack.pyz"
        and (cwd / os.fsdecode(args[5])).resolve() == DATA / "slack.json"
    )


def approved_socket(release: Path) -> bool:
    unit = socket_unit(SOCKET_BINDING)
    if not unit or run([SYSTEMCTL, "is-active", "--quiet", unit]).returncode:
        return False
    pid = run([SYSTEMCTL, "show", unit, "--property=MainPID", "--value"]).stdout.strip()
    if not re.fullmatch(rb"[1-9][0-9]{0,9}", pid):
        return False
    proc = Path("/proc") / pid.decode("ascii")
    if proc.stat().st_uid != pwd.getpwnam("opentour-worker").pw_uid:
        return False
    args = (proc / "cmdline").read_bytes().split(b"\0")
    return bool(
        args and args[-1] == b"" and socket_command(args[:-1], proc / "cwd", proc / "exe", release)
    )


def private_environments() -> bool:
    try:
        for path in (SITE_ENV, SITE_ENV.with_name("cycle.env")):
            if path != SITE_ENV and not os.path.lexists(path):
                continue
            trusted_parents(path, set())
            trusted(path)
            require(
                stat.S_IMODE(path.stat().st_mode) == 0o600, "private_service_environment_required"
            )
        return True
    except (OSError, Hold):
        return False


def doctor(
    release: Path, meta: dict[str, Any], digests: dict[str, str], *, starting: bool = False
) -> list[str]:
    held = []
    slack_hold = (
        "workspace_admin: connect the approved app via Socket Mode and bind its existing unit"
    )
    controller_hold = (
        "engagement_custodians: verify issuer, ledger, source pair, mandate, reviewer "
        "and Slack runtime"
    )
    if platform.system() != "Linux" or not Path("/run/systemd/system").is_dir():
        held.append("host_custodian: Linux with a running systemd manager")
    if meta.get("platform_root_pin_bundled") is not True:
        held.append(
            "platform_custodian: deliver a worker with the approved compiled registry root pin"
        )
    base_ready = runtime_ready(digests)
    if not base_ready:
        held.append(
            "installer: verify the root-owned CPython 3.12.16 tree and pinned offline archive"
        )
    try:
        worker = pwd.getpwnam("opentour-worker")
        health = pwd.getpwnam("opentour-health")
        if (
            0 in (worker.pw_uid, health.pw_uid)
            or worker.pw_uid == health.pw_uid
            or any(
                Path(account.pw_shell).name not in {"false", "nologin"}
                for account in (worker, health)
            )
        ):
            raise KeyError
    except KeyError:
        held.append("host_custodian: provision separate locked worker and health identities")
    if not base_ready or not venv_ready(release):
        held.append(
            "installer: create the pinned pilot-venv and install its hash-locked Slack dependencies"
        )
    if not DATA.is_mount():
        held.append("host_custodian: mount the private persistent worker volume")
    if not (DATA / "slack.json").is_file() or not (
        socket_unit(SOCKET_BINDING) if starting else approved_socket(release)
    ):
        held.append(slack_hold)
    if not private_environments() or not (DATA / "cycle.json").is_file():
        held.append("source_custodian: stage the private site and cycle configuration")
    if not held:
        if not release.is_dir():
            held.append("installer: stage this release with opentour-pilot install")
        elif starting and controller_probe(release, "--prepare-public-eve").returncode:
            held.append(controller_hold)
        elif starting and not approved_socket(release):
            held.append(slack_hold)
        elif controller_probe(release).returncode:
            held.append(controller_hold)
    return held


def systemctl(*args: str) -> None:
    require(run([SYSTEMCTL, *args]).returncode == 0, "systemd_operation_failed")


def linked(path: Path, target: Path) -> bool:
    return path.is_symlink() and path.readlink() == target


def activate(release: Path) -> None:
    links = {CURRENT: release, **{UNITS / name: release / HOST / name for name in SERVICES}}
    for path, target in links.items():
        require(not os.path.lexists(path) or linked(path, target), "existing_installation_conflict")
    for name in SERVICES:
        actual = (
            run([SYSTEMCTL, "show", name, "--property=FragmentPath", "--value"])
            .stdout.decode()
            .strip()
        )
        require(
            not actual or Path(actual).resolve() == release / HOST / name,
            "existing_service_conflict",
        )
    bound = socket_unit(SOCKET_BINDING)
    if bound is None:
        raise Hold("workspace_admin_bind_socket_before_activation")
    receipt = release.with_suffix(".slack-unit")
    if os.path.lexists(receipt):
        require(socket_unit(receipt) == bound, "socket_binding_changed")
    else:
        # A lost activation response must retain the name of the externally managed service.
        with tempfile.TemporaryDirectory(dir=release.parent) as tmp:
            staged = Path(tmp) / "unit"
            with staged.open("x") as output:
                output.write(bound + "\n")
                output.flush()
                os.fsync(output.fileno())
            staged.replace(receipt)
    created = []
    try:
        for path, target in links.items():
            if not path.is_symlink():
                path.symlink_to(target)
                created.append(path)
        systemctl("daemon-reload")
        for name in SERVICES:
            fragment = run([SYSTEMCTL, "show", name, "--property=FragmentPath", "--value"])
            drops = run([SYSTEMCTL, "show", name, "--property=DropInPaths", "--value"])
            require(
                fragment.returncode == 0
                and Path(fragment.stdout.decode().strip()).resolve() == release / HOST / name
                and drops.returncode == 0
                and not drops.stdout.strip(),
                "unexpected_effective_service",
            )
    except (Hold, OSError, subprocess.SubprocessError):
        for path in created:
            if linked(path, links[path]):
                path.unlink()
        systemctl("daemon-reload")
        raise
    prior = {
        name: (unit_flag(name, "is-active"), unit_flag(name, "is-enabled")) for name in SERVICES
    }
    try:
        systemctl("enable", "--now", *SERVICES)
        for name in SERVICES:
            systemctl("is-active", "--quiet", name)
    except (Hold, OSError, subprocess.SubprocessError):
        confirmed = True
        for name, (active, enabled) in prior.items():
            for keep, verb in ((active, "stop"), (enabled, "disable")):
                if not keep:
                    try:
                        systemctl(verb, name)
                    except (Hold, OSError, subprocess.SubprocessError):
                        confirmed = False
            try:
                confirmed &= (active, enabled) == (
                    unit_flag(name, "is-active"),
                    unit_flag(name, "is-enabled"),
                )
            except (Hold, OSError, subprocess.SubprocessError):
                confirmed = False
        require(confirmed, "systemd_state_unconfirmed_check_owned_cycle")
        raise


def unit_flag(name: str, operation: str) -> bool:
    rc = run([SYSTEMCTL, operation, "--quiet", name]).returncode
    require(rc in ({0, 3} if operation == "is-active" else {0, 1}), "systemd_state_unavailable")
    return rc == 0


def uninstall(release: Path, files: dict[str, bytes]) -> None:
    if not release.exists():
        return
    validate(release, files)
    owned = [name for name in SERVICES if linked(UNITS / name, release / HOST / name)]
    receipt = release.with_suffix(".slack-unit")
    previous = socket_unit(receipt)
    require(previous or (not owned and not linked(CURRENT, release)), "socket_binding_unavailable")
    for unit in {previous, socket_unit(SOCKET_BINDING)} - {None}:
        assert unit is not None
        state = run([SYSTEMCTL, "show", unit, "--property=ActiveState", "--value"])
        require(
            state.returncode == 0 and state.stdout.strip() in {b"inactive", b"failed"},
            "workspace_admin_stop_external_socket_before_uninstall",
        )
    if owned:
        systemctl("disable", "--now", *owned)
        for name in owned:
            path = UNITS / name
            if linked(path, release / HOST / name):
                path.unlink()
        systemctl("daemon-reload")
    if linked(CURRENT, release):
        CURRENT.unlink()
    shutil.rmtree(release)
    if previous:
        receipt.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("version", "install", "doctor", "start", "uninstall"))
    parser.add_argument("--engagement", help="engagement whose customer key the owner confirmed")
    parser.add_argument(
        "--confirmed-owner-key-sha256", help="owner-confirmed public-key fingerprint"
    )
    args = parser.parse_args()
    action = args.action
    enrol = args.engagement is not None or args.confirmed_owner_key_sha256 is not None
    if enrol and (
        action != "start"
        or not args.engagement
        or not args.engagement.strip()
        or len(args.engagement) > 256
        or not re.fullmatch(r"[0-9a-f]{64}", args.confirmed_owner_key_sha256 or "")
    ):
        parser.error("first enrolment requires start, an engagement and a SHA-256 fingerprint")
    try:
        rid, meta, files = package(Path(sys.argv[0]))
        release = RELEASES / rid
        report: dict[str, Any] = {
            "release_sha256": rid,
            "source_commit": meta["source_commit"],
            "action": action,
        }
        if action in {"start", "doctor"}:
            report["private_setup_guide"] = str(release / "integrations/slack/README.md")
            report["witness_pending"] = [
                "workspace_admin: first private Slack heartbeat",
                "host_custodian: GPU topology and enforced cutoff",
                "release_reviewer: callback and independent destination readback",
            ]
        if action == "version":
            pass
        elif action == "doctor":
            if release.exists():
                validate(release, files)
            report["holds"] = doctor(
                release, meta, json.loads(files[(HOST / "runtime-sha256.json").as_posix()])
            )
        else:
            require(
                platform.system() == "Linux" and os.geteuid() == 0,
                "host_custodian_linux_root_required",
            )
            trusted(Path("/opt"), directory=True)
            root_directory(PREFIX)
            root_directory(RELEASES)
            with (RELEASES / ".lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if action == "uninstall":
                    uninstall(release, files)
                else:
                    stage(release, files)
                    if action == "start":
                        digests = json.loads(files[(HOST / "runtime-sha256.json").as_posix()])
                        if enrol:
                            report["customer_anchor"] = enrol_customer(
                                release,
                                meta,
                                digests,
                                args.engagement,
                                args.confirmed_owner_key_sha256,
                            )
                        report["holds"] = doctor(release, meta, digests, starting=True)
                        if not report["holds"]:
                            activate(release)
                            report["services"] = "active"
                            report["next"] = (
                                "workspace_admin: open the approved private Slack App Home"
                            )
        print(json.dumps(report, sort_keys=True))
        return 2 if report.get("holds") else 0
    except (OSError, KeyError, ValueError, BadZipFile, subprocess.SubprocessError) as error:
        print(
            json.dumps(
                {
                    "action": action,
                    "held": str(error)
                    if isinstance(error, Hold)
                    else "verify_release_or_host_configuration",
                }
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
