"""Stage private residual-specific EVE optimizer input before the owner signs the review."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Never

from opentour_cell.pilot import eve_authority, eve_task, live_authority
from opentour_cell.pilot.eve_scan import EveScanService
from opentour_cell.pilot.learning_mandate import PUBLIC_EVE_MANDATE

HOST_INPUTS = "eve-host-inputs"


def _need(condition: object) -> None:
    if not condition:
        raise ValueError("eve_fit_input_staging_held")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _protected_membership(rows: Sequence[dict[str, Any]], manifest: Any, benchmark: Any) -> bytes:
    cases = [
        eve_task.EveCase(
            row["case_id"],
            row["group_id"],
            row["features"]["question"],
            (eve_task.Passage(row["features"]["passage_id"], row["features"]["evidence"]),),
        )
        for row in sorted(rows, key=lambda row: row["case_id"])
    ]
    frozen = manifest.body["heldout"]
    _need(
        [case.case_id for case in cases] == frozen["case_ids"]
        and sorted({case.family_id for case in cases}) == frozen["family_ids"]
        and benchmark.case_content_digest(
            [
                benchmark.EveCase(
                    case.case_id,
                    case.family_id,
                    case.question,
                    tuple(p.passage_id for p in case.context),
                )
                for case in cases
            ]
        )
        == frozen["content_digest"]
    )
    return eve_task.host_fit_json(
        {
            "case_refs": [eve_task.host_fit_ref("case", case.case_id) for case in cases],
            "family_refs": sorted(
                {eve_task.host_fit_ref("family", case.family_id) for case in cases}
            ),
            "prompt_digests": [
                _sha(eve_task.host_fit_json(eve_task.host_fit_messages(case))) for case in cases
            ],
        }
    )


def _stage(
    args: argparse.Namespace, custodian: Any, owner_fd: int, handoff_fd: int
) -> dict[str, object]:
    from opentour_cell.pilot import signed_records

    benchmark = importlib.import_module("opentour_training.evaluation.eve_benchmark")
    scan = importlib.import_module("opentour_training.evaluation.eve_scan_capture")
    evidence = importlib.import_module("opentour_training.evaluation.eve_public_residual")
    intake = importlib.import_module("opentour_cell.pilot.source_intake")
    owner, handoff = args.directory, args.handoff_dir
    _need(not owner.is_relative_to(handoff) and not handoff.is_relative_to(owner))
    pin, _ = signed_records._load_root_pin()
    _need(pin.registry_id == evidence.REGISTRY_ID)
    service = EveScanService(
        owner, args.organization, args.workspace, args.channel, existing_only=True
    )
    actor, revision = args.owner, args.intake_revision
    with service.current(actor, write=False) as scope:
        _need(
            scope["engagement_id"] == evidence.ENGAGEMENT
            and scope["mandate_id"] == PUBLIC_EVE_MANDATE
            and scope["can_control"]
        )
    manifest = benchmark.manifest_from_json(custodian._json(handoff_fd, "manifest.json"))
    _need(manifest.manifest_digest == args.manifest_digest)
    binding, cases = scan._admitted_cases(service, actor, revision)
    _need(binding["authority_revision"] == scope["authority_revision"])
    expected = scan._prepare(manifest, binding, cases, args.max_new_tokens)
    request_wire = scan.request_bytes(expected)
    _need(custodian._read(handoff_fd, "request.json") == request_wire)
    capture = custodian._json(handoff_fd, "capture.json")
    runs = scan.captured_exports(expected, capture)
    draft = custodian._json(handoff_fd, "operator-review-draft.json")
    _need(
        isinstance(draft, dict)
        and draft.keys() == {"request_sha256", "capture_digest", "reviews"}
        and draft["request_sha256"] == _sha(request_wire)
        and draft["capture_digest"] == capture["capture_digest"]
    )
    refs = custodian._judgments(
        custodian._json(handoff_fd, "development-judgments.json"), {row["case_id"] for row in cases}
    )
    residual, *_ = evidence._reviewed_residual(draft["reviews"], refs, runs, cases, manifest)
    rows = evidence._fit_development_rows(residual, cases, refs)

    with scan.current_capture_binding(service, actor, revision) as (current, store):
        _need(current == binding)
    evidence._correction_lineage(store, revision, residual)
    development = eve_task.host_fit_json(rows)
    protected = _protected_membership(
        intake.protected_inputs(store, revision, include_groups=True), manifest, benchmark
    )
    evidence._check_fit_inputs(development, protected, residual, cases, refs, manifest)
    _need(len({_sha(eve_task.host_fit_json(row["messages"])) for row in rows}) == len(rows))
    _need(max(len(development), len(protected)) <= custodian.LIMIT)
    digests = {"development_sha256": _sha(development), "protected_sha256": _sha(protected)}
    output = owner / HOST_INPUTS
    with (
        scan.current_capture_binding(service, actor, revision) as (current, _),
        live_authority.public_eve_source_guard(
            owner,
            args.organization,
            scope["workflow"],
            connection_revision=scope["connection_revision"],
        ),
    ):
        _need(current == binding)
        authority = eve_authority.check_public_training_intake(
            owner, args.organization, scope["mandate_id"], revision, deadline=int(time.time())
        )
        _need(authority["workflow"] == scope["workflow"])
        custodian._check_directory(owner, owner_fd)
        custodian._check_directory(handoff, handoff_fd)
        try:
            os.mkdir(HOST_INPUTS, mode=0o700, dir_fd=owner_fd)
        except FileExistsError:
            pass
        with custodian._directory(output) as output_fd:
            for name, data in (
                (digests["development_sha256"], development),
                (digests["protected_sha256"], protected),
            ):
                custodian._write_once(output_fd, output, f"{name}.json", data)
    return {"state": "staged", "development_rows": len(rows), **digests}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("invalid_eve_fit_input_arguments")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--handoff-dir", required=True, type=Path)
    for name in (
        "organization",
        "workspace",
        "channel",
        "owner",
        "intake-revision",
        "manifest-digest",
    ):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--max-new-tokens", required=True, type=int)
    try:
        args = parser.parse_args(argv)
        custodian = importlib.import_module("opentour_training.evaluation.eve_capture_custodian")
        with (
            custodian._directory(args.directory) as owner_fd,
            custodian._directory(args.handoff_dir) as handoff_fd,
        ):
            result = _stage(args, custodian, owner_fd, handoff_fd)
    except Exception:
        # The underlying authority and JSON parsers can expose private file paths and case data.
        print('{"state":"held"}')
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0
