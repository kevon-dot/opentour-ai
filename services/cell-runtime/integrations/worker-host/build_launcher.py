"""Assemble a self-contained Linux launcher from an independently verified worker ZIP."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

HOST = Path(__file__).resolve().parent
ASSETS = (
    "opentour-cycle.service",
    "stage_open_weight.py",
    "snapshot_boundary.py",
    "controller_check.py",
)


def build(kit: Path, expected: str, output: Path) -> str:
    data = kit.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected:
        raise ValueError("worker ZIP differs from its independently supplied SHA-256")
    with ZipFile(io.BytesIO(data)) as archive:
        metadata = json.loads(archive.read("PROVENANCE.json"))
    if (
        metadata["source_repository"] != "kevon-dot/opentour-ai"
        or metadata["python_version"] != "3.12.16"
    ):
        raise ValueError("unrecognized worker release")
    payload = {
        "__main__.py": (HOST / "host_launcher.py").read_bytes(),
        "worker.zip": data,
        **{name: (HOST / name).read_bytes() for name in ASSETS},
    }
    toolchain = json.loads((HOST.parents[3] / "tools/toolchain.json").read_text())
    python = toolchain["tools"]["python"]
    if python["version"] != metadata["python_version"]:
        raise ValueError("worker and pinned runtime versions differ")
    payload["runtime-sha256.json"] = json.dumps(
        {arch: python["artifacts"]["Linux-" + arch]["sha256"] for arch in ("aarch64", "x86_64")},
        sort_keys=True,
    ).encode()
    payload["release.json"] = json.dumps(
        {
            "worker_sha256": digest,
            "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in payload.items()},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    binary = io.BytesIO(b"#!/usr/bin/python3 -I\n")
    binary.seek(0, 2)
    with ZipFile(binary, "a") as archive:
        for name, raw in sorted(payload.items()):
            info = ZipInfo(name)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw, compress_type=ZIP_STORED)
    content = binary.getvalue()
    with output.open("xb") as handle:
        handle.write(content)
    output.chmod(0o755)
    return hashlib.sha256(content).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kit", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(build(args.kit, args.sha256, args.output), args.output.name)
