"""Launch the generated EVE CPU qualification under an inherited Linux policy.

The policy is a candidate for egress and file controls. It does not create an
isolated network namespace or delegate an NVIDIA device.
"""

import ctypes
import errno
import os
import platform
import stat
import sys
from pathlib import Path

PYTHON = "/opt/venv/bin/python"
TRAINER = "opentour_training.training.eve_sft"
FIXTURE = "/qualification/eve_trainer_amd64_fixture.py"
CLI_OPERATIONS = {"serve", "fit", "status", "pause", "resume", "stop", "replay"}
UID = 10001

# Linux amd64 UAPI syscalls. The BPF filter rejects compat and x32 syscall ABIs.
CLOSE_RANGE = 436
LANDLOCK_CREATE_RULESET = 444
LANDLOCK_ADD_RULE = 445
LANDLOCK_RESTRICT_SELF = 446
AUDIT_ARCH_X86_64 = 0xC000003E
NETWORK_SYSCALLS = (
    *range(41, 56), 288, 299, 307,  # socket through getsockopt, accept4, mmsg
    101, 272, 308, 310, 311, 321,  # ptrace, unshare, setns, process_vm, bpf
    425, 426, 427, 438,  # io_uring and pidfd_getfd
)

EXECUTE = 1 << 0
READ_FILE = 1 << 2
READ_DIR = 1 << 3
READ_ONLY = READ_FILE | READ_DIR
READ_EXEC = READ_ONLY | EXECUTE
WRITABLE = READ_ONLY | sum(1 << bit for bit in (1, 4, 5, 7, 8, 13, 14))
HANDLED_ABI_5 = (1 << 16) - 1
PROCESS_CAPABILITIES = ("CapEff", "CapPrm", "CapInh", "CapBnd", "CapAmb")
REQUIRED_ROOTS = {
    "/usr": READ_EXEC,
    "/opt/venv": READ_EXEC,
    "/opt/python": READ_EXEC,
    "/model": READ_ONLY,
    "/inputs": READ_ONLY,
    "/qualification": READ_ONLY,
    "/exchange": WRITABLE,
    "/work": WRITABLE,
}
OPTIONAL_SYSTEM_DIRECTORIES = ("/bin", "/lib", "/lib64", "/sys/devices/system/cpu")
OPTIONAL_SYSTEM_FILES = (
    "/etc/ld.so.cache", "/etc/localtime", "/proc/cpuinfo", "/proc/meminfo",
    "/proc/self/status", "/proc/self/ns/net", "/dev/null", "/dev/urandom",
)


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class SockFilter(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
        ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint),
    ]


class SockFprog(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]


def checked(result, operation):
    if result == -1:
        raise OSError(ctypes.get_errno(), operation)
    return result


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def process_status():
    return dict(
        (key, value.strip())
        for key, value in (
            line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines()
        )
    )


def require_mount_modes():
    required = {
        "/": "ro", "/model": "ro", "/inputs": "ro", "/qualification": "ro",
        "/exchange": "rw", "/work": "rw",
    }
    modes: dict[str, list[list[str]]] = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        modes.setdefault(fields[4], []).append(fields[5].split(","))
    for mount, expected in required.items():
        actual = modes.get(mount, [])
        require(len(actual) == 1 and expected in actual[0], "required sandbox mount mode missing")


def require_base_process():
    require(sys.platform == "linux" and platform.machine() == "x86_64", "Linux amd64 required")
    require(os.getresuid() == os.getresgid() == (UID, UID, UID), "trainer UID/GID mismatch")
    require(set(os.getgroups()) <= {UID}, "unexpected supplemental group")
    require(len(os.listdir("/proc/self/task")) == 1, "launcher is not single-threaded")
    status = process_status()
    require(all(int(status[key], 16) == 0 for key in PROCESS_CAPABILITIES), "capabilities are not empty")
    require(int(status["Seccomp_filters"]) >= 1, "missing outer seccomp profile")
    for fd in (1, 2):
        mode = os.fstat(fd).st_mode
        require(stat.S_ISFIFO(mode) or stat.S_ISREG(mode), "unsafe output descriptor")
    return int(status["Seccomp_filters"])


def rules():
    for path, rights in REQUIRED_ROOTS.items():
        location = Path(path)
        require(location.is_dir() and location.resolve() == location, "invalid policy root")
        yield location, rights
    for path in OPTIONAL_SYSTEM_DIRECTORIES:
        location = Path(path)
        if location.is_dir():
            real = location.resolve()
            if not real.is_relative_to("/usr"):
                yield real, READ_ONLY if path.startswith("/sys/") else READ_EXEC
    for path in OPTIONAL_SYSTEM_FILES:
        location = Path(path)
        if location.exists() and not location.is_symlink():
            yield location, READ_FILE


def install_filesystem(libc):
    abi = checked(libc.syscall(LANDLOCK_CREATE_RULESET, None, 0, 1), "Landlock ABI")
    require(abi >= 5, "Landlock ABI 5 required")
    handled = ctypes.c_uint64(HANDLED_ABI_5)
    fd = checked(
        libc.syscall(LANDLOCK_CREATE_RULESET, ctypes.byref(handled), ctypes.sizeof(handled), 0),
        "Landlock create",
    )
    try:
        for path, rights in rules():
            parent = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathRule(rights, parent)
                checked(libc.syscall(LANDLOCK_ADD_RULE, fd, 1, ctypes.byref(rule), 0), "Landlock add rule")
            finally:
                os.close(parent)
        checked(libc.syscall(LANDLOCK_RESTRICT_SELF, fd, 0), "Landlock restrict")
    finally:
        os.close(fd)
    return abi


def install_network(libc):
    load, equal, bit_set, result = 0x20, 0x15, 0x45, 0x06
    kill_process, allow, deny = 0x80000000, 0x7FFF0000, 0x00050000 | errno.EACCES
    instructions = [
        SockFilter(load, 0, 0, 4),  # struct seccomp_data.arch
        SockFilter(equal, 1, 0, AUDIT_ARCH_X86_64),
        SockFilter(result, 0, 0, kill_process),
        SockFilter(load, 0, 0, 0),  # struct seccomp_data.nr
        SockFilter(bit_set, 0, 1, 0x40000000),
        SockFilter(result, 0, 0, kill_process),
    ]
    for syscall in NETWORK_SYSCALLS:
        instructions.append(SockFilter(equal, 0, 1, syscall))
        instructions.append(SockFilter(result, 0, 0, deny))
    instructions.append(SockFilter(result, 0, 0, allow))
    wire = (SockFilter * len(instructions))(*instructions)
    program = SockFprog(len(wire), wire)
    checked(libc.prctl(22, 2, ctypes.byref(program), 0, 0), "set seccomp filter")


def target(args):
    if args == ["--generated-fixture"]:
        return [FIXTURE]
    if args == ["--help"] or (
        len(args) == 2 and args[0] in CLI_OPERATIONS and args[1] == "--help"
    ):
        return ["-m", TRAINER, *args]
    raise ValueError("unsupported CPU qualification command")


def main():
    argv = [PYTHON, "-I", "-B", *target(sys.argv[1:])]
    outer_filters = require_base_process()
    require_mount_modes()
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    with open("/dev/null", "rb") as empty:
        os.dup2(empty.fileno(), 0)
    checked(libc.syscall(CLOSE_RANGE, 3, ctypes.c_uint(-1), 2), "close inherited descriptors")
    checked(libc.prctl(38, 1, 0, 0, 0), "set no-new-privileges")
    abi = install_filesystem(libc)
    install_network(libc)
    env = {
        "PATH": "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin",
        "LD_LIBRARY_PATH": "/usr/local/nvidia/lib:/usr/local/nvidia/lib64",
        "HOME": "/work",
        "TMPDIR": "/work",
        "XDG_CACHE_HOME": "/work/.cache",
        "HF_HOME": "/work/.cache/huggingface",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_DATASETS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "PIP_NO_INDEX": "1",
        "UV_OFFLINE": "1",
        "EVE_CPU_OUTER_FILTER_COUNT": str(outer_filters),
        "EVE_CPU_LANDLOCK_ABI": str(abi),
    }
    os.chdir("/work")
    os.execve(PYTHON, argv, env)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"EVE CPU launcher held: {error}", file=sys.stderr)
        raise SystemExit(2) from None
