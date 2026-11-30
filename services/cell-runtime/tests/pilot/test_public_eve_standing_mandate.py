"""Generated-key tests of the installed paid public EVE enrollment entry."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from opentour_cell.pilot import eve_authority
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import learning_mandate as lm
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot.mandate_fit_ledger import MandateFitLedger
from opentour_cell.pilot.training import LocalTrainingStore
from test_signed_records import Signer, kit, sign, stamp  # noqa: F401

ORG = "generated-public-installation"
OWNER = "U000OWNER"
WORKER = "generated-worker"
TRAINER = "generated-trainer"


def private(path: Path, data: bytes) -> None:
    path.write_bytes(data)
    path.chmod(0o600)


def entry(directory: Path, *, owner: str = OWNER, engagement: str = lm.PUBLIC_EVE_ENGAGEMENT):
    return lm.main(
        [
            "enroll-public-eve",
            "--directory",
            str(directory),
            "--organization",
            ORG,
            "--engagement",
            engagement,
            "--owner",
            owner,
        ]
    )


def scope():
    return {
        "mandate_id": lm.PUBLIC_EVE_MANDATE,
        "owner_id": OWNER,
        "reviewer": OWNER,
        "delegate": WORKER,
        "trainer": TRAINER,
        "payer": "generated-payer",
        "workflow": "generated-earth-observation",
        "trace_source": "generated-public-traces",
        "correction_source": "generated-public-corrections",
        "field": "route",
        "fields": ["question"],
        "connectors": ["generated-connector"],
        "labels": ["no", "yes"],
        "permitted_error_pairs": [["no", "yes"]],
        "agreement_revision": "4" * 64,
        "audience": OWNER,
        "destination": OWNER,
        "mode": "autonomous",
        "profile": lm.PUBLIC_EVE_PROFILE,
        "uses": ["evaluate", "inspect", "train"],
        "expires_at": int(time.time()) + 600,
        "max_runs": 2,
        "max_fits": 1,
        "max_total_seconds": 14400,
        "max_seconds_per_fit": 14400,
        "max_rows_per_run": 12,
        "max_total_rows": 24,
        "max_cost_cents": 1000,
    }


def request(spec, **changes):
    return {
        "workflow": spec["workflow"],
        "trace_source": spec["trace_source"],
        "correction_source": spec["correction_source"],
        "field": spec["field"],
        "fields": spec["fields"],
        "connector": spec["connectors"][0],
        "rows": 12,
        "source_revision": "1" * 64,
        "trace_sha256": "2" * 64,
        "correction_sha256": "3" * 64,
    } | changes


@pytest.fixture
def standing(kit):  # noqa: F811
    kit.pin(registry_id=lm.PUBLIC_EVE_REGISTRY)
    registry = kit.registry(
        keys=[kit.operator.entry()],
        registry_id=lm.PUBLIC_EVE_REGISTRY,
        issued_at=stamp(-120),
    )
    sr.PilotVerifier(registry).pin_customer_anchor(
        kit.enrolment(engagement_id=lm.PUBLIC_EVE_ENGAGEMENT)
    )
    directory = kit.worker.resolve()
    private(directory / "pilot-issuer-registry.json", registry)
    body = {
        "profile_version": "1.0",
        "kind": "eve_public_training_standing_mandate",
        "tenant": ORG,
        "engagement_id": lm.PUBLIC_EVE_ENGAGEMENT,
        "issued_at": stamp(-30),
        "not_after": stamp(900),
        "currency": "USD",
        "model_route": "local_open_weight",
        "model_revision": lm.PUBLIC_EVE_REVISION,
        "mandate": scope(),
    }
    return directory, body, kit


def write_standing(standing, *signers, body=None):
    directory, initial, keys = standing
    data = sign(
        initial if body is None else body,
        sr.SPEND_MANDATE_PURPOSE,
        *(signers or (keys.customer, keys.operator)),
    )
    private(directory / lm.PUBLIC_EVE_STANDING_FILE, data)


def test_normal_entry_seeds_only_paid_rehearsal_preserves_authority_after_restart(standing, capsys):
    directory, body, _ = standing
    write_standing(standing)
    assert entry(directory) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["engagement"] == lm.PUBLIC_EVE_ENGAGEMENT
    assert receipt["scope"] == body["mandate"]
    store = LocalTrainingStore(directory / "training.sqlite3", ORG, existing_only=True)
    assert store.engagement_id == lm.PUBLIC_EVE_ENGAGEMENT
    # ECDSA signature bytes can vary without changing signed policy or the native lifetime.
    write_standing(standing)
    assert entry(directory) == 0
    assert json.loads(capsys.readouterr().out) == receipt

    reopened = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT)
    mandate = lm.PUBLIC_EVE_MANDATE
    status = reopened.inspect(mandate)
    assert status["reserved_fits"] == status["reserved_seconds"] == 0
    spec = body["mandate"]
    with pytest.raises(lm.MandateError, match="source_outside_prospective_scope"):
        reopened.authorize_source(mandate, request(spec, trace_source="other"), actor=WORKER)
    with pytest.raises(lm.MandateError, match="standing_delegate_mismatch"):
        reopened.authorize_source(mandate, request(spec), actor=TRAINER)
    run = reopened.authorize_source(mandate, request(spec), actor=WORKER)["run_id"]
    authority = reopened.dispatch_authority(mandate, run, actor=WORKER)
    assert authority["profile"] == "eve-24b-qlora"
    assert authority["trainer"] == TRAINER and authority["payer"] == spec["payer"]
    assert authority["caps"]["max_cost_cents"] == 1000
    assert authority["caps"]["max_total_seconds"] == 14400
    assert authority["caps"]["max_fits"] == 1
    assert authority["cumulative_reserved_fits"] == 0
    with pytest.raises(ValueError, match="invalid_eve_spend_mandate"):
        eve_authority.parse_grant(body, time.time())
    with pytest.raises(lm.MandateError, match="public_eve_dispatch_reservation_required"):
        reopened.reserve(
            mandate,
            {
                "run_id": run,
                "plan_revision": "5" * 64,
                "intake_revision": "6" * 64,
                "residual_revision": "7" * 64,
                "max_seconds": 60,
            },
            actor=WORKER,
        )
    assert reopened.inspect(mandate)["reserved_fits"] == 0


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("max_cost_cents", 1001, "invalid_public_eve_mandate_budget"),
        ("max_cost_cents", 0, "invalid_public_eve_mandate_budget"),
        ("max_total_seconds", 14401, "invalid_public_eve_mandate_budget"),
        ("max_fits", 2, "invalid_public_eve_mandate_budget"),
        ("mandate_id", "another-paid-rehearsal", "invalid_public_eve_mandate_scope"),
        ("trainer", WORKER, "invalid_public_eve_mandate_scope"),
        ("reviewer", "U000OTHER", "invalid_public_eve_mandate_scope"),
        ("profile", "another-route", "invalid_public_eve_mandate_scope"),
    ],
)
def test_signed_over_budget_foreign_profile_and_second_lifetime_hold(
    standing, capsys, field, value, reason
):
    directory, body, _ = standing
    body["mandate"][field] = value
    write_standing(standing)
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == reason
    assert not (directory / "training.sqlite3").exists()
    assert not (directory / "learning-mandates.sqlite3").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant", "another-installation"),
        ("engagement_id", "some-other-engagement"),
        ("kind", "exact-reservation"),
        ("model_route", "managed"),
        ("model_revision", "0" * 40),
        ("currency", "EUR"),
    ],
)
def test_scope_mismatch_has_no_effect(standing, capsys, field, value):
    directory, body, _ = standing
    body[field] = value
    write_standing(standing)
    assert entry(directory) == 2
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert reason in {
        "public_eve_standing_scope_mismatch",
        "public_eve_standing_authority_unavailable",
    }
    assert not (directory / "training.sqlite3").exists()


@pytest.mark.parametrize(
    "problem", ["foreign-owner", "one-signer", "expired", "foreign-registry", "extra-role"]
)
def test_bad_signature_window_or_registry_never_seeds_the_site(standing, capsys, problem):
    directory, body, keys = standing
    if problem == "foreign-owner":
        write_standing(standing, Signer(sr.CUSTOMER_OWNER, registry_revision="1"), keys.operator)
    elif problem == "one-signer":
        write_standing(standing, keys.operator)
    else:
        if problem == "expired":
            body.update(issued_at=stamp(-110), not_after=stamp(-60))
        elif problem in {"foreign-registry", "extra-role"}:
            registry = keys.registry(
                keys=[keys.operator.entry()]
                if problem == "foreign-registry"
                else [keys.operator.entry(), keys.evaluator.entry()],
                registry_id="another-registry"
                if problem == "foreign-registry"
                else lm.PUBLIC_EVE_REGISTRY,
            )
            private(directory / "pilot-issuer-registry.json", registry)
        write_standing(standing)
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "held"
    assert not (directory / "training.sqlite3").exists()


def test_no_relabel_of_existing_store_or_enrollment_under_foreign_owner(standing, capsys):
    directory, _, _ = standing
    write_standing(standing)
    assert entry(directory, owner="U000OTHER") == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "registered_owner_approval_required"
    assert not (directory / "training.sqlite3").exists()
    existing = LocalTrainingStore(directory / "training.sqlite3", ORG)
    prior = existing.engagement_id
    assert prior != lm.PUBLIC_EVE_ENGAGEMENT
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "held"
    assert existing.engagement_id == prior and existing.engagement_active()
    assert not (directory / "learning-mandates.sqlite3").exists()


def test_changed_or_missing_signed_policy_holds_native_authority_and_withdrawal_persists(
    standing, capsys
):
    directory, body, _ = standing
    write_standing(standing)
    assert entry(directory) == 0
    original = json.loads(capsys.readouterr().out)
    ledger = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT)
    mandate = lm.PUBLIC_EVE_MANDATE
    spec = body["mandate"]
    run = ledger.authorize_source(mandate, request(spec), actor=WORKER)["run_id"]

    changed = body | {"mandate": spec | {"trace_source": "changed-public-source"}}
    write_standing(standing, body=changed)
    with pytest.raises(lm.MandateError, match="public_eve_standing_authority_changed"):
        ledger.dispatch_authority(mandate, run, actor=WORKER)
    with pytest.raises(lm.MandateError, match="public_eve_standing_authority_changed"):
        ledger.inspect(mandate)
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "public_eve_installation_changed"

    (directory / lm.PUBLIC_EVE_STANDING_FILE).unlink()
    with pytest.raises(lm.MandateError, match="public_eve_standing_authority_unavailable"):
        ledger.dispatch_authority(mandate, run, actor=WORKER)
    assert ledger.withdraw(mandate, actor=OWNER)["withdrawn"]
    write_standing(standing)
    reopened = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT)
    assert reopened.inspect(mandate)["mandate_revision"] == original["mandate_revision"]
    assert reopened.inspect(mandate)["withdrawn"]
    with pytest.raises(lm.MandateError, match="standing_mandate_withdrawn"):
        reopened.dispatch_authority(mandate, run, actor=WORKER)
    with pytest.raises(lm.MandateError, match="public_eve_renewal_unavailable"):
        reopened.reauthorize(mandate, spec, actor=OWNER)
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "standing_mandate_withdrawn"


def test_ordinary_enrollment_stays_zero_cost_even_on_the_public_site(standing):
    directory, body, _ = standing
    LocalTrainingStore.for_public_eve_enrollment(directory / "training.sqlite3", ORG)
    ledger = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT, owner=OWNER)
    write_standing(standing)
    with pytest.raises(lm.MandateError, match="invalid_mandate_budget"):
        ledger.enroll(body["mandate"], actor=OWNER)


@pytest.mark.parametrize("file", ["training.sqlite3", "learning-mandates.sqlite3"])
def test_initialized_private_databases_cannot_be_recreated_or_changed(standing, capsys, file):
    directory, _, _ = standing
    write_standing(standing)
    assert entry(directory) == 0
    capsys.readouterr()
    original = directory / file
    held = original.rename(directory / (file + ".held"))
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "public_eve_installation_unavailable"
    assert not original.exists()
    private(original, held.read_bytes())
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "public_eve_installation_changed"


def test_withdrawn_training_store_is_never_reopened(standing, capsys):
    directory, _, _ = standing
    write_standing(standing)
    assert entry(directory) == 0
    capsys.readouterr()
    store = LocalTrainingStore(directory / "training.sqlite3", ORG, existing_only=True)
    store.withdraw()
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "held"
    assert store.engagement_id == lm.PUBLIC_EVE_ENGAGEMENT
    assert not store.engagement_active()


def test_in_place_restore_cannot_resurrect_withdrawn_authority(standing, capsys):
    directory, body, _ = standing
    write_standing(standing)
    assert entry(directory) == 0
    capsys.readouterr()
    ledger = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT)
    mandate = lm.PUBLIC_EVE_MANDATE
    run = ledger.authorize_source(mandate, request(body["mandate"]), actor=WORKER)["run_id"]
    inode = ledger.path.stat().st_ino
    with (
        closing(sqlite3.connect(ledger.path)) as live,
        closing(sqlite3.connect(":memory:")) as prior,
    ):
        live.backup(prior)
        assert ledger.withdraw(mandate, actor=OWNER)["withdrawn"]
        prior.backup(live)
    assert ledger.path.stat().st_ino == inode

    reopened = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT)
    assert reopened.inspect(mandate)["withdrawn"] is True
    with pytest.raises(lm.MandateError, match="standing_mandate_withdrawn"):
        reopened.dispatch_authority(mandate, run, actor=WORKER)
    assert entry(directory) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "standing_mandate_withdrawn"
    assert reopened.withdraw(mandate, actor=OWNER)["withdrawn"]


@pytest.fixture
def paid_fit(standing):
    directory, body, _ = standing
    write_standing(standing)
    assert entry(directory) == 0
    native = lm.LearningMandates(directory, ORG, lm.PUBLIC_EVE_ENGAGEMENT)
    run = native.authorize_source(lm.PUBLIC_EVE_MANDATE, request(body["mandate"]), actor=WORKER)[
        "run_id"
    ]
    authority = native.dispatch_authority(lm.PUBLIC_EVE_MANDATE, run, actor=WORKER)
    record = {
        "execution_id": "generated-fit-once",
        "tenant": ORG,
        "engagement": lm.PUBLIC_EVE_ENGAGEMENT,
        "mandate_id": lm.PUBLIC_EVE_MANDATE,
        "mandate_revision": authority["mandate_revision"],
        "actor": WORKER,
        "budget_scope": authority["budget_scope"],
        "intent_digest": "8" * 64,
        "plan_revision": "9" * 64,
        "run_id": run,
        "bound": {"maximum_minor_units": 120, "maximum_seconds": 60},
        # The EVE dispatcher normally derives this commitment after verifying the
        # full exact signature. This fixture only exercises the ledger fence.
        "eve_proposal_digest": "a" * 64,
    }
    return MandateFitLedger(native), record


def reserve(fits, record, operation_key="generated-once", *, recheck=lambda _usage: None):
    return fits.reserve(
        record, client="generated-operator", operation_key=operation_key, recheck=recheck
    )


def test_in_place_restore_cannot_reopen_paid_reservation_allowance(paid_fit):
    fits, record = paid_fit
    db = fits.mandates.path
    inode = db.stat().st_ino
    rechecks = []
    key = record["execution_id"]
    with closing(sqlite3.connect(db)) as live, closing(sqlite3.connect(":memory:")) as prior:
        live.backup(prior)
        first = reserve(fits, record, recheck=rechecks.append)
        replay = reserve(
            MandateFitLedger(fits.mandates), record, "same-intent", recheck=rechecks.append
        )
        assert replay.execution_id == first.execution_id
        assert replay.replayed and replay.execution == first.execution
        assert len(rechecks) == 1
        prior.backup(live)
    assert inode == db.stat().st_ino
    reopened = MandateFitLedger(fits.mandates)
    assert reopened.get(key) is None
    with pytest.raises(lm.MandateError, match="public_eve_reservation_reconciliation_required"):
        reopened.mandates.inspect(lm.PUBLIC_EVE_MANDATE)
    alternate = record | {
        "execution_id": "generated-different-fit",
        "intent_digest": "b" * 64,
        "eve_proposal_digest": "c" * 64,
    }
    for proposed in (record, alternate):
        with pytest.raises(
            fd.DispatchError, match="public_eve_reservation_reconciliation_required"
        ):
            reserve(reopened, proposed, "after-restore", recheck=rechecks.append)
    assert len(rechecks) == 1 and reopened.get(alternate["execution_id"]) is None


def test_in_place_restore_cannot_replay_a_previous_paid_execution_stage(paid_fit):
    fits, record = paid_fit
    first = reserve(fits, record)
    db = fits.mandates.path
    with closing(sqlite3.connect(db)) as live, closing(sqlite3.connect(":memory:")) as prior:
        live.backup(prior)
        submitted = replace(
            first.execution, stage=fd.Stage.SUBMITTING, job_ref="generated-run", submissions=1
        )
        running = fits.transition(
            first.execution_id,
            version=first.execution.version,
            execution=submitted,
            event="generated",
        )
        assert running.execution.stage is fd.Stage.SUBMITTING
        prior.backup(live)

    with pytest.raises(fd.DispatchError, match="public_eve_reservation_reconciliation_required"):
        fits.get(first.execution_id)
    with pytest.raises(lm.MandateError, match="public_eve_reservation_reconciliation_required"):
        fits.mandates.dispatch_authority(lm.PUBLIC_EVE_MANDATE, record["run_id"], actor=WORKER)
    with pytest.raises(fd.DispatchError, match="public_eve_reservation_reconciliation_required"):
        reserve(fits, record)
    with pytest.raises(fd.DispatchError, match="public_eve_reservation_reconciliation_required"):
        fits.transition(
            first.execution_id, version=first.execution.version, execution=submitted, event="again"
        )


def test_interrupted_public_paid_charge_holds_even_for_the_same_intent(paid_fit, monkeypatch):
    fits, record = paid_fit
    key = record["execution_id"]
    guard = fits._guard_public_eve_fit

    def interrupt(record, before, after=None):
        guard(record, before, after)
        if after is not None:
            raise OSError("generated interruption after trust write")

    with monkeypatch.context() as patch:
        patch.setattr(fits, "_guard_public_eve_fit", interrupt)
        with pytest.raises(lm.MandateError, match="standing_engagement_unavailable"):
            reserve(fits, record)
    assert fits.get(key) is None
    with pytest.raises(fd.DispatchError, match="public_eve_reservation_reconciliation_required"):
        reserve(fits, record)


def test_ordinary_unsigned_reserve_cannot_use_the_public_paid_slot(paid_fit):
    fits, record = paid_fit
    record.pop("eve_proposal_digest")
    with pytest.raises(fd.DispatchError, match="signed_public_eve_reservation_required"):
        reserve(fits, record)
    assert fits.get(record["execution_id"]) is None
