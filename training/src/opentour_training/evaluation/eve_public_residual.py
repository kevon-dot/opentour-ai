"""Verify operator-observed pre-fit evidence for the isolated public training rehearsal."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_capture_contract as capture
from opentour_training.evaluation import eve_scan_capture as scan
from opentour_training.training import eve_model_pin as eve

ENGAGEMENT = "public-eve-rehearsal"
REGISTRY_ID = "public-eve-rehearsal-training-issuers"
KIND = "eve_public_prefit_residual"
EVIDENCE_TIER = "operator_observed"
_HEX = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
_OUTCOMES = frozenset(
    {"correct_answer", "correct_abstention", "serious_error", "inappropriate_refusal", "unresolved"}
)


@dataclass(frozen=True)
class CaptureOrigin:
    """Exact isolated capture whose observed origin the installed verifier must check."""

    host_ref: str
    image_id: str
    witness_sha256: str
    request_sha256: str
    capture_digest: str
    model_revision: str


@dataclass(frozen=True)
class ProtectedMembershipOrigin:
    """Exact frozen held-out membership whose collector the installer must verify."""

    manifest_digest: str
    heldout_content_digest: str
    protected_sha256: str


@dataclass(frozen=True)
class PublicResidual:
    """Verified current residual and exact input commitments for reservation composition."""

    evaluation_revision: str
    source_revision: str
    intake_revision: str
    authority_revision: str
    connection_revision: str
    generation: int
    manifest_digest: str
    approval_sha256: str
    development_sha256: str
    protected_sha256: str
    correction_lineage_sha256: str
    origin: CaptureOrigin
    verified: int
    residual_rows: int
    residual_roots: int
    fixes: int
    regressions: int
    evidence_tier: str = EVIDENCE_TIER


def _need(ok: object, reason: str) -> None:
    if not ok:
        raise eb.BenchmarkError(reason)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _text(value: Any, shape: re.Pattern[str], reason: str) -> str:
    if not isinstance(value, str) or not shape.fullmatch(value):
        raise eb.BenchmarkError(reason)
    return value


def _reviewed_grade(ref: eb.ReferenceJudgment, output: eb.ArmOutput, grade: Any) -> str:
    approved = _text(grade, _REF, "invalid_operator_grade")
    _need(approved in _OUTCOMES, "invalid_operator_grade")
    literal = eb.grade(ref, output)
    # Literal mismatch alone is not evidence of a serious error. The authenticated
    # operator adjudicates semantic equivalence or leaves the case unresolved.
    semantic = (
        not ref.disputed
        and not ref.should_abstain
        and not output.abstained
        and output.answer != ref.answer
        and bool(output.citations)
        and set(output.citations) <= set(ref.supporting_citations)
    )
    _need(
        approved == literal
        or approved == "unresolved"
        or semantic
        and approved in {"correct_answer", "serious_error"},
        "unsupported_operator_grade",
    )
    return approved


def _reviewed_residual(
    reviews: Any,
    refs: Sequence[eb.ReferenceJudgment],
    runs: dict[str, eb.ArmRun],
    cases: list[dict[str, Any]],
    manifest: eb.FrozenManifest,
) -> tuple[set[str], int, int, int, int]:
    by_id = {item["case_id"]: item for item in cases}
    by_ref = {ref.case_id: ref for ref in refs}
    _need(
        len(by_ref) == len(refs)
        and set(by_id) == set(by_ref)
        and eb.reference_key_digest(refs) == manifest.body["development"]["key_digest"]
        and all(r.disputed or r.should_abstain == (r.answer is None) for r in refs),
        "operator_reference_key_not_frozen",
    )
    outputs = {arm: {output.case_id: output for output in run.outputs} for arm, run in runs.items()}
    _need(isinstance(reviews, list) and len(reviews) == len(by_id), "incomplete_operator_review")
    seen: set[str] = set()
    families: dict[str, set[str]] = {}
    roots: dict[str, set[str]] = {}
    verified = fixes = regressions = 0
    correct = {"correct_answer", "correct_abstention"}
    for row in reviews:
        _need(
            isinstance(row, dict)
            and set(row) == {"case_id", "baseline", "simple_repair", "failure_family"},
            "invalid_operator_review",
        )
        cid = _text(row["case_id"], _REF, "invalid_operator_case")
        _need(cid in by_id and cid not in seen, "invalid_operator_case")
        seen.add(cid)
        reference = by_ref[cid]
        baseline, repair = (
            _reviewed_grade(reference, outputs[arm][cid], row[arm])
            for arm in (capture.BASELINE, capture.REPAIR)
        )
        if "unresolved" not in (baseline, repair):
            verified += 1
            fixes += int(baseline not in correct and repair in correct)
            regressions += int(baseline in correct and repair not in correct)
        if baseline == repair == "serious_error":
            family = _text(row["failure_family"], _REF, "unreviewed_residual_family")
            families.setdefault(family, set()).add(cid)
            roots.setdefault(family, set()).add(by_id[cid]["family_id"])
        else:
            _need(row["failure_family"] is None, "unreviewed_residual_family")
    limits = manifest.body["thresholds"]
    eligible = [
        family
        for family, members in families.items()
        if len(members) >= limits["materiality_min_errors"]
        and len(roots[family]) >= max(2, limits["min_recurring_families"])
    ]
    _need(len(eligible) == 1, "no_single_verified_recurring_residual")
    family = eligible[0]
    return families[family], len(roots[family]), verified, fixes, regressions


def _fit_development_rows(
    residual: set[str], cases: list[dict[str, Any]], refs: Sequence[eb.ReferenceJudgment]
) -> list[dict[str, Any]]:
    task = importlib.import_module("opentour_cell.pilot.eve_task")
    key = {ref.case_id: ref for ref in refs}
    expected = []
    for row in sorted(cases, key=lambda item: item["case_id"]):
        cid, family = row["case_id"], row["family_id"]
        if cid not in residual:
            continue
        ref = key[cid]
        _need(
            not ref.disputed and isinstance(ref.answer, str) and ref.answer.strip(),
            "residual_has_no_authorized_completion",
        )
        case = task.EveCase(
            cid,
            family,
            row["question"],
            tuple(task.Passage(item["id"], item["text"]) for item in row["passages"]),
        )
        expected.append(
            {
                "case_ref": task.host_fit_ref("case", cid),
                "family_ref": task.host_fit_ref("family", family),
                "messages": task.host_fit_messages(case),
                "answer": ref.answer,
            }
        )
    return expected


def _check_fit_inputs(
    development: bytes,
    protected: bytes,
    residual: set[str],
    cases: list[dict[str, Any]],
    refs: Sequence[eb.ReferenceJudgment],
    manifest: eb.FrozenManifest,
) -> None:
    task = importlib.import_module("opentour_cell.pilot.eve_task")
    expected = _fit_development_rows(residual, cases, refs)
    _need(development == task.host_fit_json(expected), "exact_fit_input_lineage_mismatch")
    membership = json.loads(protected)
    _need(
        isinstance(membership, dict)
        and set(membership) == {"case_refs", "family_refs", "prompt_digests"}
        and all(isinstance(value, list) for value in membership.values())
        and protected == task.host_fit_json(membership),
        "protected_membership_mismatch",
    )
    for name, kind in (("case", "case_ids"), ("family", "family_ids")):
        actual = membership[f"{name}_refs"]
        required = {task.host_fit_ref(name, value) for value in manifest.body["heldout"][kind]}
        _need(
            len(actual) == len(required)
            and all(isinstance(value, str) for value in actual)
            and set(actual) == required,
            "protected_membership_mismatch",
        )
    prompts = membership["prompt_digests"]
    _need(
        len(prompts) == len(manifest.body["heldout"]["case_ids"])
        and all(isinstance(value, str) and _HEX.fullmatch(value) for value in prompts)
        and not set(prompts) & {_sha(task.host_fit_json(item["messages"])) for item in expected},
        "protected_prompt_overlap",
    )


def _correction_lineage(store: Any, intake_revision: str, residual: set[str]) -> str:
    source = importlib.import_module("opentour_cell.pilot.source_intake")
    rows = source.development_rows(store, intake_revision)
    lineage = sorted(
        [
            row["case_id"],
            row["group_id"],
            _text(row.get("outcome_id"), _REF, "sealed_correction_required"),
        ]
        for row in rows
        if row["case_id"] in residual
    )
    _need(
        len(lineage) == len(residual)
        and {row[0] for row in lineage} == residual
        and len({row[2] for row in lineage}) == len(lineage),
        "sealed_correction_required",
    )
    return _sha(eb.canonical(lineage))


def evaluation_revision(operator: dict[str, object], correction_lineage_sha256: str) -> str:
    """Derive the revision from the already authenticated review and sealed lineage."""
    return _sha(eb.canonical([operator, correction_lineage_sha256]))


def _resolve_public_residual(
    service: Any,
    actor: str,
    intake_revision: str,
    manifest: eb.FrozenManifest,
    judgments: Sequence[eb.ReferenceJudgment],
    max_new_tokens: int,
    receipt: dict[str, Any],
    approval: bytes,
    development: bytes,
    protected: bytes,
    *,
    check_custody: Callable[[CaptureOrigin, ProtectedMembershipOrigin], None] | None,
) -> PublicResidual | str:
    sr = importlib.import_module("opentour_cell.pilot.signed_records")
    bundle = importlib.import_module("opentour_cell.pilot.repair_bundle")
    registry = bundle._read(service.directory / "pilot-issuer-registry.json", sr.MAX_CONFIG_BYTES)
    operator = sr.PilotVerifier(registry).verify(approval, sr.GRANT_PURPOSE)
    _need(
        sr.strict_json(registry)["payload"]["registry_id"] == REGISTRY_ID,
        "public_training_registry_required",
    )
    capture_binding, cases = scan._admitted_cases(service, actor, intake_revision)
    request = scan._prepare(manifest, capture_binding, cases, max_new_tokens)
    runs = scan.captured_exports(request, receipt)
    request_sha = _sha(scan.request_bytes(request))
    development_sha, protected_sha = _sha(development), _sha(protected)
    with service.current(actor, write=False) as current:
        scope = {
            k: current[k]
            for k in (
                "tenant",
                "engagement_id",
                "workspace",
                "channel",
                "reviewer",
                "workflow",
                "mandate_id",
                "connection_revision",
            )
        }
        _need(
            scope["engagement_id"] == ENGAGEMENT and scope["reviewer"] == actor,
            "public_training_engagement_required",
        )
    fixed = {
        **scope,
        **capture_binding,
        "profile_version": "1.0",
        "kind": KIND,
        "evidence_tier": EVIDENCE_TIER,
        "base_revision": eve.BASE_REVISION,
        "manifest_digest": manifest.manifest_digest,
        "rubric_digest": request["rubric_digest"],
        "request_sha256": request_sha,
        "capture_digest": receipt["capture_digest"],
        "development_sha256": development_sha,
        "protected_sha256": protected_sha,
    }
    _need(
        set(operator)
        == set(fixed)
        | {"issued_at", "not_after", "host_ref", "image_id", "witness_sha256", "reviews"}
        and type(operator["generation"]) is int
        and all(operator[key] == value for key, value in fixed.items()),
        "operator_approval_scope_mismatch",
    )
    origin = CaptureOrigin(
        host_ref=_text(operator["host_ref"], _REF, "invalid_capture_host"),
        image_id=_text(operator["image_id"], eb.DIGEST_SHAPE, "invalid_capture_image"),
        witness_sha256=_text(operator["witness_sha256"], _HEX, "invalid_capture_witness"),
        request_sha256=request_sha,
        capture_digest=receipt["capture_digest"],
        model_revision=eve.BASE_REVISION,
    )
    residual, roots, verified, fixes, regressions = _reviewed_residual(
        operator["reviews"], judgments, runs, cases, manifest
    )
    _check_fit_inputs(development, protected, residual, cases, judgments, manifest)
    membership_origin = ProtectedMembershipOrigin(
        manifest_digest=manifest.manifest_digest,
        heldout_content_digest=manifest.body["heldout"]["content_digest"],
        protected_sha256=protected_sha,
    )
    if check_custody is not None:
        check_custody(origin, membership_origin)
    with scan.current_capture_binding(service, actor, intake_revision) as (live_binding, store):
        _need(capture_binding == live_binding, "public_training_scan_changed")
    lineage = _correction_lineage(store, intake_revision, residual)
    with scan.current_capture_binding(service, actor, intake_revision) as (live_binding, _):
        _need(capture_binding == live_binding, "public_training_scan_changed")
    revision = evaluation_revision(operator, lineage)
    if check_custody is None:
        return revision
    return PublicResidual(
        evaluation_revision=revision,
        source_revision=capture_binding["source_revision"],
        intake_revision=intake_revision,
        authority_revision=capture_binding["authority_revision"],
        connection_revision=scope["connection_revision"],
        generation=capture_binding["generation"],
        manifest_digest=manifest.manifest_digest,
        approval_sha256=_sha(approval),
        development_sha256=development_sha,
        protected_sha256=protected_sha,
        correction_lineage_sha256=lineage,
        origin=origin,
        verified=verified,
        residual_rows=len(residual),
        residual_roots=roots,
        fixes=fixes,
        regressions=regressions,
    )


def prepare_evaluation_revision(
    service: Any,
    actor: str,
    intake_revision: str,
    manifest: eb.FrozenManifest,
    judgments: Sequence[eb.ReferenceJudgment],
    max_new_tokens: int,
    receipt: dict[str, Any],
    approval: bytes,
    development: bytes,
    protected: bytes,
) -> str:
    """Project the unsigned draft revision without reserving or establishing custody."""
    revision = _resolve_public_residual(
        service,
        actor,
        intake_revision,
        manifest,
        judgments,
        max_new_tokens,
        receipt,
        approval,
        development,
        protected,
        check_custody=None,
    )
    assert isinstance(revision, str)
    return revision


def verify_public_residual(
    service: Any,
    actor: str,
    intake_revision: str,
    manifest: eb.FrozenManifest,
    judgments: Sequence[eb.ReferenceJudgment],
    max_new_tokens: int,
    receipt: dict[str, Any],
    approval: bytes,
    development: bytes,
    protected: bytes,
    *,
    verify_capture_origin: Callable[[CaptureOrigin], bool],
    verify_protected_membership: Callable[[ProtectedMembershipOrigin], bool],
) -> PublicResidual:
    """Verify the operator review, actual capture origin and frozen membership custody."""

    def check_custody(origin: CaptureOrigin, membership: ProtectedMembershipOrigin) -> None:
        try:
            witnessed = verify_capture_origin(origin)
        except (OSError, ValueError, RuntimeError):
            raise eb.BenchmarkError("observed_capture_required") from None
        _need(witnessed is True, "observed_capture_required")
        try:
            verified = verify_protected_membership(membership)
        except (OSError, ValueError, RuntimeError):
            raise eb.BenchmarkError("frozen_protected_membership_required") from None
        _need(verified is True, "frozen_protected_membership_required")

    result = _resolve_public_residual(
        service,
        actor,
        intake_revision,
        manifest,
        judgments,
        max_new_tokens,
        receipt,
        approval,
        development,
        protected,
        check_custody=check_custody,
    )
    assert isinstance(result, PublicResidual)
    return result
