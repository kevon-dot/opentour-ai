"""Generated local fixtures for the operator-observed evidence verifier."""

import hashlib
import importlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentour_cell.pilot import eve_task, eve_worker
from opentour_cell.pilot import signed_records as sr

# This worker-side fixture loads the CPU-safe training source and its generated capture input.
# The standalone training environment does not include the worker or its signature verifier.
ROOT = Path(__file__).resolve().parents[4]
with pytest.MonkeyPatch.context() as paths:
    paths.syspath_prepend(str(ROOT / "training" / "src"))
    paths.syspath_prepend(str(ROOT / "training" / "tests" / "evaluation"))
    eb = importlib.import_module("opentour_training.evaluation.eve_benchmark")
    live = importlib.import_module("opentour_training.evaluation.eve_public_residual")
    capture = importlib.import_module("opentour_training.training.eve_dev_capture")
    generated = importlib.import_module("test_eve_scan_capture")
INTAKE, MAXIMUM = generated.INTAKE, generated.MAXIMUM
inputs, inference, site = generated.inputs, generated.inference, generated.site


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def evidence(tmp_path, site, inference, monkeypatch):
    site.current.update(
        engagement_id=live.ENGAGEMENT,
        workspace="fixture-workspace",
        channel="fixture-channel",
        reviewer="owner",
        connection_revision="a" * 64,
    )
    site.grant["engagement"] = live.ENGAGEMENT
    for index, row in enumerate(site.rows):
        row["outcome_id"] = f"generated-correction-{index}"
    source, digest, weights, output = inputs(tmp_path, site)
    capture.capture(source, digest, weights, output)
    receipt = json.loads(output.read_bytes())
    request = json.loads(source.read_bytes())
    development = eve_worker._host_json(
        [
            {
                "case_ref": eve_worker._host_ref("case", row["case_id"]),
                "family_ref": eve_worker._host_ref("family", row["group_id"]),
                "messages": eve_worker._host_messages(
                    eve_task.EveCase(
                        row["case_id"],
                        row["group_id"],
                        row["features"]["question"],
                        (
                            eve_task.Passage(
                                row["features"]["passage_id"], row["features"]["evidence"]
                            ),
                        ),
                    )
                ),
                "answer": "yes",
            }
            for row in site.rows[1:]
        ]
    )
    protected = eve_worker._host_json(
        {
            "case_refs": [eve_worker._host_ref("case", "reserved")],
            "family_refs": [eve_worker._host_ref("family", "reserved-family")],
            "prompt_digests": ["3" * 64],
        }
    )
    approval = {
        **{
            k: site.current[k]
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
        },
        **request["scan"],
        **{k: request[k] for k in ("base_revision", "rubric_digest", "manifest_digest")},
        "profile_version": "1.0",
        "kind": live.KIND,
        "evidence_tier": live.EVIDENCE_TIER,
        "request_sha256": digest,
        "capture_digest": receipt["capture_digest"],
        "development_sha256": sha(development),
        "protected_sha256": sha(protected),
        "host_ref": "generated-host",
        "image_id": "sha256:" + "a" * 64,
        "witness_sha256": "b" * 64,
        "issued_at": "generated-time-checked-by-native-verifier",
        "not_after": "generated-time-checked-by-native-verifier",
        "reviews": [
            {
                "case_id": row["case_id"],
                "baseline": "serious_error",
                "simple_repair": "serious_error" if i else "correct_answer",
                "failure_family": "unsupported-citation" if i else None,
            }
            for i, row in enumerate(site.rows)
        ],
    }
    (site.service.directory / "pilot-issuer-registry.json").write_bytes(
        eb.canonical({"payload": {"registry_id": live.REGISTRY_ID}})
    )
    (site.service.directory / "pilot-issuer-registry.json").chmod(0o600)

    # These fixture callbacks represent installed authority and host-origin readback.
    # They are not provider receipts or permission to perform billable work.
    def verified(raw, purpose):
        if raw != b"generated-signed-operator-approval" or purpose != sr.GRANT_PURPOSE:
            raise ValueError("scope refused")
        return deepcopy(approval)

    monkeypatch.setattr(sr, "PilotVerifier", lambda _: SimpleNamespace(verify=verified))
    args = {
        "service": site.service,
        "actor": "owner",
        "intake_revision": INTAKE,
        "manifest": site.manifest,
        "judgments": site.key,
        "max_new_tokens": MAXIMUM,
        "receipt": receipt,
        "approval": b"generated-signed-operator-approval",
        "development": development,
        "protected": protected,
        "verify_capture_origin": lambda origin: origin.host_ref == "generated-host",
        "verify_protected_membership": lambda binding: (
            binding
            == live.ProtectedMembershipOrigin(
                site.manifest.manifest_digest,
                site.manifest.body["heldout"]["content_digest"],
                sha(protected),
            )
        ),
    }
    return SimpleNamespace(
        args=args,
        approval=approval,
        site=site,
    )


def test_exact_training_projection(evidence):
    result = live.verify_public_residual(**evidence.args)
    assert result.evidence_tier == live.EVIDENCE_TIER
    assert (result.verified, result.residual_roots, result.fixes, result.regressions) == (
        3,
        2,
        1,
        0,
    )
    assert result.generation == 1 and result.intake_revision == INTAKE
    assert result.development_sha256 == sha(evidence.args["development"])
    assert result.protected_sha256 == sha(evidence.args["protected"])
    assert result.correction_lineage_sha256 == sha(
        eb.canonical(
            [
                ["dev-1", "family-1", "generated-correction-1"],
                ["dev-2", "family-2", "generated-correction-2"],
            ]
        )
    )
    assert result == live.verify_public_residual(**evidence.args)


@pytest.mark.parametrize("key", ("evidence_tier", "actor", "generation", "receipt", "origin"))
def test_refuses_generated_foreign_tampered_and_unobserved_inputs(evidence, key):
    if key == "evidence_tier":
        evidence.approval[key] = "generated"
    elif key == "actor":
        evidence.args[key] = "other-owner"
    elif key == "generation":
        evidence.site.watch[key] += 1
    elif key == "receipt":
        evidence.args[key] = {"evidence_tier": "generated", "material_recurring_residual": True}
    else:
        evidence.args["verify_capture_origin"] = lambda _: False
    with pytest.raises((eb.BenchmarkError, ValueError)):
        live.verify_public_residual(**evidence.args)


def test_rechecks_current_scan_after_observation(evidence):
    def stale(_):
        evidence.site.watch["generation"] += 1
        return True

    with pytest.raises(eb.BenchmarkError, match="public_training_scan_changed"):
        live.verify_public_residual(**(evidence.args | {"verify_capture_origin": stale}))


def test_holds_on_unavailable_origin_and_ambiguous_generation(evidence):
    def unavailable(_):
        raise OSError("generated private controller diagnostic")

    with pytest.raises(eb.BenchmarkError, match="observed_capture_required"):
        live.verify_public_residual(**(evidence.args | {"verify_capture_origin": unavailable}))
    evidence.approval["generation"] = True
    with pytest.raises(eb.BenchmarkError, match="operator_approval_scope_mismatch"):
        live.verify_public_residual(**evidence.args)


def test_refuses_unsupported_grade_and_single_root(evidence):
    evidence.approval["reviews"][1].update(simple_repair="correct_answer", failure_family=None)
    with pytest.raises(eb.BenchmarkError, match="unsupported_operator_grade"):
        live.verify_public_residual(**evidence.args)
    evidence.approval["reviews"][1].update(simple_repair="unresolved", failure_family=None)
    with pytest.raises(eb.BenchmarkError, match="no_single_verified_recurring_residual"):
        live.verify_public_residual(**evidence.args)


def test_refuses_swapped_fit_rows_and_protected_prompt_overlap(evidence):
    original = evidence.args["development"]
    swapped = json.loads(original)
    swapped[0]["answer"] = "foreign-answer"
    evidence.args["development"] = eve_worker._host_json(swapped)
    evidence.approval["development_sha256"] = sha(evidence.args["development"])
    with pytest.raises(eb.BenchmarkError, match="exact_fit_input_lineage_mismatch"):
        live.verify_public_residual(**evidence.args)
    evidence.args["development"] = original
    evidence.approval["development_sha256"] = sha(original)
    membership = json.loads(evidence.args["protected"])
    membership["prompt_digests"] = [sha(eve_worker._host_json(swapped[0]["messages"]))]
    evidence.args["protected"] = eve_worker._host_json(membership)
    evidence.approval["protected_sha256"] = sha(evidence.args["protected"])
    with pytest.raises(eb.BenchmarkError, match="protected_prompt_overlap"):
        live.verify_public_residual(**evidence.args)


def test_signed_semantic_adjudication_accepts_equivalent_value():
    ref = eb.ReferenceJudgment("case", False, "eight days", ("passage",))
    out = eb.ArmOutput("case", "Every eight days", ("passage",), False, "base", "source", "same")
    assert eb.grade(ref, out) == "serious_error"
    assert live._reviewed_grade(ref, out, "correct_answer") == "correct_answer"


def test_refuses_unsealed_correction_lineage(evidence):
    del evidence.site.rows[1]["outcome_id"]
    with pytest.raises(eb.BenchmarkError, match="sealed_correction_required"):
        live.verify_public_residual(**evidence.args)


def test_refuses_noncanonical_protected_fingerprint_payload(evidence):
    protected = evidence.args["protected"].replace(
        b'"prompt_digests":',
        b'"prompt_digests":["generated-protected-text"],"prompt_digests":',
    )
    evidence.args["protected"] = protected
    evidence.approval["protected_sha256"] = sha(protected)
    with pytest.raises(eb.BenchmarkError, match="protected_membership_mismatch"):
        live.verify_public_residual(**evidence.args)


def test_protected_membership_requires_trusted_frozen_derivation(evidence):
    membership = json.loads(evidence.args["protected"])
    membership["prompt_digests"] = ["4" * 64]
    evidence.args["protected"] = eve_worker._host_json(membership)
    evidence.approval["protected_sha256"] = sha(evidence.args["protected"])
    with pytest.raises(eb.BenchmarkError, match="frozen_protected_membership_required"):
        live.verify_public_residual(**evidence.args)


def draft_arguments(args):
    return {key: value for key, value in args.items() if not key.startswith("verify_")}


def test_preparation_returns_only_the_exact_unsigned_evaluation_revision(evidence):
    draft = live.prepare_evaluation_revision(**draft_arguments(evidence.args))
    verified = live.verify_public_residual(**evidence.args)
    assert isinstance(draft, str) and draft == verified.evaluation_revision
    assert draft == sha(eb.canonical([evidence.approval, verified.correction_lineage_sha256]))

    evidence.args["verify_capture_origin"] = lambda _: False
    with pytest.raises(eb.BenchmarkError, match="observed_capture_required"):
        live.verify_public_residual(**evidence.args)
    assert live.prepare_evaluation_revision(**draft_arguments(evidence.args)) == draft


@pytest.mark.parametrize("changed", ("watch", "correction", "capture"))
def test_preparation_holds_on_stale_or_unsealed_evidence(evidence, changed):
    if changed == "watch":
        evidence.site.watch["generation"] += 1
    elif changed == "correction":
        del evidence.site.rows[1]["outcome_id"]
    else:
        evidence.args["receipt"]["events"][0]["raw_response"] += "tampered"
    with pytest.raises((eb.BenchmarkError, ValueError)):
        live.prepare_evaluation_revision(**draft_arguments(evidence.args))
