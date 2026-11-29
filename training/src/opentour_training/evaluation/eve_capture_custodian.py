"""Prepare and assess one private EVE development capture from the installed watcher.

Run with the CPU training wheel and the trusted installed cell runtime on the interpreter's
import path. Supply the full path to a separate owner-private handoff directory (0700).
Place the OPE-555 manifest_to_json document in manifest.json. The prepare action writes
request.json for the offline model process. For assess, place its capture.json and a JSON
array of development ReferenceJudgment records in development-judgments.json. Assessment
writes generated-tier aggregate findings to assessment.json. Keep the handoff under the
source custodian's access controls and give only request.json to the model process.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import secrets
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Never

from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_scan_capture as scan

LIMIT = 8 * 1024 * 1024


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("development_handoff_unavailable")


def _check_directory(path: Path, fd: int) -> None:
    current = os.fstat(fd)
    _require(
        path.is_absolute()
        and path.resolve(strict=True) == path
        and os.path.samestat(path.lstat(), current)
        and stat.S_ISDIR(current.st_mode)
        and current.st_uid == os.geteuid()
        and not current.st_mode & 0o077
    )


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_directory(path, fd)
        yield fd
    finally:
        os.close(fd)


def _read(fd: int, name: str) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as file:
        st = os.fstat(file.fileno())
        _require(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.geteuid()
            and st.st_nlink == 1
            and not st.st_mode & 0o077
            and st.st_size <= LIMIT
        )
        data = file.read(LIMIT + 1)
        _require(len(data) <= LIMIT)
        return data


def _json(fd: int, name: str) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        _require(len(obj) == len(pairs))
        return obj

    return json.loads(_read(fd, name), object_pairs_hook=unique)


def _judgments(value: Any, expected: set[str]) -> list[eb.ReferenceJudgment]:
    _require(isinstance(value, list) and len(value) == len(expected))
    result = []
    for row in value:
        _require(
            isinstance(row, dict)
            and set(row)
            == {"case_id", "should_abstain", "answer", "supporting_citations", "disputed"}
            and isinstance(row["case_id"], str)
            and row["case_id"] in expected
            and type(row["should_abstain"]) is bool
            and type(row["disputed"]) is bool
            and (row["answer"] is None or isinstance(row["answer"], str))
            and isinstance(row["supporting_citations"], list)
            and all(isinstance(c, str) for c in row["supporting_citations"])
        )
        result.append(
            eb.ReferenceJudgment(
                **(row | {"supporting_citations": tuple(row["supporting_citations"])})
            )
        )
    _require({r.case_id for r in result} == expected)
    return result


def _write_once(fd: int, directory: Path, name: str, data: bytes) -> None:
    _require(len(data) <= LIMIT)
    tmp = ".custodian-" + secrets.token_hex(16)
    temporary = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
    try:
        with os.fdopen(temporary, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        _check_directory(directory, fd)
        try:
            os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            _require(_read(fd, name) == data)
    finally:
        os.unlink(tmp, dir_fd=fd)
    os.fsync(fd)


def _run(args: argparse.Namespace, owner_fd: int, handoff_fd: int) -> None:
    native = importlib.import_module("opentour_cell.pilot.eve_scan")
    owner, handoff = args.directory, args.handoff_dir
    _require(
        not handoff.is_relative_to(owner)
        and not owner.is_relative_to(handoff)
        and not os.path.samestat(os.fstat(owner_fd), os.fstat(handoff_fd))
    )
    service = native.open_eve_scan_service(owner, args.organization, args.workspace, args.channel)
    _require(service is not None)
    # Actor and scope are checked by the installed service. A supplied manifest digest pins
    # local input selection only; it cannot grant rights, a paid capability or a live tier.
    with service.current(args.actor, write=False):
        manifest = eb.manifest_from_json(_json(handoff_fd, "manifest.json"))
    _require(manifest.manifest_digest == args.manifest_digest)
    bound = (service, args.actor, args.intake_revision, manifest)
    req = scan.prepare_current_scan(*bound, args.max_new_tokens)
    request_bytes = scan.request_bytes(req)
    path = "request.json"
    if args.action == "prepare":
        output, result = path, request_bytes
    else:
        _require(_read(handoff_fd, path) == request_bytes)
        judgments = _judgments(
            _json(handoff_fd, "development-judgments.json"), {c["case_id"] for c in req["cases"]}
        )
        finding = scan.assess_current_scan(
            *bound, judgments, args.max_new_tokens, _json(handoff_fd, "capture.json")
        )
        output, result = "assessment.json", scan.request_bytes(finding)
    with scan.current_capture_binding(service, args.actor, args.intake_revision) as (current, _):
        _require(current == req["scan"])
        _check_directory(owner, owner_fd)
        _check_directory(handoff, handoff_fd)
        _write_once(handoff_fd, handoff, output, result)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("invalid_custodian_arguments")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("prepare", "assess"))
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--handoff-dir", required=True, type=Path)
    for name in (
        "organization",
        "workspace",
        "channel",
        "actor",
        "intake-revision",
        "manifest-digest",
    ):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--max-new-tokens", required=True, type=int)
    try:
        args = parser.parse_args(argv)
        with _directory(args.directory) as owner_fd, _directory(args.handoff_dir) as handoff_fd:
            _run(args, owner_fd, handoff_fd)
    except Exception:
        # The installed verifier and file/parser exceptions can contain private paths or values.
        print('{"state":"held"}')
        return 2
    print(
        json.dumps(
            {
                "state": "prepared" if args.action == "prepare" else "assessed",
                "evidence_tier": "generated",
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
