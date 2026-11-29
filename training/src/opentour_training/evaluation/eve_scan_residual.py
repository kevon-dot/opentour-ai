"""Measure generated EVE scan evidence from two prepared development exports (OPE-562).

The workplace watcher supplies the observed snapshot. A rehearsal caller separately freezes the
OPE-555 manifest and supplies the development judgments and both exported model outputs. The
export format identifies the retrieval settings on each row. It cannot distinguish two prompt
variants that share those settings. This stage has no verifier for live exports or fit authority.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation.eve_fixtures import load_prepared_export


def measure_prepared_residual(
    manifest: eb.FrozenManifest,
    *,
    source_revision: str,
    served_revision: str,
    rubric_digest: str,
    development_cases: Sequence[eb.EveCase],
    development_key: Sequence[eb.ReferenceJudgment],
    baseline_export: Path,
    repair_export: Path,
) -> dict[str, Any]:
    """Return a reproducible aggregate for this generated source, frozen split and arm pair."""
    eb.verify_manifest(manifest)
    if manifest.body["evidence_tier"] != "generated":
        raise eb.BenchmarkError("generated_scan_evidence_required")
    if not re.fullmatch(r"[0-9a-f]{64}", source_revision):
        raise eb.BenchmarkError("observed_scan_snapshot_required")
    if not re.fullmatch(r"[0-9a-f]{40}", served_revision):
        raise eb.BenchmarkError("registered_base_revision_required")
    arms = manifest.arms
    if set(arms) != {eb.BASELINE_ARM, eb.REPAIR_ARM}:
        raise eb.BenchmarkError("paired_development_arms_required")
    if (
        any(
            arm["source_snapshot_id"] != source_revision
            or arm["served_revision"] != served_revision
            for arm in arms.values()
        )
        or manifest.body["rubric"]["digest"] != rubric_digest
    ):
        raise eb.BenchmarkError("scan_scope_mismatch")
    if (
        arms[eb.BASELINE_ARM]["retrieval_settings_id"]
        == arms[eb.REPAIR_ARM]["retrieval_settings_id"]
    ):
        raise eb.BenchmarkError("prepared_arm_attribution_indistinguishable")

    # A relabelled copy on the same passages must not multiply support within development.
    # The frozen source split supplies the case and family identities.
    observed_inputs = {
        (
            " ".join(unicodedata.normalize("NFKC", case.question).casefold().split()),
            tuple(sorted(set(case.context_ids))),
        )
        for case in development_cases
    }
    if len(observed_inputs) != len(development_cases):
        raise eb.BenchmarkError("duplicate_development_input")
    if any(
        not ref.disputed and (ref.should_abstain != (ref.answer is None)) for ref in development_key
    ):
        raise eb.BenchmarkError("development_reference_inconsistent")

    expected_ids = {case.case_id for case in development_cases}
    runs = []
    output_digests = []
    for arm_id, path in ((eb.BASELINE_ARM, baseline_export), (eb.REPAIR_ARM, repair_export)):
        run = load_prepared_export(path, arm_id, manifest.manifest_digest)
        actual_ids = {row.case_id for row in run.outputs}
        if actual_ids - expected_ids:
            raise eb.BenchmarkError("output_outside_development")
        if actual_ids != expected_ids:
            raise eb.BenchmarkError("paired_development_output_missing")
        for row in run.outputs:
            if row.abstained and row.answer is not None:
                raise eb.BenchmarkError("development_output_inconsistent")
            if not row.abstained and (row.answer is None or not row.answer.strip()):
                raise eb.BenchmarkError("paired_development_output_missing")
        runs.append(run)
        ordered = sorted(run.outputs, key=lambda row: row.case_id)
        output_digests.append(eb.digest([asdict(row) for row in ordered]))
    finding = eb.assess_development(
        manifest,
        development_cases=development_cases,
        development_key=development_key,
        baseline=runs[0],
        repair=runs[1],
    )
    report = {
        "evidence_tier": "generated",
        "source_revision": source_revision,
        "served_revision": served_revision,
        "benchmark_manifest_digest": manifest.manifest_digest,
        "rubric_digest": rubric_digest,
        "arm_config_digests": {arm_id: eb.digest(config) for arm_id, config in arms.items()},
        "development_cases": len(development_cases),
        "verified": finding.verified,
        "unresolved": len(development_cases) - finding.verified,
        "baseline_serious": finding.baseline_serious,
        "repair_serious": finding.repair_serious,
        "fixes": finding.fixes,
        "regressions": finding.regressions,
        "residual_family_count": len(finding.residual_error_families),
        "material_recurring_residual": finding.material_recurring_residual
        if finding.verified
        else None,
    }
    # Bind the exact generated measurements and affected independent families even when two
    # output pairs happen to produce the same totals. Keep individual predictions and IDs private.
    return {
        **report,
        "residual_ref": eb.digest(
            ["eve_scan_development.v1", report, output_digests, finding.residual_error_families]
        ),
    }
