"""Generated development-only prepared exports. No model, network or protected score runs."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest
from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation.eve_scan_residual import measure_prepared_residual

SOURCE = "a" * 64
MODEL = "b" * 40
RUBRIC = "Generated supported answer with a verified citation; otherwise abstain."


def fixture(
    tmp_path: Path,
    *,
    source: str = SOURCE,
    duplicate: bool = False,
    dispute_all: bool = False,
    same_retrieval: bool = False,
) -> dict[str, Any]:
    cases = [
        eb.EveCase(f"dev-{i}", f"group-{i}", f"Question {i}?", (f"passage-{i}",)) for i in range(5)
    ]
    if duplicate:
        cases[4] = replace(cases[0], case_id="dev-4", family_id="group-4", question=" QUESTION 0? ")
    key = [
        eb.ReferenceJudgment(c.case_id, False, f"answer-{i}", c.context_ids, dispute_all or i == 4)
        for i, c in enumerate(cases)
    ]
    arms = (
        eb.ArmConfig("baseline", "none", MODEL, source, "original"),
        eb.ArmConfig(
            "simple_repair",
            "retrieval",
            MODEL,
            source,
            "original" if same_retrieval else "expanded",
        ),
    )
    heldout = eb.EveCase("held-case", "held-family", "Unseen question?", ("held-evidence",))
    manifest = eb.freeze_manifest(
        benchmark_id="generated-source-map",
        evidence_tier="generated",
        development_cases=cases,
        development_key=key,
        heldout_cases=[heldout],
        heldout_exclusions=[],
        heldout_key=[
            eb.ReferenceJudgment(heldout.case_id, False, "secret-held", heldout.context_ids)
        ],
        arms=arms,
        rubric_version="r1",
        rubric_text=RUBRIC,
        alpha=0.1,
        materiality_min_errors=2,
        min_recurring_families=2,
        adjudicator_kind="generated_fixture",
    )
    args = dict(
        manifest=manifest,
        source_revision=source,
        served_revision=MODEL,
        rubric_digest=eb.digest(RUBRIC),
        development_cases=cases,
        development_key=key,
    )
    for arm, wrong in zip(arms, ({0, 1, 2}, {1, 2, 3}), strict=True):
        outputs = [
            asdict(
                eb.ArmOutput(
                    c.case_id,
                    k.answer,
                    ("unverified",) if i in wrong else c.context_ids,
                    False,
                    MODEL,
                    source,
                    arm.retrieval_settings_id,
                )
            )
            for i, (c, k) in enumerate(zip(cases, key, strict=True))
        ]
        path = tmp_path / (arm.arm_id + ".jsonl")
        write_rows(path, outputs)
        args["baseline_export" if arm.arm_id == "baseline" else "repair_export"] = path
    return args


def write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_measured_residual_is_replayable_order_independent_and_redacted(tmp_path: Path) -> None:
    args = fixture(tmp_path)
    result = measure_prepared_residual(**args)
    assert [
        result[k]
        for k in (
            "development_cases",
            "verified",
            "unresolved",
            "baseline_serious",
            "repair_serious",
            "fixes",
            "regressions",
            "residual_family_count",
        )
    ] == [5, 4, 1, 3, 3, 1, 1, 3]
    assert result["material_recurring_residual"] is True and result["evidence_tier"] == "generated"
    assert result["served_revision"] == MODEL and result["source_revision"] == SOURCE
    assert result["rubric_digest"] == eb.digest(RUBRIC)
    assert result["benchmark_manifest_digest"] == args["manifest"].manifest_digest
    assert result["arm_config_digests"] == {
        key: eb.digest(value) for key, value in args["manifest"].arms.items()
    }
    text = json.dumps(result)
    assert not any(
        token in text
        for token in ("dev-", "group-", "Question", "answer-", "secret-held", "unverified")
    )
    path = args["repair_export"]
    rows = read_rows(path)
    write_rows(path, list(reversed(rows)))
    assert measure_prepared_residual(**args) == result
    rows[2]["answer"] = "different generated wrong answer"
    write_rows(path, rows)
    swapped = measure_prepared_residual(**args)
    assert dict(swapped, residual_ref=result["residual_ref"]) == result
    assert swapped["residual_ref"] != result["residual_ref"]
    other = measure_prepared_residual(**fixture(tmp_path, source="d" * 64))
    assert other["residual_ref"] != result["residual_ref"]


def test_successful_repair_and_no_verified_evidence_have_distinct_results(tmp_path: Path) -> None:
    args = fixture(tmp_path)
    path = args["repair_export"]
    rows = read_rows(path)
    for row, case in zip(rows, args["development_cases"], strict=True):
        row["citations"] = case.context_ids
    write_rows(path, rows)
    result = measure_prepared_residual(**args)
    assert result["material_recurring_residual"] is False
    assert result["fixes"] == 3 and result["regressions"] == result["repair_serious"] == 0
    no_truth = measure_prepared_residual(**fixture(tmp_path, dispute_all=True))
    assert no_truth["verified"] == 0 and no_truth["material_recurring_residual"] is None


@pytest.mark.parametrize(
    "option,reason",
    [
        ("duplicate", "duplicate_development_input"),
        ("same_retrieval", "prepared_arm_attribution_indistinguishable"),
    ],
)
def test_ambiguous_source_cases_or_indistinguishable_arms_hold(
    tmp_path: Path, option: str, reason: str
) -> None:
    with pytest.raises(eb.BenchmarkError, match=reason):
        measure_prepared_residual(**fixture(tmp_path, **{option: True}))


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_revision", "e" * 64),
        ("served_revision", "c" * 40),
        ("rubric_digest", eb.digest("other")),
    ],
)
def test_foreign_source_model_or_rubric_holds(tmp_path: Path, field: str, value: str) -> None:
    args = fixture(tmp_path)
    args[field] = value
    with pytest.raises(eb.BenchmarkError, match="scan_scope_mismatch"):
        measure_prepared_residual(**args)


@pytest.mark.parametrize(
    "mistake,reason",
    [
        ("missing", "paired_development_output_missing"),
        ("blank", "paired_development_output_missing"),
        ("extra", "output_outside_development"),
        ("repeated", "duplicate_output"),
        ("swapped", "arm_attribution_mismatch"),
        ("foreign", "arm_attribution_mismatch"),
        ("inconsistent", "development_output_inconsistent"),
        ("reference", "export_row_shape_invalid"),
    ],
)
def test_misaligned_or_unmeasured_exports_hold(tmp_path: Path, mistake: str, reason: str) -> None:
    args = fixture(tmp_path)
    path = args["repair_export"]
    rows = read_rows(path)
    if mistake == "missing":
        rows.pop()
    elif mistake == "blank":
        rows[0]["answer"] = "   "
    elif mistake == "extra":
        rows.append(dict(rows[0], case_id="held-case"))
    elif mistake == "repeated":
        rows.append(rows[0])
    elif mistake == "swapped":
        rows = read_rows(args["baseline_export"])
    elif mistake == "foreign":
        rows[0]["source_snapshot_id"] = "f" * 64
    elif mistake == "inconsistent":
        rows[0]["abstained"] = True
    else:
        rows[0]["reference"] = "secret-held"
    write_rows(path, rows)
    with pytest.raises(eb.BenchmarkError, match=reason):
        measure_prepared_residual(**args)


def test_residual_below_frozen_recurrence_threshold_is_measured(tmp_path: Path) -> None:
    args = fixture(tmp_path)
    rows = read_rows(args["repair_export"])
    for row, case in zip(rows[1:], args["development_cases"][1:], strict=True):
        row["citations"] = case.context_ids
    rows[0]["citations"] = ["unverified"]
    write_rows(args["repair_export"], rows)
    result = measure_prepared_residual(**args)
    assert result["repair_serious"] == result["residual_family_count"] == 1
    assert result["material_recurring_residual"] is False


@pytest.mark.parametrize(
    "change,reason",
    [
        ("source_absent", "observed_scan_snapshot_required"),
        ("family_changed", "development_content_not_the_frozen_content"),
        ("judgment_changed", "development_key_not_the_frozen_key"),
        ("invalid_judgment", "development_reference_inconsistent"),
    ],
)
def test_current_admitted_source_and_frozen_judgments_are_required(
    tmp_path: Path, change: str, reason: str
) -> None:
    args = fixture(tmp_path)
    if change == "source_absent":
        args["source_revision"] = ""
    elif change == "family_changed":
        args["development_cases"][0] = replace(args["development_cases"][0], family_id="different")
    else:
        args["development_key"][0] = replace(
            args["development_key"][0], answer=None if change == "invalid_judgment" else "changed"
        )
    with pytest.raises(eb.BenchmarkError, match=reason):
        measure_prepared_residual(**args)
