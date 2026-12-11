"""Build a deterministic salary runner package from an exact local Git revision."""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
PYTHON = (3, 12, 16)
RUNTIME = ".".join(map(str, PYTHON))
FORMAT = "opentour.salary-candidate-package.v1"
MODULES = (
    "opentour_cell/__init__.py",
    "opentour_cell/pilot/__init__.py",
    "opentour_cell/pilot/salary_rules.py",
    "opentour_cell/pilot/salary_runner.py",
    "opentour_cell/pilot/salary_vendor.py",
)
IMPORTS = frozenset(
    {
        "__future__",
        "argparse",
        "collections.abc",
        "contextlib",
        "dataclasses",
        "decimal",
        "hashlib",
        "hmac",
        "json",
        "opentour_cell.pilot.salary_rules",
        "opentour_cell.pilot.salary_vendor",
        "os",
        "pathlib",
        "re",
        "secrets",
        "stat",
        "sys",
        "typing",
        "unicodedata",
    }
)
MAX_MODULE_BYTES = 256 * 1024
REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class BuildError(ValueError):
    """An expected build rejection with a fixed diagnostic."""


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _git(root: Path, *args: str) -> bytes:
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        return subprocess.check_output(
            ["git", "--no-lazy-fetch", "--no-replace-objects", "-C", str(root), *args],
            env=environment,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        raise BuildError("local_git_object_unavailable") from None


def _check_revision(root: Path, revision: str) -> None:
    if not REVISION.fullmatch(revision):
        raise BuildError("exact_commit_required")
    resolved = _git(root, "rev-parse", "--verify", revision + "^{commit}").strip()
    if resolved != revision.encode("ascii"):
        raise BuildError("exact_commit_required")
    _git(root, "merge-base", "--is-ancestor", revision, "HEAD")


def _module(root: Path, revision: str, name: str) -> bytes:
    path = f"services/cell-runtime/src/{name}"
    entry = _git(root, "ls-tree", "-z", revision, "--", path)
    metadata, _, git_path = entry.partition(b"\t")
    fields = metadata.split()
    if (
        git_path != path.encode("ascii") + b"\0"
        or len(fields) != 3
        or fields[:2] != [b"100644", b"blob"]
    ):
        raise BuildError("candidate_module_missing_or_unsafe")
    blob = fields[2].decode("ascii")
    if int(_git(root, "cat-file", "-s", blob)) > MAX_MODULE_BYTES:
        raise BuildError("candidate_module_too_large")
    payload = _git(root, "cat-file", "blob", blob)
    try:
        tree = ast.parse(payload)
    except (SyntaxError, ValueError):
        raise BuildError("candidate_module_is_invalid_python") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(alias.name not in IMPORTS for alias in node.names):
            raise BuildError("candidate_module_import_outside_allowlist")
        if isinstance(node, ast.ImportFrom) and (node.level or node.module not in IMPORTS):
            raise BuildError("candidate_module_import_outside_allowlist")
    return payload


def _zip(files: dict[str, bytes], *, executable: str = "", prefix: bytes = b"") -> bytes:
    # Follow the original pilot kit's ordering and metadata without loading a checkout script.
    data = io.BytesIO()
    data.write(prefix)
    with ZipFile(data, "w", compression=ZIP_STORED) as archive:
        for name, payload in sorted(files.items()):
            entry = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (0o100755 if name == executable else 0o100644) << 16
            archive.writestr(entry, payload)
    return data.getvalue()


def build(root: Path, revision: str) -> bytes:
    """Package committed runner code without running the candidate or opening data."""
    if sys.version_info[:3] != PYTHON:
        raise BuildError("pinned_python_required")
    _check_revision(root, revision)
    modules = {name: _module(root, revision, name) for name in MODULES}
    provenance = {
        "schema_version": FORMAT,
        "artifact_kind": "synthetic_candidate_package",
        "source_commit": revision,
        "python_version": RUNTIME,
        "module_sha256": {name: _sha256(payload) for name, payload in modules.items()},
    }
    modules["__main__.py"] = f"""import sys

if sys.version_info[:3] != {PYTHON!r}:
    print("pinned_python_required", file=sys.stderr)
    raise SystemExit(2)
if sys.argv[1:] == ["--version"]:
    print("opentour-salary {revision}")
    raise SystemExit(0)

from opentour_cell.pilot.salary_runner import main
raise SystemExit(main())
""".encode()
    executable = "opentour-salary.pyz"
    files = {
        executable: _zip(modules, prefix=b"#!/usr/bin/env python3\n"),
        "PROVENANCE.json": (json.dumps(provenance, indent=2, sort_keys=True) + "\n").encode(),
    }
    files["SHA256SUMS"] = "".join(
        f"{_sha256(payload)}  {name}\n" for name, payload in sorted(files.items())
    ).encode("ascii")
    return _zip(files, executable=executable)


def _publish(package: bytes, output: Path) -> None:
    published = False
    try:
        directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            stage = f".salary-package-{secrets.token_hex(16)}"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            staged = os.open(stage, flags, 0o600, dir_fd=directory)
            try:
                with os.fdopen(staged, "wb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(package)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(
                    stage,
                    output.name,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=False,
                )
                published = True
            finally:
                os.unlink(stage, dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        code = (
            "candidate_package_publication_unconfirmed"
            if published
            else "candidate_package_publish_failed"
        )
        raise BuildError(code) from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--revision", required=True, help="Full commit SHA reachable from local HEAD"
    )
    parser.add_argument("output", type=Path, help="New ZIP path")
    args = parser.parse_args()
    try:
        package = build(ROOT, args.revision)
        _publish(package, args.output)
    except BuildError as error:
        parser.exit(2, f"{error}\n")
    print(_sha256(package))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
