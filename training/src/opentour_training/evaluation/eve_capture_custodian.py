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
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Never

from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_scan_capture as scan
from opentour_training.training import eve_dev_capture as capture

LIMIT = 8 * 1024 * 1024


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("development_handoff_unavailable")


def _json(path: Path) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        _require(len(obj) == len(pairs))
        return obj

    return json.loads(capture._read_private(path, LIMIT), object_pairs_hook=unique)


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


def _write_once(path: Path, data: bytes) -> None:
    _require(len(data) <= LIMIT)
    try:
        capture._publish(path, data)
    except FileExistsError:
        _require(capture._read_private(path, LIMIT) == data)


def _run(args: argparse.Namespace) -> None:
    native = importlib.import_module("opentour_cell.pilot.eve_scan")
    owner, handoff = args.directory, args.handoff_dir
    for folder in (owner, handoff):
        _require(
            folder.is_absolute()
            and folder.resolve(strict=True) == folder
            and folder.is_dir()
            and folder.stat().st_uid == os.geteuid()
            and not folder.stat().st_mode & 0o077
        )
    _require(not handoff.is_relative_to(owner) and not owner.is_relative_to(handoff))
    service = native.open_eve_scan_service(owner, args.organization, args.workspace, args.channel)
    _require(service is not None)
    # Actor and scope are checked by the installed service. A supplied manifest digest pins
    # local input selection only; it cannot grant rights, a paid capability or a live tier.
    with service.current(args.actor, write=False):
        manifest = eb.manifest_from_json(_json(handoff / "manifest.json"))
    _require(manifest.manifest_digest == args.manifest_digest)
    bound = (service, args.actor, args.intake_revision, manifest)
    req = scan.prepare_current_scan(*bound, args.max_new_tokens)
    request_bytes = scan.request_bytes(req)
    path = handoff / "request.json"
    if args.action == "prepare":
        output, result = path, request_bytes
    else:
        _require(capture._read_private(path, LIMIT) == request_bytes)
        judgments = _judgments(
            _json(handoff / "development-judgments.json"), {c["case_id"] for c in req["cases"]}
        )
        finding = scan.assess_current_scan(
            *bound, judgments, args.max_new_tokens, _json(handoff / "capture.json")
        )
        output, result = handoff / "assessment.json", scan.request_bytes(finding)
    with scan.current_capture_binding(service, args.actor, args.intake_revision) as (current, _):
        _require(current == req["scan"])
        _write_once(output, result)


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
        _run(args)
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
