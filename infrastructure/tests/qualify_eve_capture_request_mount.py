"""Exercise the exact OCI capture entrypoint on a generated, CPU-only request."""
import hashlib
import json
import os
from pathlib import Path
import platform
import runpy
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

MANIFEST = "sha256:1f53731318218cc6055e7c7351d9958437189e8332cb3465ac849d79bd7cce22"
IMAGE = "sha256:e351545bd9f1a547dd0edd2b1317430f307e9b6be05c4401393e0397749cddd3"
REGISTRY_REF = f"ghcr.io/kevon-dot/opentour-eve-trainer@{MANIFEST}"
ENTRY = "opentour_training.training.eve_dev_capture"
PYTHON_IN_IMAGE = "/opt/venv/bin/python"
MODULE_PINS = {
    "eve_dev_capture.py": "b71379ae381a83f7d53c79d5ed938ee611ee630af79589e0740b1d2a3b518772",
    "eve_sft.py": "05d0b5544f4c7ad82a0041d952f3e8731c2e9d2369945ad8cda9ff39243aa87c",
}
UID = 10001
REQUEST = Path("/prefit/request.json")
OUTPUT = Path("/prefit/output")
WEIGHTS = Path("/weights")
FIXTURE = "/capture-request-probe.py"


def need(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def require_container():
    ids = (os.getuid(), os.geteuid(), os.getgid(), os.getegid())
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    need(platform.system() == "Linux" and platform.machine() == "x86_64"
         and sys.version_info[:3] == (3, 12, 16) and ids == (UID, UID, UID, UID)
         and set(os.getgroups()) <= {UID} and status["NoNewPrivs"].strip() == "1"
         and all(int(status[key], 16) == 0 for key in ("CapEff", "CapAmb", "CapBnd"))
         and {name for _, name in socket.if_nameindex()} == {"lo"}
         and not Path("/dev/nvidiactl").exists(), "expected isolated Linux/amd64 CPU process")
    directory = Path("/opt/venv/lib/python3.12/site-packages/opentour_training/training")
    need(all(sha((directory / name).read_bytes()) == pin for name, pin in MODULE_PINS.items()),
         "capture application bytes differ from the pinned image")
    return directory / "eve_dev_capture.py"


def request_fixture():
    from opentour_training.evaluation import eve_capture_contract as contract
    from opentour_training.training import eve_model_pin as pin

    source = sha(b"generated capture request mount input")
    settings = "generated-request-mount"
    maximum = 128
    request = {
        "version": contract.VERSION,
        "scan": {"source_revision": source, "intake_revision": sha(b"generated intake"),
                 "authority_revision": sha(b"generated fixture"), "generation": 1},
        "base_revision": pin.BASE_REVISION,
        "manifest_digest": "sha256:" + sha(b"generated four cases"),
        "rubric_digest": "sha256:" + sha(b"generated unused rubric"),
        "retrieval_settings_id": settings,
        "max_new_tokens": maximum,
        "arm_config_digests": {
            arm: "sha256:" + pin.digest({
                "change": contract.arm_change(arm, maximum, version=contract.VERSION),
                "served_revision": pin.BASE_REVISION, "source_snapshot_id": source,
                "retrieval_settings_id": settings,
            })
            for arm in (contract.BASELINE, contract.REPAIR)
        },
        "cases": [
            {"case_id": f"generated-case-{item}", "question": "Which sample identifier appears?",
             "passages": [{"id": f"generated-passage-{item}", "text": f"Generated sample {item}."}]}
            for item in range(1, 5)
        ],
    }
    contract.check_request(request)
    return request


def run_entry(case, expected, device, inode, group, mode, weights_read_only):
    entry = require_container()
    st = REQUEST.stat()
    need((st.st_dev, st.st_ino, st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), st.st_nlink)
         == (device, inode, 0, group, mode, 1) and stat.S_ISREG(st.st_mode)
         and os.statvfs(REQUEST).f_flag & os.ST_RDONLY
         and bool(os.statvfs(WEIGHTS).f_flag & os.ST_RDONLY) == weights_read_only,
         "fixture mount identity, ownership or access differs")
    try:
        Path("/custody/request.json").read_bytes()
    except PermissionError:
        pass
    else:
        raise RuntimeError("direct protected path was accessible")

    cli = ["--request", str(REQUEST), "--request-sha256", expected,
           "--model-dir", str(WEIGHTS), "--output", str(OUTPUT / "capture.json")]
    native = subprocess.run([PYTHON_IN_IMAGE, "-I", "-B", "-m", ENTRY, *cli],
                            capture_output=True, text=True, timeout=12)
    expected_hold = {"state": "held", "reason": "development_capture_unavailable"}
    need(native.returncode == 2 and json.loads(native.stdout) == expected_hold and not native.stderr,
         "actual native CLI did not return its expected hold")

    observed = []
    errors = []
    markers = {"capture", "read_file", "check_request", "_model_files", "runtime", "load_model", "_publish"}

    def trace(frame, event, arg):
        name = frame.f_code.co_name
        filename = frame.f_code.co_filename
        if "/opentour_training/" not in filename:
            return None
        if event == "call" and name in markers:
            observed.append(name)
        if event == "exception" and name == "capture":
            errors.append((arg[0].__name__, str(arg[1])))
        return trace

    sys.argv = [str(entry), *cli]
    sys.settrace(trace)
    try:
        runpy.run_module(ENTRY, run_name="__main__", alter_sys=True)
    except SystemExit as exc:
        code = exc.code
    finally:
        sys.settrace(None)

    mount_error = "capture_read_only_model_required"
    asset_error = "capture_model_inventory"
    expected_order, error_type, reason = {
        "original_root_mode": (["capture", "read_file"], "PermissionError", None),
        "wrong_request_group": (["capture", "read_file"], "PermissionError", None),
        "wrong_request_digest": (["capture", "read_file"], "ValueError", "eve_input_digest_mismatch"),
        "writable_asset_mount": (["capture", "read_file", "check_request", "_model_files"], "ValueError", mount_error),
        "corrected_read_only": (["capture", "read_file", "check_request", "_model_files"], "ValueError", asset_error),
    }[case]
    need(code == 2 and observed == expected_order and len(errors) == 1 and errors[0][0] == error_type
         and (reason is None or errors[0][1] == reason) and not any(OUTPUT.iterdir())
         and "torch" not in sys.modules, "unexpected native request stage or model/output side effect")
    print(json.dumps({"case": case, "native_exit": native.returncode, "stage_calls": observed,
                      "expected_boundary": reason or error_type, "same_read_only_inode": True,
                      "direct_protected_path_denied": True, "uid_gid": [UID, UID],
                      "model_loaded": False, "output_created": False}, sort_keys=True))


def host():
    need(platform.system() == "Linux" and platform.machine() == "x86_64", "Linux/amd64 runner required")
    with TemporaryDirectory(prefix="eve-capture-oci-fixture-") as directory:
        root = Path(directory).resolve()
        config = root / "docker-empty-config"
        config.mkdir(mode=0o700)
        env = {"PATH": os.environ["PATH"], "DOCKER_CONFIG": str(config)}

        def docker(*args, timeout=30, capture=True):
            return subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", *args],
                                  env=env, capture_output=capture, text=True, timeout=timeout, check=True).stdout

        script = Path(__file__).resolve()
        docker("pull", "--platform", "linux/amd64", REGISTRY_REF, timeout=600, capture=False)
        identity = json.loads(docker("image", "inspect", REGISTRY_REF))
        need(len(identity) == 1 and identity[0]["Id"] == IMAGE and identity[0]["Os"] == "linux"
             and identity[0]["Architecture"] == "amd64" and identity[0]["Config"]["User"] == "10001:10001"
             and REGISTRY_REF in identity[0]["RepoDigests"], "unexpected pulled OCI image identity")
        common = ["run", "--rm", "--pull", "never", "--platform", "linux/amd64",
                  "--network", "none", "--read-only", "--user", "10001:10001",
                  "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                  "--pids-limit", "32", "--memory", "768m", "--cpus", "1",
                  "--mount", f"type=bind,source={script},target={FIXTURE},readonly",
                  "--entrypoint", PYTHON_IN_IMAGE]

        data = docker(*common, IMAGE, "-I", "-B", FIXTURE, "fixture", timeout=15).encode()
        need(len(json.loads(data)["cases"]) == 4, "unexpected generated fixture")
        custody = root / "custody"
        output = root / "output"
        weights = root / "weights"
        weights.mkdir(mode=0o755)
        request = custody / "request.json"
        source = root / "generated.json"
        source.write_bytes(data)
        def sudo(*args):
            return subprocess.run(["sudo", "-n", *args], capture_output=True,
                                  text=True, timeout=8, check=True).stdout
        owner = f"{os.getuid()}:{os.getgid()}"
        try:
            sudo("install", "-d", "-o", "0", "-g", "0", "-m", "0700", str(custody))
            sudo("install", "-d", "-o", str(UID), "-g", str(UID), "-m", "0700", str(output))
            sudo("install", "-o", "0", "-g", "0", "-m", "0600", str(source), str(request))
            physical = sudo("stat", "-c", "%d %i", str(request)).split()
            cases = (
                ("original_root_mode", 0, 0o600, sha(data), True),
                ("wrong_request_group", UID + 1, 0o440, sha(data), True),
                ("wrong_request_digest", UID, 0o440, "0" * 64, True),
                ("writable_asset_mount", UID, 0o440, sha(data), False),
                ("corrected_read_only", UID, 0o440, sha(data), True),
            )
            for case, group, mode, expected, readonly in cases:
                sudo("chown", f"0:{group}", str(request))
                sudo("chmod", format(mode, "o"), str(request))
                need(sudo("stat", "-c", "%d %i", str(request)).split() == physical,
                     "source inode changed during fixture")
                result = docker(
                    *common,
                    "--mount", f"type=bind,source={custody},target=/custody,readonly",
                    "--mount", f"type=bind,source={request},target={REQUEST},readonly",
                    "--mount", f"type=bind,source={output},target={OUTPUT}",
                    "--mount", f"type=bind,source={weights},target={WEIGHTS}" + (",readonly" if readonly else ""),
                    IMAGE, "-I", "-B", FIXTURE, "run", case, expected, *physical,
                    str(group), str(mode), str(int(readonly)), timeout=30,
                )
                print(result.strip(), flush=True)
            print(json.dumps({"result": "exact OCI capture request mount passed", "checks": len(cases),
                              "image_platform": "linux/amd64", "manifest": MANIFEST, "config": IMAGE,
                              "fixture_sha256": sha(data), "weights_loaded": False}, sort_keys=True))
        finally:
            for path in (custody, output):
                if path.exists():
                    sudo("chown", "-R", owner, str(path))


if __name__ == "__main__":
    if sys.argv[1:] == ["fixture"]:
        require_container()
        print(json.dumps(request_fixture(), sort_keys=True, separators=(",", ":")))
    elif len(sys.argv) == 9 and sys.argv[1] == "run":
        run_entry(sys.argv[2], sys.argv[3], *(int(n) for n in sys.argv[4:8]), bool(int(sys.argv[8])))
    elif len(sys.argv) == 1:
        host()
    else:
        raise RuntimeError("unexpected fixture invocation")
