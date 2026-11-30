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


@pytest.fixture
def fit_staging(evidence, tmp_path, monkeypatch):
    from contextlib import nullcontext
    from dataclasses import asdict

    from opentour_cell.pilot import eve_fit_inputs_entry as entry
    from opentour_cell.pilot import eve_reservation_entry as reservation

    owner = evidence.site.service.directory.resolve()
    handoff = owner.parent / (owner.name + "-proofs")
    handoff.mkdir(mode=0o700)
    owner.chmod(0o700)
    scope = evidence.site.current
    scope.update(mandate_id=entry.eve_authority.PUBLIC_EVE_MANDATE, can_control=True)

    def source_guard(directory, tenant, workflow, *, connection_revision):
        assert (directory, tenant, workflow, connection_revision) == (
            owner,
            scope["tenant"],
            scope["workflow"],
            scope["connection_revision"],
        )
        return nullcontext()

    def training_consent(directory, tenant, mandate, revision, *, deadline):
        assert (directory, tenant, mandate, revision) == (
            owner,
            scope["tenant"],
            scope["mandate_id"],
            INTAKE,
        )
        assert type(deadline) is int
        return {"workflow": scope["workflow"]}

    monkeypatch.setattr(
        sr, "_load_root_pin", lambda: (SimpleNamespace(registry_id=live.REGISTRY_ID), None)
    )
    monkeypatch.setattr(entry.live_authority, "public_eve_source_guard", source_guard)
    monkeypatch.setattr(entry.eve_authority, "check_public_training_intake", training_consent)
    evidence.site.intake._delegated_run = lambda *_: (
        SimpleNamespace(
            guard_evaluation_source=lambda *_args, **_kwargs: nullcontext(
                {"source_revision": generated.SOURCE}
            )
        ),
        {"run_id": "run", "delegate": "delegate"},
    )
    protected_rows = [
        {
            "case_id": "reserved",
            "group_id": "reserved-family",
            "features": {
                "question": "unseen-sentinel",
                "evidence": "generated-protected-passage ñ",
                "passage_id": "reserved-passage",
            },
        }
    ]

    def protected_inputs(_store, revision, *, include_groups):
        assert revision == INTAKE and include_groups is True
        return protected_rows

    # Read from the trusted native projection only. No access to an evaluator outcome file.
    evidence.site.intake.protected_inputs = protected_inputs

    def service(directory, organization, workspace, channel, *, existing_only):
        assert (directory, organization, workspace, channel, existing_only) == (
            owner,
            scope["tenant"],
            scope["workspace"],
            scope["channel"],
            True,
        )
        return evidence.site.service

    monkeypatch.setattr(entry, "EveScanService", service)

    def publish(name, wire):
        path = handoff / name
        path.write_bytes(wire)
        path.chmod(0o600)
        return path

    request = live.scan.prepare_current_scan(
        evidence.site.service, "owner", INTAKE, evidence.site.manifest, MAXIMUM
    )
    request_wire = live.scan.request_bytes(request)
    # The native mandate claim changed from the generic generated template. The request itself
    # binds the watcher source, intake and authority revisions, so its pinned capture remains exact.
    assert sha(request_wire) == evidence.approval["request_sha256"]
    review = {
        "request_sha256": sha(request_wire),
        "capture_digest": evidence.args["receipt"]["capture_digest"],
        "reviews": deepcopy(evidence.approval["reviews"]),
    }
    publish("manifest.json", eb.canonical(eb.manifest_to_json(evidence.site.manifest)))
    publish("request.json", request_wire)
    publish("capture.json", eb.canonical(evidence.args["receipt"]))
    publish("development-judgments.json", eb.canonical([asdict(ref) for ref in evidence.site.key]))
    publish("operator-review-draft.json", eb.canonical(review))
    argv = [
        "--directory",
        str(owner),
        "--handoff-dir",
        str(handoff),
        "--organization",
        scope["tenant"],
        "--workspace",
        scope["workspace"],
        "--channel",
        scope["channel"],
        "--owner",
        "owner",
        "--intake-revision",
        INTAKE,
        "--manifest-digest",
        evidence.site.manifest.manifest_digest,
        "--max-new-tokens",
        str(MAXIMUM),
    ]
    return SimpleNamespace(
        entry=entry,
        reservation=reservation,
        argv=argv,
        publish=publish,
        review=review,
        output=owner / entry.HOST_INPUTS,
        handoff=handoff,
        protected_rows=protected_rows,
        evidence=evidence,
        scope=scope,
    )


def test_stages_only_exact_residual_and_protected_fingerprints(fit_staging, capsys):
    staged = fit_staging
    assert staged.entry.main(staged.argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert set(result) == {"state", "development_rows", "development_sha256", "protected_sha256"}
    assert result["state"] == "staged" and result["development_rows"] == 2
    development = (staged.output / f"{result['development_sha256']}.json").read_bytes()
    protected = (staged.output / f"{result['protected_sha256']}.json").read_bytes()
    assert development == staged.evidence.args["development"]
    assert result["development_sha256"] == sha(development)
    assert result["protected_sha256"] == sha(protected)
    heldout = eve_task.EveCase(
        "reserved",
        "reserved-family",
        "unseen-sentinel",
        (eve_task.Passage("reserved-passage", "generated-protected-passage ñ"),),
    )
    assert json.loads(protected) == {
        "case_refs": [eve_task.host_fit_ref("case", heldout.case_id)],
        "family_refs": [eve_task.host_fit_ref("family", heldout.family_id)],
        "prompt_digests": [sha(eve_task.host_fit_json(eve_task.host_fit_messages(heldout)))],
    }
    assert b"hidden-answer" not in protected + development
    assert b"unseen-sentinel" not in protected + development
    assert b"generated-protected-passage" not in protected + development
    staged.reservation._checked_inputs(staged.output.parent, result | {"max_rows": 2}, 3)
    assert staged.output.stat().st_mode & 0o777 == 0o700
    before = {file.name: file.stat().st_ino for file in staged.output.iterdir()}
    assert len(before) == 2
    assert all(file.stat().st_mode & 0o777 == 0o600 for file in staged.output.iterdir())
    assert staged.entry.main(staged.argv) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert {file.name: file.stat().st_ino for file in staged.output.iterdir()} == before
    assert not (staged.handoff / "eve-public-operator-review.json").exists()
    denied = staged.evidence.args | {
        "approval": eb.canonical(staged.review),
        "development": development,
        "protected": protected,
    }
    with pytest.raises(ValueError, match="scope refused"):
        live.verify_public_residual(**denied)
    staged.evidence.approval["mandate_id"] = staged.scope["mandate_id"]
    staged.evidence.approval["protected_sha256"] = sha(protected)
    denied["approval"] = staged.evidence.args["approval"]
    with pytest.raises(eb.BenchmarkError, match="frozen_protected_membership_required"):
        live.verify_public_residual(**denied)


@pytest.mark.parametrize(
    "fault",
    (
        "review-binding",
        "weak-residual",
        "capture",
        "request",
        "watch",
        "watch-during-projection",
        "consent",
        "lease",
        "wrong-root",
        "protected-lineage",
        "protected-family",
        "no-correction",
        "foreign-directory",
    ),
)
def test_holds_staging_on_changed_or_unauthorized_inputs(fit_staging, capsys, fault, monkeypatch):
    staged = fit_staging

    def rejected(*_args, **_kwargs):
        raise ValueError("private generated diagnostic")

    if fault == "review-binding":
        staged.review["capture_digest"] = "1" * 64
        staged.publish("operator-review-draft.json", eb.canonical(staged.review))
    elif fault == "weak-residual":
        staged.review["reviews"][1].update(simple_repair="unresolved", failure_family=None)
        staged.publish("operator-review-draft.json", eb.canonical(staged.review))
    elif fault == "capture":
        capture_receipt = staged.evidence.args["receipt"]
        capture_receipt["events"][0]["raw_response"] += "tampered"
        staged.publish("capture.json", eb.canonical(capture_receipt))
    elif fault == "request":
        path = staged.handoff / "request.json"
        staged.publish("request.json", path.read_bytes() + b" ")
    elif fault == "watch":
        staged.evidence.site.watch["generation"] += 1
    elif fault == "watch-during-projection":
        read_protected = staged.evidence.site.intake.protected_inputs

        def superseded(*args, **kwargs):
            rows = read_protected(*args, **kwargs)
            staged.evidence.site.watch["generation"] += 1
            return rows

        staged.evidence.site.intake.protected_inputs = superseded
    elif fault == "consent":
        monkeypatch.setattr(staged.entry.eve_authority, "check_public_training_intake", rejected)
    elif fault == "lease":
        monkeypatch.setattr(staged.entry.live_authority, "public_eve_source_guard", rejected)
    elif fault == "wrong-root":
        monkeypatch.setattr(
            sr, "_load_root_pin", lambda: (SimpleNamespace(registry_id="other"), None)
        )
    elif fault == "protected-lineage":
        staged.protected_rows[0]["features"]["passage_id"] = "other-passage"
    elif fault == "protected-family":
        staged.protected_rows[0]["group_id"] = "family-1"
    elif fault == "no-correction":
        del staged.evidence.site.rows[1]["outcome_id"]
    else:
        staged.handoff.chmod(0o755)
    assert staged.entry.main(staged.argv) == 2
    assert json.loads(capsys.readouterr().out) == {"state": "held"}
    assert not staged.output.exists()


def test_staging_refuses_to_replace_digest_artifact(fit_staging, capsys):
    staged = fit_staging
    staged.output.mkdir(mode=0o700)
    path = staged.output / f"{sha(staged.evidence.args['development'])}.json"
    original = b"generated wrong bytes"
    path.write_bytes(original)
    path.chmod(0o600)
    assert staged.entry.main(staged.argv) == 2
    assert json.loads(capsys.readouterr().out) == {"state": "held"}
    assert path.read_bytes() == original
    assert list(staged.output.iterdir()) == [path]
