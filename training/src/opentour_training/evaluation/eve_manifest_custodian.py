"""Freeze an owner-local public EVE benchmark before the first inference.

The private handoff contains the source adapter's authored-cases.reviewed.json and a
separately pinned benchmark-review.json. The latter specifies reviewer, adjudicator,
connection_revision, authored_sha256, rubric_version, rubric_text, retrieval_settings_id,
max_new_tokens, alpha, materiality_min_errors, and min_recurring_families. Publish only
manifest.json there. The capture custodian consumes that document unchanged. The
operator's review pin identifies the reference material; it confers no source authority.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_capture_contract as capture
from opentour_training.evaluation import eve_capture_custodian as handoff
from opentour_training.evaluation import eve_scan_capture as scan
from opentour_training.training import eve_model_pin as pin

_REVIEW_FIELDS = {
    "reviewer",
    "adjudicator",
    "connection_revision",
    "authored_sha256",
    "rubric_version",
    "rubric_text",
    "retrieval_settings_id",
    "max_new_tokens",
    "alpha",
    "materiality_min_errors",
    "min_recurring_families",
}
_AUTHORED_FIELDS = {
    "case_id",
    "family_id",
    "split",
    "question",
    "evidence",
    "passage_id",
    "reference_disposition",
    "reference_answer",
}


def _need(condition: object) -> None:
    if not condition:
        raise eb.BenchmarkError("public_manifest_held")


def _pinned_json(fd: int, name: str, expected: str) -> dict[str, Any]:
    readout = importlib.import_module("opentour_cell.pilot.readout")
    wire = handoff._read(fd, name)
    _need(hashlib.sha256(wire).hexdigest() == expected)
    document: dict[str, Any] = readout.parse_manifest(wire)
    return document


def _freeze_version(handoff_fd: int, max_new_tokens: int) -> str:
    try:
        recorded = handoff._json(handoff_fd, "manifest.json")
    except FileNotFoundError:
        return capture.VERSION
    arms = eb.manifest_from_json(recorded).arms
    version = capture.arm_version(
        arms[capture.BASELINE]["change"], arms[capture.REPAIR]["change"], max_new_tokens
    )
    if version is None:
        raise eb.BenchmarkError("public_manifest_held")
    return version


def _project(
    rows: list[dict[str, Any]],
    authors: dict[str, dict[str, Any]],
    split: str,
    adjudicator: str,
) -> tuple[list[eb.EveCase], list[eb.ReferenceJudgment]]:
    """Use the sealed native family IDs, including collapsed equivalent input families."""
    native_digest = importlib.import_module("opentour_cell.pilot.operating_point").digest
    families: dict[str, set[str]] = defaultdict(set)
    cases, judgments = [], []
    for row in rows:
        cid, group, features = row["case_id"], row["group_id"], row["features"]
        item = authors[cid]
        disposition, answer = item["reference_disposition"], item["reference_answer"]
        _need(
            set(item) == _AUTHORED_FIELDS
            and item["split"] == split
            and isinstance(item["family_id"], str)
            and item["family_id"].strip()
            and all(item[k] == features[k] for k in ("question", "evidence", "passage_id"))
            and (
                (disposition == "abstain" and answer is None)
                or (disposition == "answer" and isinstance(answer, str) and answer.strip())
            )
        )
        if split == "development":
            _need(row["adjudicator_id"] == adjudicator and row["reference"] == disposition)
        families[group].add(item["family_id"])
        context_ids = (features["passage_id"],)
        cases.append(eb.EveCase(cid, group, features["question"], context_ids))
        judgments.append(
            eb.ReferenceJudgment(
                cid,
                disposition == "abstain",
                answer,
                () if answer is None else context_ids,
            )
        )
    _need(all(group == "grp-" + native_digest(sorted(ids))[:32] for group, ids in families.items()))
    return cases, judgments


def _run(args: argparse.Namespace, owner_fd: int, handoff_fd: int) -> eb.FrozenManifest:
    native = importlib.import_module("opentour_cell.pilot.eve_scan")
    source = importlib.import_module("opentour_cell.pilot.source_intake")
    live = importlib.import_module("opentour_cell.pilot.live_authority")
    owner, location = args.directory, args.handoff_dir
    _need(
        not location.is_relative_to(owner)
        and not owner.is_relative_to(location)
        and not os.path.samestat(os.fstat(owner_fd), os.fstat(handoff_fd))
    )
    service = native.EveScanService(
        owner,
        args.organization,
        args.workspace,
        args.channel,
        existing_only=True,
    )
    scope, generation, revision = service._public_freeze_scope(args.actor)
    _need((generation, revision) == (args.scan_generation, args.source_revision))
    current = (service, args.actor, args.intake_revision)
    with scan.current_capture_binding(*current) as (before, store):
        _need(
            before["generation"] == generation
            and before["source_revision"] == revision
            and before["authority_revision"] == scope["authority_revision"]
        )
        with live.public_eve_source_guard(
            owner,
            args.organization,
            scope["workflow"],
            connection_revision=scope["connection_revision"],
        ):
            review = _pinned_json(handoff_fd, "benchmark-review.json", args.review_sha256)
            _need(
                set(review) == _REVIEW_FIELDS
                and review["reviewer"] == scope["reviewer"] == args.actor
                and review["connection_revision"] == scope["connection_revision"]
                and all(
                    isinstance(review[k], str) and review[k].strip()
                    for k in ("rubric_text", "rubric_version")
                )
                and type(review["alpha"]) in (int, float)
                and 0 < review["alpha"] < 1
                and type(review["materiality_min_errors"]) is int
                and review["materiality_min_errors"] >= 1
                and type(review["min_recurring_families"]) is int
                and review["min_recurring_families"] >= 2
            )
            _, grant = source._verified_marker(store, args.intake_revision)
            _need(
                grant["owner_id"] == args.actor and grant["adjudicators"] == [review["adjudicator"]]
            )
            authored = _pinned_json(
                handoff_fd, "authored-cases.reviewed.json", review["authored_sha256"]
            )

    # Use the owning public freeze to match its current scan-specific private output. A marker
    # from another valid intake for the same grant cannot select this benchmark.
    _need(service.freeze_public_intake(args.actor, generation, revision) == args.intake_revision)
    _need(
        set(authored) == {"schema_version", "status", "cases"}
        and authored["schema_version"] == "opentour.public-eve-authored-draft.v1"
        and authored["status"] == "operator-reviewed-authored-input"
        and isinstance(authored["cases"], list)
    )
    authors = {item["case_id"]: item for item in authored["cases"]}
    development = source.development_rows(store, args.intake_revision)
    protected = source.protected_inputs(store, args.intake_revision, include_groups=True)
    _need(
        len(authors) == len(authored["cases"])
        and set(authors) == {r["case_id"] for r in development + protected}
    )
    dev_cases, dev_key = _project(development, authors, "development", review["adjudicator"])
    held_cases, held_key = _project(protected, authors, "heldout", review["adjudicator"])
    version = _freeze_version(handoff_fd, review["max_new_tokens"])
    benchmark_binding = [before, scope["binding"], args.review_sha256]
    if version != capture.LEGACY_VERSION:
        benchmark_binding.append(version)
    manifest = eb.freeze_manifest(
        benchmark_id=eb.digest(benchmark_binding),
        evidence_tier="generated",
        adjudicator_kind="public_rehearsal_operator",
        development_cases=dev_cases,
        development_key=dev_key,
        heldout_cases=held_cases,
        heldout_key=held_key,
        heldout_exclusions=[],
        arms=[
            eb.ArmConfig(
                arm,
                capture.arm_change(arm, review["max_new_tokens"], version=version),
                pin.BASE_REVISION,
                revision,
                review["retrieval_settings_id"],
            )
            for arm in (capture.BASELINE, capture.REPAIR)
        ],
        rubric_version=review["rubric_version"],
        rubric_text=review["rubric_text"],
        alpha=review["alpha"],
        materiality_min_errors=review["materiality_min_errors"],
        min_recurring_families=review["min_recurring_families"],
    )
    request = scan.prepare_current_scan(*current, manifest, review["max_new_tokens"])
    wire = eb.canonical(eb.manifest_to_json(manifest))
    with (
        scan.current_capture_binding(*current) as (after, _),
        live.public_eve_source_guard(
            owner,
            args.organization,
            scope["workflow"],
            connection_revision=scope["connection_revision"],
        ),
    ):
        _need(before == after == request["scan"] and source._training_current(store, grant))
        handoff._check_directory(owner, owner_fd)
        handoff._write_once(handoff_fd, location, "manifest.json", wire)
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = handoff._Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--handoff-dir", type=Path, required=True)
    parser.add_argument("--scan-generation", type=int, required=True)
    for name in (
        "organization",
        "workspace",
        "channel",
        "actor",
        "intake-revision",
        "source-revision",
        "review-sha256",
    ):
        parser.add_argument("--" + name, required=True)
    try:
        args = parser.parse_args(argv)
        with (
            handoff._directory(args.directory) as owner,
            handoff._directory(args.handoff_dir) as fd,
        ):
            manifest = _run(args, owner, fd)
    except Exception:
        # Native errors may contain identifiers, case text or private filesystem paths.
        print('{"state":"held"}')
        return 2
    print(
        json.dumps(
            {
                "state": "frozen",
                "evidence_tier": "generated",
                "manifest_digest": manifest.manifest_digest,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
