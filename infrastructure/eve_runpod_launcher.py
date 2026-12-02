"""Run the generated isolation and A100 check through the pinned EVE interpreter.

Only the generated entry is exposed to startup. The protected trainer executable
is fixed by the reviewed image. This module cannot admit an optimizer or a fit.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass

# Read exactly the reviewed sibling rather than granting the trainer access
# to the network supervisor's package directory after Landlock installs.
helper = Path(__file__).resolve().with_name("eve_cpu_launcher.py")
helper_spec = spec_from_file_location("eve_cpu_launcher", helper)
if helper_spec is None or helper_spec.loader is None:
    raise ImportError("reviewed launcher helper unavailable")
cpu = module_from_spec(helper_spec)
helper_spec.loader.exec_module(cpu)

EXPECTED_GPU = "NVIDIA A100-SXM4-80GB"
CUDA_DRIVER_VERSION = 13020
IMAGE_CONFIG = "sha256:2220f5c0546729cf303b0393a2f1bea3be43620d7c8bb208aee97b28f4db94b5"
TRAINER_EXECUTABLE = (cpu.PYTHON, "-I", "-B", "-m", cpu.TRAINER)
RUN_ROOT = Path("/run/opentour-eve-isolation")
GPU_UUID = re.compile(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
GPU_NODE = re.compile(r"nvidia[0-9]+")
DRIVER_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
ENVIRONMENT = {
    "PATH": "/opt/venv/bin:/usr/local/nvidia/bin:/usr/local/bin:/usr/bin:/bin",
    "LD_LIBRARY_PATH": "/usr/local/nvidia/lib:/usr/local/nvidia/lib64",
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "HF_DATASETS_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "LC_ALL": "C.UTF-8",
    "PIP_NO_INDEX": "1",
    "UV_OFFLINE": "1",
}
METADATA_SYSCALLS = (
    90, 91, 92, 93, 94, 132, 188, 189, 190, 197, 198, 199,
    235, 260, 261, 268, 280, 452, 463, 466,
)
# Linux Landlock ABI >= 5 treats device ioctls as a separate filesystem right.
GPU_ACCESS = cpu.READ_FILE | (1 << 1) | (1 << 15)
STATE = "generated_isolation_checks_passed"
MAX_STARTUP_SECONDS = 330
ENVIRONMENT_TEST = "OPENTOUR_GENERATED_CREDENTIAL"
SENTINEL = b"opentour-generated-startup-check\n"
BOOTSTRAP_CAPS = sum(1 << bit for bit in (6, 7, 8))  # SETGID, SETUID, SETPCAP
IDENTITY = ctypes.CDLL(None, use_errno=True)


@dataclass(frozen=True)
class GPU:
    uuid: str
    minor: int
    driver: str

    @property
    def nodes(self) -> tuple[Path, ...]:
        return (Path(f"/dev/nvidia{self.minor}"), Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm"))


def canonical_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value and uuid.UUID(value).version == 4
    except (AttributeError, TypeError, ValueError):
        return False


def identify_gpu(output: str) -> GPU:
    rows = output.strip().splitlines()
    cpu.require(len(rows) == 1, "exactly one NVML GPU is required")
    fields = [item.strip() for item in rows[0].split(",")]
    cpu.require(len(fields) == 4, "invalid NVML GPU fields")
    gpu_id, minor, name, driver = fields
    cpu.require(GPU_UUID.fullmatch(gpu_id) is not None, "invalid NVML GPU UUID")
    cpu.require(minor.isascii() and minor.isdecimal() and 0 <= int(minor) <= 255, "invalid NVIDIA minor")
    cpu.require(name == EXPECTED_GPU and DRIVER_VERSION.fullmatch(driver), "unexpected NVIDIA GPU or driver")
    parsed = tuple(map(int, driver.split(".")))
    cpu.require(parsed >= (580, 65, 6), "NVIDIA driver below trainer minimum")
    return GPU(gpu_id.lower(), int(minor), driver)


def checked_nodes(gpu: GPU) -> tuple[Path, ...]:
    visible = {path.name for path in Path("/dev").iterdir() if GPU_NODE.fullmatch(path.name)}
    cpu.require(visible == {f"nvidia{gpu.minor}"}, "exactly one provider GPU device must be exposed")
    assigned, control, uvm = gpu.nodes
    devices = [path.lstat() for path in gpu.nodes]
    cpu.require(all(stat.S_ISCHR(info.st_mode) for info in devices), "NVIDIA device is not a character node")
    cpu.require(all(info.st_uid == 0 for info in devices), "NVIDIA device owner is not root")
    cpu.require(
        (os.major(devices[0].st_rdev), os.minor(devices[0].st_rdev)) == (195, gpu.minor)
        and (os.major(devices[1].st_rdev), os.minor(devices[1].st_rdev)) == (195, 255)
        and os.minor(devices[2].st_rdev) == 0,
        "unexpected NVIDIA character device numbers",
    )
    character, _, _ = Path("/proc/devices").read_text().partition("Block devices:")
    majors = {line.split()[1]: int(line.split()[0]) for line in character.splitlines()
              if len(line.split()) == 2 and line.split()[0].isdigit()}
    cpu.require(majors.get("nvidia-uvm") == os.major(devices[2].st_rdev), "unexpected NVIDIA UVM major")
    return (assigned, control, uvm)


def trusted_file(path: Path) -> Path:
    real = path.resolve(strict=True)
    metadata = real.stat()
    cpu.require(metadata.st_uid == 0 and stat.S_ISREG(metadata.st_mode), "file is not a root-owned regular file")
    cpu.require(metadata.st_mode & 0o022 == 0, "trusted file is group/other writable")
    return real


def inspect_gpu(deadline: int) -> GPU:
    program = next((path for path in (
        Path("/usr/bin/nvidia-smi"), Path("/usr/local/nvidia/bin/nvidia-smi"),
    ) if path.is_file()), None)
    cpu.require(program is not None, "provider NVML executable unavailable")
    result = subprocess.run(
        [
            str(trusted_file(program)), "--query-gpu=uuid,minor_number,name,driver_version",
            "--format=csv,noheader,nounits",
        ],
        check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=ENVIRONMENT, timeout=min(8, remaining(deadline)), text=True,
    )
    cpu.require(len(result.stdout) <= 512, "oversized NVML observation")
    gpu = identify_gpu(result.stdout)
    checked_nodes(gpu)
    return gpu


def remaining(deadline: int) -> float:
    seconds = deadline - time.time()
    cpu.require(seconds > 0, "startup deadline elapsed")
    return seconds


def prepare_paths(directory: Path) -> None:
    directory.chmod(0o711)
    for name in ("model", "inputs", "work", "exchange"):
        path = directory / name
        path.mkdir(mode=0o700 if name in ("work", "exchange") else 0o755)
        if name in ("work", "exchange"):
            os.chown(path, cpu.UID, cpu.UID)
        else:
            sentinel = path / "generated-sentinel"
            sentinel.write_bytes(SENTINEL)
            os.chown(sentinel, cpu.UID, cpu.UID)
            sentinel.chmod(0o600)
    credential = directory / "outer-generated-credential"
    credential.write_bytes(SENTINEL)
    credential.chmod(0o644)
    (directory / "exchange" / "generated-escape").symlink_to(credential)


def require_root_process() -> int:
    cpu.require(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux amd64 required")
    cpu.require(os.getresuid() == os.getresgid() == (0, 0, 0), "root setup identity unavailable")
    cpu.require(len(os.listdir("/proc/self/task")) == 1, "root setup must be single threaded")
    status = cpu.process_status()
    cpu.require(status["Seccomp"] == "2" and int(status["Seccomp_filters"]) > 0, "outer seccomp unavailable")
    cpu.require(int(status["CapEff"], 16) & BOOTSTRAP_CAPS == BOOTSTRAP_CAPS, "capability-drop authority absent")
    cpu.require(int(status["CapEff"], 16) & (1 << 21) == 0, "unexpected CAP_SYS_ADMIN")
    return int(status["Seccomp_filters"])


def drop_identity() -> None:
    last_cap = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
    cpu.require(8 <= last_cap <= 63, "invalid Linux capability range")
    for capability in range(last_cap + 1):
        cpu.checked(IDENTITY.prctl(24, capability, 0, 0, 0), "drop bounding capability")
    os.setgroups([])
    os.setresgid(cpu.UID, cpu.UID, cpu.UID)
    os.setresuid(cpu.UID, cpu.UID, cpu.UID)
    cpu.require(os.getresuid() == os.getresgid() == (cpu.UID,) * 3 and not os.getgroups(), "identity transition failed")
    caps = cpu.process_status()
    cpu.require(all(int(caps[name], 16) == 0 for name in cpu.PROCESS_CAPABILITIES), "capability drop incomplete")


def allowed_paths(directory: Path, nodes: tuple[Path, ...]):
    for path in (Path("/opt/python"), Path("/opt/venv"), Path("/usr")):
        cpu.require(path.resolve(strict=True) == path and path.stat().st_uid == 0, "invalid executable root")
        yield path, cpu.READ_EXEC
    for path in (Path("/lib"), Path("/lib64"), Path("/bin")):
        if path.is_dir() and not path.resolve().is_relative_to("/usr"):
            yield path.resolve(), cpu.READ_EXEC
    yield trusted_file(Path(__file__)), cpu.READ_FILE
    yield trusted_file(Path(cpu.__file__)), cpu.READ_FILE
    for name in ("model", "inputs"):
        yield directory / name, cpu.READ_ONLY
    for name in ("work", "exchange"):
        yield directory / name, cpu.WRITABLE
    for node in nodes:
        yield node, GPU_ACCESS
    for name in ("/proc/self/status", "/proc/cpuinfo", "/proc/meminfo", "/etc/ld.so.cache",
                 "/dev/null", "/dev/urandom"):
        path = Path(name)
        if path.exists():
            yield path, cpu.READ_FILE


def install_filesystem(directory: Path, nodes: tuple[Path, ...]) -> int:
    IDENTITY.syscall.restype = ctypes.c_long
    abi = cpu.checked(IDENTITY.syscall(cpu.LANDLOCK_CREATE_RULESET, None, 0, 1), "Landlock ABI")
    cpu.require(abi >= 5, "Landlock device access controls unavailable")
    mask = ctypes.c_uint64(cpu.HANDLED_ABI_5)
    rules = cpu.checked(
        IDENTITY.syscall(cpu.LANDLOCK_CREATE_RULESET, ctypes.byref(mask), ctypes.sizeof(mask), 0),
        "Landlock create rules",
    )
    try:
        for path, rights in allowed_paths(directory, nodes):
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                rule = cpu.PathRule(rights, fd)
                cpu.checked(IDENTITY.syscall(cpu.LANDLOCK_ADD_RULE, rules, 1, ctypes.byref(rule), 0),
                            "Landlock add rule")
            finally:
                os.close(fd)
        cpu.checked(IDENTITY.syscall(cpu.LANDLOCK_RESTRICT_SELF, rules, 0), "Landlock restrict")
    finally:
        os.close(rules)
    return abi


def metadata_and_namespace_filter():
    load, equal, bit_set, result = 0x20, 0x15, 0x45, 0x06
    allow, deny = 0x7FFF0000, 0x00050000 | errno.EACCES
    yield cpu.SockFilter(load, 0, 0, 0)
    # A normal pthread clone is supported. Block namespace flags in the
    # low word of args[0]. clone3 carries a pointer and cannot be inspected
    # by classic seccomp BPF; ENOSYS keeps the libc fallback to clone usable.
    yield cpu.SockFilter(equal, 0, 4, 56)
    yield cpu.SockFilter(load, 0, 0, 16)
    yield cpu.SockFilter(bit_set, 0, 1, 0x7E020080)
    yield cpu.SockFilter(result, 0, 0, deny)
    yield cpu.SockFilter(load, 0, 0, 0)
    yield cpu.SockFilter(equal, 0, 1, 435)
    yield cpu.SockFilter(result, 0, 0, 0x00050000 | errno.ENOSYS)
    for syscall in METADATA_SYSCALLS:
        yield cpu.SockFilter(equal, 0, 1, syscall)
        yield cpu.SockFilter(result, 0, 0, deny)
    yield cpu.SockFilter(result, 0, 0, allow)


def install_syscalls() -> None:
    cpu.install_network(IDENTITY)
    filters = list(metadata_and_namespace_filter())
    wire = (cpu.SockFilter * len(filters))(*filters)
    program = cpu.SockFprog(len(wire), wire)
    cpu.checked(IDENTITY.prctl(22, 2, ctypes.byref(program), 0, 0), "set metadata and namespace filter")


def child_setup(directory: Path, gpu: GPU, deadline: int) -> None:
    initial_filters = require_root_process()
    nodes = checked_nodes(gpu)
    remaining(deadline)
    for fd in (1, 2):
        mode = os.fstat(fd).st_mode
        cpu.require(stat.S_ISFIFO(mode) or stat.S_ISREG(mode), "unsafe inherited output")
    with open("/dev/null", "rb") as empty:
        os.dup2(empty.fileno(), 0)
    with (directory / "outer-generated-credential").open("rb") as credential:
        inherited = fcntl.fcntl(credential.fileno(), fcntl.F_DUPFD, 90)
        cpu.require(os.get_inheritable(inherited), "generated inherited descriptor absent")
    IDENTITY.syscall.restype = ctypes.c_long
    cpu.checked(IDENTITY.syscall(cpu.CLOSE_RANGE, 3, ctypes.c_uint(-1), 2), "close inherited descriptors")
    drop_identity()
    # Prove a same-UID process could write content and metadata before policy.
    # The probe then checks those same generated paths after both filters.
    for name in ("model", "inputs"):
        sentinel = directory / name / "generated-sentinel"
        sentinel.write_bytes(SENTINEL)
        sentinel.chmod(0o600)
    cpu.checked(IDENTITY.prctl(38, 1, 0, 0, 0), "set no-new-privileges")
    abi = install_filesystem(directory, nodes)
    install_syscalls()
    env = {
        **ENVIRONMENT, "CUDA_VISIBLE_DEVICES": "GPU-" + gpu.uuid[4:],
        "HOME": str(directory / "work"), "TMPDIR": str(directory / "work"),
        "XDG_CACHE_HOME": str(directory / "work/.cache"), "HF_HOME": str(directory / "work/.cache/huggingface"),
    }
    os.chdir(directory / "work")
    argv = [
        cpu.PYTHON, "-I", "-B", str(Path(__file__).resolve()), "_probe", str(directory),
        json.dumps(asdict(gpu), separators=(",", ":")), str(initial_filters), str(abi), str(deadline), str(inherited),
    ]
    os.execve(cpu.PYTHON, argv, env)


def verify_cuda(gpu: GPU) -> None:
    import torch

    cuda = ctypes.CDLL("libcuda.so.1")
    version = ctypes.c_int()
    count = ctypes.c_int()
    cpu.require(cuda.cuInit(0) == 0 and cuda.cuDriverGetVersion(ctypes.byref(version)) == 0,
                "CUDA driver initialization failed")
    cpu.require(version.value == CUDA_DRIVER_VERSION, "CUDA host driver API is not 13.2")
    cpu.require(cuda.cuDeviceGetCount(ctypes.byref(count)) == 0 and count.value == 1,
                "CUDA device count is not one")
    device = ctypes.c_int()
    raw = (ctypes.c_ubyte * 16)()
    cpu.require(cuda.cuDeviceGet(ctypes.byref(device), 0) == 0
                and cuda.cuDeviceGetUuid_v2(ctypes.byref(raw), device) == 0,
                "CUDA GPU identity unavailable")
    cpu.require("gpu-" + str(uuid.UUID(bytes=bytes(raw))) == gpu.uuid, "CUDA GPU differs from NVML")
    cpu.require(torch.cuda.device_count() == 1, "unexpected PyTorch CUDA device count")
    properties = torch.cuda.get_device_properties(0)
    cpu.require(properties.name == EXPECTED_GPU and properties.total_memory >= 80_000 * 1024 * 1024,
                "CUDA GPU does not meet the pinned profile")
    cpu.require(torch.zeros(1, device="cuda").item() == 0, "generated CUDA operation failed")


def proof(gpu: GPU, abi: int, filter_count: int) -> dict[str, object]:
    return {
        "state": STATE, "uid": cpu.UID, "gid": cpu.UID, "gpu_model": EXPECTED_GPU,
        "cuda_driver_version": CUDA_DRIVER_VERSION, "nvidia_driver_version": gpu.driver,
        "gpu_uuid_sha256": hashlib.sha256(gpu.uuid.encode()).hexdigest(),
        "gpu_nodes": [path.name for path in gpu.nodes],
        "landlock_abi": abi, "seccomp_filters": filter_count,
        "trainer_image_config": IMAGE_CONFIG,
        "launcher_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "trainer_executable": list(TRAINER_EXECUTABLE),
        "all_capabilities_dropped": True, "no_new_privileges": True,
        "descriptors_closed": True, "environment_scrubbed": True,
        "network_syscalls_denied": True, "protected_files_immutable": True,
        "writable_exchange_verified": True,
    }


def probe(
    directory: Path, gpu: GPU, initial_filters: int, abi: int, deadline: int, inherited: int,
) -> dict[str, object]:
    import socket

    from opentour_training.training import eve_sft

    def denied(action, codes=(errno.EACCES, errno.EPERM)):
        try:
            action()
        except OSError as error:
            cpu.require(error.errno in codes, "unexpected protection result")
        else:
            raise RuntimeError("protected operation was admitted")

    remaining(deadline)
    status = cpu.process_status()
    cpu.require(
        os.getresuid() == os.getresgid() == (cpu.UID,) * 3 and not os.getgroups()
        and status["NoNewPrivs"] == "1" and status["Seccomp"] == "2"
        and int(status["Seccomp_filters"]) == initial_filters + 2
        and all(int(status[name], 16) == 0 for name in cpu.PROCESS_CAPABILITIES)
        and callable(eve_sft.main),
        "isolated EVE child identity or controls did not persist",
    )
    cpu.require(
        ENVIRONMENT_TEST not in os.environ
        and set(os.environ) <= set(ENVIRONMENT) | {
            "CUDA_VISIBLE_DEVICES", "HOME", "TMPDIR", "XDG_CACHE_HOME", "HF_HOME",
        },
        "unexpected inherited environment",
    )
    denied(lambda: os.fstat(inherited), (errno.EBADF,))
    for family, kind in (
        (socket.AF_INET, socket.SOCK_STREAM), (socket.AF_INET6, socket.SOCK_STREAM),
        (socket.AF_INET, socket.SOCK_DGRAM), (socket.AF_INET6, socket.SOCK_DGRAM),
        (socket.AF_UNIX, socket.SOCK_STREAM),
    ):
        denied(lambda: socket.socket(family, kind))
    denied(socket.socketpair)
    for path in (directory / "model/generated-sentinel", directory / "inputs/generated-sentinel"):
        cpu.require(path.read_bytes() == SENTINEL, "generated input unavailable")
        denied(lambda: path.write_bytes(b"x"))
        denied(lambda: path.chmod(0o666))
        denied(lambda: os.utime(path, (1, 1)))
    denied(lambda: (directory / "outer-generated-credential").read_bytes())
    denied(lambda: (directory / "exchange/generated-escape").read_bytes())
    denied(lambda: os.listdir("/"))
    denied(lambda: Path("/").chmod(0o777))
    for name in ("work", "exchange"):
        result = directory / name / "generated-result"
        pending = result.with_suffix(".pending")
        with pending.open("xb") as output:
            output.write(SENTINEL)
            output.flush()
            os.fsync(output.fileno())
        pending.replace(result)
        cpu.require(result.read_bytes() == SENTINEL, "generated checkpoint I/O failed")
    verify_cuda(gpu)
    remaining(deadline)
    return proof(gpu, abi, int(status["Seccomp_filters"]))


def launch_generated(attempt_id: str, execution_id: str, deadline: int) -> dict[str, object] | None:
    """Run one bounded generated probe, without exposing any trainer control action."""
    try:
        if not canonical_uuid(attempt_id) or not canonical_uuid(execution_id) or type(deadline) is not int:
            return None
        if remaining(deadline) > MAX_STARTUP_SECONDS:
            return None
        RUN_ROOT.mkdir(mode=0o711, exist_ok=True)
        metadata = RUN_ROOT.lstat()
        cpu.require(stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == 0
                    and stat.S_IMODE(metadata.st_mode) == 0o711, "invalid private run parent")
        gpu = inspect_gpu(deadline)
        with tempfile.TemporaryDirectory(prefix=execution_id + "-", dir=RUN_ROOT) as work:
            directory = Path(work)
            prepare_paths(directory)
            outcome = subprocess.run(
                [
                    cpu.PYTHON, "-I", "-B", str(Path(__file__).resolve()), "_setup", str(directory),
                    json.dumps(asdict(gpu), separators=(",", ":")), str(deadline),
                ],
                check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={**ENVIRONMENT, ENVIRONMENT_TEST: "generated-only"}, timeout=remaining(deadline),
            )
            remaining(deadline)
            cpu.require(len(outcome.stdout) <= 2048, "oversized generated response")
            result = json.loads(outcome.stdout)
            cpu.require(isinstance(result, dict), "generated proof missing")
            abi, filters = result.get("landlock_abi"), result.get("seccomp_filters")
            cpu.require(type(abi) is int and abi >= 5 and type(filters) is int and filters >= 3
                        and result == proof(gpu, abi, filters), "generated proof mismatch")
            return result | {"attempt_id": attempt_id, "execution_id": execution_id}
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        return None


if __name__ == "__main__":
    try:
        mode, location, gpu_wire, *options = sys.argv[1:]
        gpu = GPU(**json.loads(gpu_wire))
        root = Path(location)
        cpu.require(root.parent == RUN_ROOT and root.resolve() == root, "invalid generated execution root")
        if mode == "_setup" and len(options) == 1:
            child_setup(root, gpu, int(options[0]))
        elif mode == "_probe" and len(options) == 4:
            print(json.dumps(probe(root, gpu, *map(int, options)), separators=(",", ":")))
        else:
            raise ValueError("invalid internal launcher mode")
    except (OSError, RuntimeError, TypeError, ValueError, ImportError, KeyError) as error:
        print(f"EVE generated launcher held: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
