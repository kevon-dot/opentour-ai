"""Prepare native development-only capture inputs and assess the returned EVE observations.

Runs on the assessment side. The model process receives only the compiled request. A local
receipt identifies the model bytes, prompt and responses it observed. Independent correction,
compute authorization and ongoing eligibility are separate checks for a live offer.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_capture_contract as capture
from opentour_training.training import eve_model_pin as eve


def _need(condition: object, code: str) -> None:
    if not condition:
        raise eb.BenchmarkError(code)


@contextmanager
def current_capture_binding(
    service: Any, actor: str, intake_revision: str
) -> Iterator[tuple[dict[str, Any], Any]]:
    """Hold current custody, mandate and watcher while committing a private projection."""
    lr = importlib.import_module("opentour_cell.pilot.learning_runs")
    intake = importlib.import_module("opentour_cell.pilot.source_intake")
    store = lr.LocalLearningRunGrant(service.directory / "eve-learning-selection.json").store
    with service.current(actor, write=False) as current:
        _, grant = intake._verified_marker(store, intake_revision)
        _need(
            grant["organization"] == current["tenant"]
            and grant["engagement"] == current["engagement_id"]
            and grant["workflow"] == current["workflow"]
            and "delegation" in grant,
            "scan_intake_scope_mismatch",
        )
        ledger, source = intake._delegated_run(store, grant)
        with (
            ledger.guard_evaluation_source(
                current["mandate_id"], source["run_id"], actor=source["delegate"]
            ) as admitted,
            service.read_db() as db,
        ):
            row = service.existing_row(db, current["binding"])
            _need(
                row["state"] == "watching"
                and row["source"]
                and not row["problem"]
                and row["source_scope"] == current["discovery_revision"],
                "current_scan_required",
            )
            _need(
                admitted["source_revision"] == row["source"]
                and {"question", "evidence", "passage_id"} <= set(grant["permitted_features"]),
                "scan_intake_scope_mismatch",
            )
            yield (
                {
                    "source_revision": row["source"],
                    "generation": row["generation"],
                    "authority_revision": current["authority_revision"],
                    "intake_revision": intake_revision,
                },
                store,
            )


def _admitted_cases(
    service: Any, actor: str, intake_revision: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    intake = importlib.import_module("opentour_cell.pilot.source_intake")
    with current_capture_binding(service, actor, intake_revision) as (before, store):
        frozen_revision = before["intake_revision"]
    # Native development_rows manages its own custody transaction.
    rows = intake.development_rows(store, frozen_revision)
    cases = [
        {
            "case_id": row["case_id"],
            "family_id": row["group_id"],
            "question": row["features"]["question"],
            "passages": [
                {"id": row["features"]["passage_id"], "text": row["features"]["evidence"]}
            ],
        }
        for row in rows
    ]
    with current_capture_binding(service, actor, intake_revision) as (after, _):
        _need(before == after, "scan_changed_during_projection")
        return after, cases


def _prepare(
    manifest: eb.FrozenManifest,
    scan: dict[str, Any],
    cases: Sequence[dict[str, Any]],
    max_new_tokens: int,
) -> dict[str, Any]:
    eb.verify_manifest(manifest)
    _need(manifest.body["evidence_tier"] == "generated", "unverified_evidence_tier")
    arms = manifest.arms
    _need(set(arms) == {capture.BASELINE, capture.REPAIR}, "capture_arms_missing")
    baseline, repair = arms[capture.BASELINE], arms[capture.REPAIR]
    _need(
        baseline["change"] == capture.arm_change(capture.BASELINE, max_new_tokens)
        and repair["change"] == capture.arm_change(capture.REPAIR, max_new_tokens)
        and baseline["retrieval_settings_id"] == repair["retrieval_settings_id"]
        and all(
            arm["source_snapshot_id"] == scan["source_revision"]
            and arm["served_revision"] == eve.BASE_REVISION
            for arm in (baseline, repair)
        ),
        "capture_arm_scope_mismatch",
    )
    typed = []
    inputs = []
    for case in cases:
        _need(
            set(case) == {"case_id", "family_id", "question", "passages"},
            "development_projection_invalid",
        )
        inputs.append({key: case[key] for key in ("case_id", "question", "passages")})
        typed.append(
            eb.EveCase(
                case["case_id"],
                case["family_id"],
                case["question"],
                tuple(p["id"] for p in case["passages"]),
            )
        )
    _need(
        eb.case_content_digest(typed) == manifest.body["development"]["content_digest"]
        and sorted(x.case_id for x in typed) == manifest.body["development"]["case_ids"]
        and not ({x.case_id for x in typed} & set(manifest.body["heldout"]["case_ids"]))
        and not ({x.family_id for x in typed} & set(manifest.body["heldout"]["family_ids"])),
        "capture_development_split_mismatch",
    )
    request = {
        "version": capture.VERSION,
        "scan": scan,
        "base_revision": eve.BASE_REVISION,
        "manifest_digest": manifest.manifest_digest,
        "rubric_digest": manifest.body["rubric"]["digest"],
        "arm_config_digests": {arm: eb.digest(config) for arm, config in arms.items()},
        "retrieval_settings_id": baseline["retrieval_settings_id"],
        "max_new_tokens": max_new_tokens,
        "cases": sorted(inputs, key=lambda row: row["case_id"]),
    }
    capture.check_request(request)
    normalized = [
        (
            " ".join(c["question"].casefold().split()),
            tuple(sorted(" ".join(p["text"].casefold().split()) for p in c["passages"])),
        )
        for c in inputs
    ]
    _need(len(set(normalized)) == len(normalized), "duplicate_development_input")
    return request


def prepare_current_scan(
    service: Any, actor: str, intake_revision: str, manifest: eb.FrozenManifest, max_new_tokens: int
) -> dict[str, Any]:
    """Only admitted development questions and passages cross into the offline runtime."""
    scan, cases = _admitted_cases(service, actor, intake_revision)
    return _prepare(manifest, scan, cases, max_new_tokens)


def request_bytes(request: dict[str, Any]) -> bytes:
    return json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def captured_exports(request: dict[str, Any], receipt: dict[str, Any]) -> dict[str, eb.ArmRun]:
    """Decode the actual response per recorded arm. An invalid response holds the comparison."""
    capture.check_request(request)
    expected = hashlib.sha256(request_bytes(request)).hexdigest()
    capture.check_receipt(request, expected, receipt)
    collected: dict[str, list[eb.ArmOutput]] = {capture.BASELINE: [], capture.REPAIR: []}
    for index, case in enumerate(request["cases"]):
        for offset, arm in enumerate((capture.BASELINE, capture.REPAIR)):
            event = receipt["events"][2 * index + offset]
            out = capture.parse_output(event["raw_response"])
            collected[arm].append(
                eb.ArmOutput(
                    case["case_id"],
                    out["answer"],
                    tuple(out["citations"]),
                    out["abstained"],
                    request["base_revision"],
                    request["scan"]["source_revision"],
                    request["retrieval_settings_id"],
                )
            )
    return {
        arm: eb.ArmRun(
            arm, request["manifest_digest"], tuple(o.case_id for o in outputs), tuple(outputs)
        )
        for arm, outputs in collected.items()
    }


def assess_current_scan(
    service: Any,
    actor: str,
    intake_revision: str,
    manifest: eb.FrozenManifest,
    judgments: Sequence[eb.ReferenceJudgment],
    max_new_tokens: int,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    """Rebuild the expected private request from admitted inputs before running OPE-555 grading."""
    scan, cases = _admitted_cases(service, actor, intake_revision)
    req = _prepare(manifest, scan, cases, max_new_tokens)
    runs = captured_exports(req, receipt)
    typed = [
        eb.EveCase(
            c["case_id"], c["family_id"], c["question"], tuple(p["id"] for p in c["passages"])
        )
        for c in cases
    ]
    _need(
        all(ref.disputed or ref.should_abstain == (ref.answer is None) for ref in judgments),
        "development_reference_inconsistent",
    )
    finding = eb.assess_development(
        manifest,
        development_cases=typed,
        development_key=judgments,
        baseline=runs[capture.BASELINE],
        repair=runs[capture.REPAIR],
    )
    return {
        "evidence_tier": manifest.body["evidence_tier"],
        "manifest_digest": manifest.manifest_digest,
        "source_revision": scan["source_revision"],
        "base_revision": eve.BASE_REVISION,
        "capture_digest": receipt["capture_digest"],
        "verified": finding.verified,
        "unresolved": len(typed) - finding.verified,
        "baseline_serious": finding.baseline_serious,
        "repair_serious": finding.repair_serious,
        "fixes": finding.fixes,
        "regressions": finding.regressions,
        "residual_family_count": len(finding.residual_error_families),
        "material_recurring_residual": finding.material_recurring_residual
        if finding.verified
        else None,
    }
