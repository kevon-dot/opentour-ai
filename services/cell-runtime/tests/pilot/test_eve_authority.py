"""Generated issuer, native reservation and control-worker witnesses for one bounded EVE fit."""

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from opentour_cell.pilot import autonomous_cycle, cycle_worker, source_intake
from opentour_cell.pilot import eve_authority as ea
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import learning_mandate as lm
from opentour_cell.pilot import learning_runs as lr
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot.engagement_epochs import EngagementLedger
from opentour_cell.pilot.eve_exchange import Exchange, digest, run_ref
from opentour_cell.pilot.eve_learning_service import EveLearningService
from opentour_cell.pilot.mandate_fit_ledger import MandateFitLedger
from opentour_cell.pilot.slack_adapter import Journal, _json
from opentour_cell.pilot.training import LocalTrainingStore
from test_learning_runs import OWNER, Site
from test_signed_records import Kit, kit, sign, stamp  # noqa: F401
from test_source_intake import Sample

_TRAINING_ATTESTATION = "att-2222222222222222"


def private(path: Path, value: bytes):
    path.write_bytes(value)
    path.chmod(0o600)


@pytest.fixture
def approved(tmp_path, kit: Kit, request):  # noqa: F811
    fixture = getattr(request, "param", ("source-v1", "source-v1"))
    public_intake = len(fixture) == 4 and fixture[3]
    site = Site(tmp_path, **({"tenant": "generated-co"} if public_intake else {}))
    site.authorize(ea.SELECTION_FILE.removesuffix(".json"))
    plan_source, reserved_source = fixture[:2]
    plan = replace(site.plan(plan_source), model_route_ref="eve-24b-qlora")
    site.publish(plan)
    now = int(time.time())
    spec = {
        "tenant": site.tenant,
        "engagement_id": site.engagement,
        "workspace": "T-FIXTURE",
        "channel": "C-FIXTURE",
        "reviewer": OWNER,
        "workflow": plan.workflow_ref,
        "dataset": "generated-development",
        "dataset_revision": "1" * 64,
        "mandate_id": plan.mandate_id,
        "mandate_revision": plan.mandate_revision,
        "plan_ref": plan.plan_ref,
        "benchmark_ref": plan.benchmark_ref,
        "reservation_ref": "fitexec-" + "2" * 40,
        "payer_ref": "fixture-payer",
        "host_ref": "fixture-gpu",
        "fit_intent_digest": "3" * 64,
        "max_rows": 12,
        "model_revision": ea.EVE,
        "image_id": "sha256:" + "4" * 64,
        "steps": 8,
        "development_sha256": "5" * 64,
        "protected_sha256": "6" * 64,
        "starts_at": now - 2,
        "deadline": now + 298,
        "max_cents": 25,
        "hourly_cents": 200,
    }
    ledger = MandateFitLedger(site.registry)
    # Fixture for an upstream reservation. The production consumer cannot mint this row.
    record = {
        "execution_id": spec["reservation_ref"],
        "tenant": site.tenant,
        "engagement": site.engagement,
        "actor": "worker",
        "owner_id": OWNER,
        "snapshot_ref": reserved_source,
        "run_id": "generated-run",
        "payer": spec["payer_ref"],
        "mandate_id": plan.mandate_id,
        "mandate_revision": plan.mandate_revision,
        "budget_scope": "budget-" + digest([site.registry.scope, plan.mandate_id])[:40],
        "intent_digest": spec["fit_intent_digest"],
        "development_digest": spec["development_sha256"],
        "plan_revision": lr.digest(plan.document()),
        "benchmark_revision": plan.benchmark_ref,
        "model": {
            "route": "local_open_weight",
            "immutable_revision": ea.EVE,
            "account_or_host": spec["host_ref"],
        },
        "bound": {
            "currency": "USD",
            "maximum_minor_units": 25,
            "maximum_steps": 8,
            "maximum_seconds": 300,
            "maximum_rows": 12,
        },
    }
    if public_intake:
        spec.update(scan_generation=1, source_snapshot=plan_source)
        sample = Sample(site.directory)
        sample.g.update(
            workflow=spec["workflow"],
            dataset_id=spec["dataset"],
            owner_id=OWNER,
            training_attestation=_TRAINING_ATTESTATION,
        )
        for row in sample.t + sample.o:
            row["workflow"] = spec["workflow"]
        sample.save()
        frozen = sample.freeze()
        record.update(
            eve_intake_revision=frozen["intake_revision"], eve_proposal_digest=digest(spec)
        )
    if len(fixture) == 2 or fixture[2]:
        ledger.reserve(record, client="fixture", operation_key="fixture", recheck=lambda _: None)
    payload = {
        "profile_version": "1.0",
        "tenant": site.tenant,
        "engagement_id": site.engagement,
        "issued_at": stamp(-60),
        "not_after": stamp(600),
        "reservation": spec,
    }
    registry = kit.registry()
    private(site.directory / ea.REGISTRY_FILE, registry)
    sr.PilotVerifier(registry).pin_customer_anchor(kit.enrolment(engagement_id=site.engagement))
    private(
        site.directory / ea.CAP_FILE,
        sign(payload, sr.SPEND_MANDATE_PURPOSE, kit.customer, kit.operator),
    )
    return (
        site,
        kit,
        ledger,
        ea.EveAuthority(site.directory, site.tenant, spec["workspace"], spec["channel"]),
        payload,
    )


def test_signed_native_claim_and_installed_worker_renewal(approved, monkeypatch):
    site, _, ledger, authority, payload = approved
    spec = payload["reservation"]
    scope = ea.scope_from(spec)
    with authority.current(scope, write=True) as grant:
        authority.claim(grant)
        authority.claim(grant)
        entry = ledger.get(grant.reservation_ref)
        assert entry.execution.submissions == 1 and entry.execution.charged_minor_units == 25
        assert entry.execution.job_ref == run_ref(grant.reservation_ref, spec)
    exchange = Exchange(site.directory / "eve-exchange")
    journal = Journal(
        site.directory / "slack-pilot.sqlite3",
        _json([scope.organization, scope.workspace, "AAPP", spec["channel"], str(site.directory)]),
    )
    click = journal.opaque(
        "learning_start", [scope.__dict__, grant.plan_ref, "evaluate_and_improve", digest(spec)]
    )
    row = exchange.admit(grant.reservation_ref, spec, actor=scope.actor, decision_key=click)
    assert exchange.get(grant.reservation_ref)["run_ref"] == entry.execution.job_ref
    config = site.directory / "cycle.json"
    private(config, b"{}")
    monkeypatch.setattr(
        autonomous_cycle, "cycle_once", lambda *args: pytest.fail("legacy fit route")
    )
    monkeypatch.setattr(cycle_worker, "learning_tick", lambda *args: pytest.fail("legacy schedule"))
    private(site.directory / lr.SCHEDULE_SELECTION, b"{}")
    assert (
        cycle_worker.run(
            site.directory, site.tenant, config, 300, once=True, stopped=threading.Event()
        )
        == 0
    )
    assert exchange.get(grant.reservation_ref)["permit_until"] > row["permit_until"]
    site.registry.withdraw(spec["mandate_id"], actor=OWNER)
    prior = exchange.get(grant.reservation_ref)["permit_until"]
    ea.renew_host_permit(site.directory, site.tenant)
    assert exchange.get(grant.reservation_ref)["permit_until"] == prior
    (site.directory / ea.SELECTION_FILE).unlink()
    for scheduled in (True, False):
        if not scheduled:
            (site.directory / lr.SCHEDULE_SELECTION).unlink()
        assert (
            cycle_worker.run(
                site.directory, site.tenant, config, 300, once=True, stopped=threading.Event()
            )
            == 0
        )
        assert exchange.get(grant.reservation_ref)["permit_until"] == prior


@pytest.mark.parametrize(
    "change",
    [
        "price",
        "steps",
        "model",
        "evaluator",
        "native_cap",
        "native_input",
        "other_job",
        "workspace",
        "no_reservation",
    ],
)
def test_unapproved_or_replaced_terms_cannot_claim(approved, change):
    site, issuer, ledger, authority, payload = approved
    scope = ea.scope_from(payload["reservation"])
    spec = payload["reservation"]
    signers = (issuer.customer, issuer.operator)
    if change == "evaluator":
        signers = (issuer.evaluator, issuer.operator)
    elif change == "other_job":
        entry = ledger.get(spec["reservation_ref"])
        ledger.transition(
            entry.execution_id,
            version=entry.execution.version,
            execution=replace(entry.execution, stage=fd.Stage.SUBMITTING, job_ref="other"),
            event="generated-test",
        )
    elif change == "workspace":
        scope = replace(scope, workspace="another")
    else:
        key, value = {
            "price": ("hourly_cents", 10000),
            "steps": ("steps", 1),
            "model": ("model_revision", "unknown"),
            "native_cap": ("max_cents", 26),
            "native_input": ("development_sha256", "c" * 64),
            "no_reservation": ("reservation_ref", "not-issued"),
        }[change]
        spec[key] = value
    private(site.directory / ea.CAP_FILE, sign(payload, sr.SPEND_MANDATE_PURPOSE, *signers))
    with pytest.raises((ValueError, sr.PilotRecordRefused)):
        with authority.current(scope, write=True) as grant:
            authority.claim(grant)
    assert not (site.directory / "eve-exchange").exists()


def test_held_or_ambiguous_fit_blocks_another_reservation(tmp_path):
    ex = Exchange(tmp_path.resolve() / "private")
    now = int(time.time())
    spec = {
        "reviewer": "owner",
        "reservation_ref": "one",
        "starts_at": now - 1,
        "deadline": now + 30,
        "steps": 8,
    }
    row = ex.admit("one", spec, actor="owner", decision_key="start-one")
    ex.observe(row, "held")
    with pytest.raises(ValueError, match="eve_host_busy"):
        ex.admit("two", spec | {"reservation_ref": "two"}, actor="owner", decision_key="start-two")
    ex.observe(ex.get("one"), "stopped")
    assert (
        ex.admit("two", spec | {"reservation_ref": "two"}, actor="owner", decision_key="start-two")[
            "state"
        ]
        == "queued"
    )


def test_expired_window_allows_enrolled_read_and_never_allows_a_fit(approved, monkeypatch):
    site, _, _, authority, payload = approved
    spec = payload["reservation"]
    monkeypatch.setattr(ea.time, "time", lambda: spec["deadline"] + 1)
    scope = ea.scope_from(spec)
    with authority.current(scope, write=False) as grant:
        assert not grant.can_control
    with pytest.raises(ValueError, match="eve_window_outside_cap"):
        with authority.current(scope, write=True):
            pytest.fail("expired window admitted an effect")


@pytest.mark.parametrize("withdrawn", [False, True])
def test_running_and_terminal_observations_keep_actual_provider_cost_open(approved, withdrawn):
    site, _, ledger, authority, payload = approved
    spec = payload["reservation"]
    scope = ea.scope_from(spec)
    with authority.current(scope, write=True) as grant:
        authority.claim(grant)
    ex = Exchange(site.directory / "eve-exchange")
    journal = Journal(
        site.directory / "slack-pilot.sqlite3",
        _json([scope.organization, scope.workspace, "AAPP", spec["channel"], str(site.directory)]),
    )
    click = journal.opaque(
        "learning_start", [scope.__dict__, grant.plan_ref, "evaluate_and_improve", digest(spec)]
    )
    job = ex.admit(grant.reservation_ref, spec, actor=scope.actor, decision_key=click)
    ex.observe(job, "running", trainer_id="generated-trainer", step=2, seconds=3)
    ea.renew_host_permit(site.directory, site.tenant)
    assert ledger.get(grant.reservation_ref).execution.stage == fd.Stage.RUNNING
    if withdrawn:
        site.registry.withdraw(spec["mandate_id"], actor=OWNER)
        (site.directory / ea.SELECTION_FILE).unlink()
    ex.observe(ex.get(grant.reservation_ref), "stopped", step=3, seconds=5)
    ea.renew_host_permit(site.directory, site.tenant)
    terminal = ledger.get(grant.reservation_ref).execution
    assert terminal.stage == fd.Stage.HELD and terminal.hold_reason == "usage_unverifiable"
    assert terminal.charged_minor_units == 25 and terminal.settlement is None
    assert ex.unreported() == []


def test_expiry_does_not_free_the_gpu_while_the_real_worker_lease_is_held(tmp_path, monkeypatch):
    # This cross-package fixture loads the same CPU-safe supervisor source baked into the image.
    # The installed control environment intentionally has no trainer distribution or CUDA.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "training" / "src"))
    from opentour_training.training.eve_host import TrainerHost
    from opentour_training.training.eve_run import Run

    root = tmp_path.resolve()
    ex = Exchange(root / "exchange")
    for name in ("model", "inputs", "work"):
        (root / name).mkdir(mode=0o700)
    now = int(time.time())
    image = "sha256:" + "9" * 64
    spec = {
        "reviewer": "owner",
        "reservation_ref": "one",
        "starts_at": now - 1,
        "deadline": now + 30,
        "steps": 8,
        "image_id": image,
    }
    row = ex.admit("one", spec, actor="owner", decision_key="initial")
    assert ex.begin_launch(row)
    path = root / "work" / row["run_ref"]
    path.mkdir(mode=0o700)
    run = Run(path / "trainer")
    run.directory.mkdir(mode=0o700)
    host = TrainerHost(ex, root / "model", root / "inputs", root / "work", image)
    with run.worker() as acquired:
        assert acquired and run.start(
            {"output": str(path / "candidate"), "steps": 8, "deadline": now + 30}
        )
        monkeypatch.setattr(time, "time", lambda: now + 31)
        host.tick()
        assert ex.get("one")["state"] == "stopping"
        next_spec = spec | {"reservation_ref": "two", "deadline": now + 80}
        with pytest.raises(ValueError, match="eve_host_busy"):
            ex.admit("two", next_spec, actor="owner", decision_key="second")
    host.tick()
    assert ex.get("one")["state"] == "expired"
    assert ex.admit("two", next_spec, actor="owner", decision_key="second")["state"] == "queued"


def test_completed_candidate_receipt_survives_reopen_and_legacy_rows_stay_unbound(tmp_path):
    path = tmp_path.resolve() / "exchange"
    ex = Exchange(path)
    now = int(time.time())
    spec = {
        "reviewer": "owner",
        "reservation_ref": "one",
        "starts_at": now - 1,
        "deadline": now + 300,
        "steps": 8,
    }
    initial = ex.admit("one", spec, actor="owner", decision_key="generated-click")
    proof = "a" * 64
    with pytest.raises(ValueError, match="receipt_required"):
        ex.observe(initial, "completed", step=8, trainer_id="trainer")
    with pytest.raises(ValueError, match="receipt_required"):
        ex.observe(
            initial, "completed", step=7, trainer_id="trainer", candidate_manifest_sha256=proof
        )
    with pytest.raises(ValueError, match="receipt_required"):
        ex.observe(
            initial | {"total_steps": 1},
            "completed",
            step=1,
            trainer_id="trainer",
            candidate_manifest_sha256=proof,
        )
    assert ex.get("one") == initial
    with pytest.raises(ValueError, match="requires_completion"):
        ex.observe(initial, "running", candidate_manifest_sha256=proof)
    ex.observe(initial, "completed", step=8, trainer_id="trainer", candidate_manifest_sha256=proof)
    reopened = Exchange(path)
    completed = reopened.get("one")
    assert completed["candidate_manifest_sha256"] == proof
    reopened.observe(
        completed, "completed", step=8, trainer_id="trainer", candidate_manifest_sha256="b" * 64
    )
    assert reopened.get("one")["candidate_manifest_sha256"] == proof
    # An upgrade must not invent proof for earlier completed jobs.
    with reopened.transaction() as db:
        db.execute("ALTER TABLE eve_jobs DROP COLUMN candidate_manifest_sha256")
    legacy = Exchange(path)
    migrated = legacy.get("one")
    assert migrated["state"] == "completed" and migrated["candidate_manifest_sha256"] is None
    assert not legacy.observe(
        migrated, "completed", step=8, trainer_id="trainer", candidate_manifest_sha256=proof
    )
    assert legacy.get("one") == migrated


def test_reordered_observations_keep_measured_steps_checkpoint_and_usage(tmp_path):
    exchange = Exchange(tmp_path.resolve() / "exchange")
    now = int(time.time())
    spec = {
        "reviewer": "owner",
        "reservation_ref": "one",
        "starts_at": now - 1,
        "deadline": now + 300,
        "steps": 8,
    }
    queued = exchange.admit("one", spec, actor="owner", decision_key="generated-click")
    assert exchange.observe(queued, "running", step=2, seconds=8, trainer_id="trainer")
    older = exchange.get("one")
    assert exchange.observe(older, "running", step=4, checkpoint=3, seconds=12)
    current = exchange.get("one")
    assert older["revision"] == current["revision"]

    for measurement in (
        {"step": 3},
        {"checkpoint": 2},
        {"seconds": 11},
        {"step": True},
        {"step": 9},
        {"checkpoint": 5},
        {"trainer_id": "wrong-trainer"},
    ):
        assert not exchange.observe(older, "running", **measurement)
        assert exchange.get("one") == current

    for field, value in (("run_ref", "other"), ("spec_digest", "9" * 64)):
        assert not exchange.observe(older | {field: value}, "running", step=5)
        assert exchange.get("one") == current

    assert exchange.observe(older, "running", step=4, checkpoint=3, seconds=12)
    pausing = exchange.control("one", "pause", current["revision"], "pause")
    assert not exchange.observe(older, "running", step=5, seconds=15)
    assert exchange.get("one") == pausing
    assert exchange.observe(pausing, "paused", step=5, checkpoint=5, seconds=15)
    paused = exchange.get("one")
    resuming = exchange.control("one", "resume", paused["revision"], "resume")
    assert exchange.observe(resuming, "running", step=6, seconds=18)
    running = exchange.get("one")
    assert running["checkpoint_step"] == 5
    stopping = exchange.control("one", "stop", running["revision"], "stop")
    assert exchange.observe(stopping, "stopped", step=6, seconds=18)
    exchange.mark_reported(exchange.get("one"))
    stopped = exchange.get("one")
    assert not exchange.observe(stopped, "running", step=7, seconds=19)
    assert not exchange.observe(stopped, "stopped", step=8, seconds=99)
    assert exchange.observe(stopped, "stopped", step=6, seconds=18)
    assert exchange.get("one") == stopped


def test_concurrent_receipts_cannot_move_same_generation_backwards(tmp_path):
    exchange = Exchange(tmp_path.resolve() / "exchange")
    now = int(time.time())
    spec = {
        "reviewer": "owner",
        "reservation_ref": "one",
        "starts_at": now - 1,
        "deadline": now + 300,
        "steps": 8,
    }
    queued = exchange.admit("one", spec, actor="owner", decision_key="generated-click")
    assert exchange.observe(queued, "running", step=1, seconds=2)
    running = exchange.get("one")
    with ThreadPoolExecutor(max_workers=2) as workers:
        late = workers.submit(exchange.observe, running, "running", step=3, seconds=6)
        new = workers.submit(exchange.observe, running, "running", step=4, seconds=8)
        late.result()
        assert new.result()
    latest = exchange.get("one")
    assert latest["revision"] == running["revision"]
    assert (latest["completed_steps"], latest["active_seconds"]) == (4, 8)


def test_public_slack_claim_rechecks_committed_source_authority(tmp_path, monkeypatch):
    spec = {
        "engagement_id": ea.PUBLIC_EVE_ENGAGEMENT,
        "mandate_id": ea.PUBLIC_EVE_MANDATE,
        "tenant": "generated-tenant",
        "workflow": "generated-workflow",
        "dataset": "generated-data",
        "deadline": int(time.time()) + 60,
    }
    grant = ea.Grant(
        "generated-plan", "generated-fit", "generated-bench", "generated-owner", 25, spec
    )
    authority = ea.EveAuthority(tmp_path, spec["tenant"], "generated-team", "generated-channel")
    execution = fd.Execution(fd.Stage.RESERVED, 1, charged_minor_units=grant.max_cents)
    record = {"eve_intake_revision": "8" * 64}
    ledger = Mock()
    ledger.get.return_value = fd.LedgerEntry(grant.reservation_ref, record, execution, 0, 0)
    monkeypatch.setattr(ea, "LearningMandates", Mock())
    monkeypatch.setattr(ea, "MandateFitLedger", Mock(return_value=ledger))
    # The signed native envelope/record binding is independently exercised above.
    monkeypatch.setattr(ea, "_check_record", Mock())
    monkeypatch.setattr(authority, "_check_scan", Mock())
    current = Mock(side_effect=ValueError("source_training_not_authorized"))
    monkeypatch.setattr(source_intake, "check_current_intake", current)

    with pytest.raises(ValueError, match="source_training_not_authorized"):
        authority._reservation(grant, read_only=True)
    with pytest.raises(ValueError, match="source_training_not_authorized"):
        authority.claim(grant)
    current.assert_called_with(
        tmp_path,
        spec["tenant"],
        spec["engagement_id"],
        record["eve_intake_revision"],
    )
    ledger.transition.assert_not_called()

    current.side_effect = None
    current.return_value = {
        "workflow": spec["workflow"],
        "dataset_id": "foreign-data",
        "training_authorized": True,
        "training_expires_at": spec["deadline"] + 10,
        "confirmed_recurring_error": False,
    }
    with pytest.raises(ValueError, match="eve_authenticated_public_intake_changed"):
        authority.claim(grant)
    ledger.transition.assert_not_called()

    del record["eve_intake_revision"]
    with pytest.raises(ValueError, match="eve_authenticated_public_intake_required"):
        authority.claim(grant)
    ledger.transition.assert_not_called()

    record["eve_intake_revision"] = "8" * 64
    current.return_value["dataset_id"] = spec["dataset"]
    assert authority._reservation(grant, read_only=True)[1].record == record


def test_public_intake_reuses_native_consent_without_categorical_confirmation(
    tmp_path, monkeypatch
):
    directory = tmp_path.resolve()
    LocalTrainingStore.for_public_eve_enrollment(directory / "training.sqlite3", "generated-co")
    sample = Sample(directory)
    expiry = int(time.time()) + 120

    def check(revision, *, deadline=expiry, mandate=ea.PUBLIC_EVE_MANDATE):
        return ea.check_public_training_intake(
            directory, sample.store.organization, mandate, revision, deadline=deadline
        )

    without_consent = sample.freeze()
    with pytest.raises(ValueError, match="source_training_not_authorized"):
        check(without_consent["intake_revision"])
    sample.g.update(
        training_attestation=_TRAINING_ATTESTATION,
        training_expires_at=expiry,
    )
    sample.save()
    sample.output = directory / "authorized-intake.json"
    frozen = sample.freeze()
    revision = frozen["intake_revision"]

    current = check(revision)
    assert current["training_authorized"] is True
    assert current["training_expires_at"] == expiry
    assert not current["confirmed_recurring_error"]
    assert current["confirmed_error_class_id"] is None
    with pytest.raises(ValueError, match="source_training_not_authorized"):
        source_intake.check_current_intake(
            directory,
            sample.store.organization,
            sample.store.engagement_id,
            revision,
            require_training=True,
        )
    with pytest.raises(ValueError, match="eve_public_mandate_required"):
        check(revision, mandate="generated-categorical-mandate")
    with pytest.raises(ValueError, match="eve_fit_outside_source_consent_window"):
        check(revision, deadline=expiry + 1)
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: expiry)
        with pytest.raises(ValueError, match="source_training_not_authorized"):
            check(revision)

    source_intake.withdraw_intake(sample.store, _TRAINING_ATTESTATION)
    with pytest.raises(ValueError, match="source_training_not_authorized"):
        check(revision)


@pytest.mark.parametrize("approved", [("a" * 64, "a" * 64, True, True)], indirect=True)
@pytest.mark.parametrize(
    "change",
    ["current", "withdrawn", "replaced", "source-expiry", "pending-retired", "active-retired"],
)
def test_public_slack_retry_rechecks_unadmitted_intake(approved, monkeypatch, change):
    site, _, ledger, authority, payload = approved
    spec = payload["reservation"]
    scope = ea.scope_from(spec)
    reservation = spec["reservation_ref"]
    # Use the public check for a generated engagement; the scan guard has its own fixtures.
    monkeypatch.setattr(ea, "PUBLIC_EVE_ENGAGEMENT", site.engagement)
    monkeypatch.setattr(ea, "PUBLIC_EVE_MANDATE", spec["mandate_id"])
    monkeypatch.setattr(lm, "PUBLIC_EVE_MANDATE", spec["mandate_id"])
    monkeypatch.setattr(authority, "_check_scan", Mock())
    from opentour_cell.pilot import live_authority

    leases = EngagementLedger(site.directory)
    resource, lease = "generated-resource", "generated-lease"
    leases.record_engagement(
        site.tenant,
        site.engagement,
        lease_ref=lease,
        authority_digest="4" * 64,
        resources=(resource,),
        lineage_ref="generated-lineage",
        checkpoint=0,
        budget_limit=0,
    )
    leases.activate(site.tenant, site.engagement)

    @contextmanager
    def source_guard(directory, tenant, workflow):
        assert (directory, tenant, workflow) == (site.directory, site.tenant, spec["workflow"])
        with leases.pin():
            leases.live_gate(tenant, site.engagement, resource, lease)
            yield {
                "dataset_ref": spec["dataset"],
                "dataset_revision": spec["dataset_revision"],
                "expires_at": spec["deadline"] - int(change == "source-expiry"),
            }

    monkeypatch.setattr(live_authority, "public_eve_source_guard", source_guard)
    client = lr.LearningSelection.read(site.directory / ea.SELECTION_FILE).client
    journal = Journal(
        site.directory / "slack-pilot.sqlite3",
        _json([scope.organization, scope.workspace, client, spec["channel"], str(site.directory)]),
    )
    exchange = Exchange(site.directory / "eve-exchange")
    service = EveLearningService(authority, exchange, site.directory, spec["channel"])
    click = journal.opaque(
        "learning_start",
        [scope.__dict__, spec["plan_ref"], "evaluate_and_improve", digest(spec)],
    )

    def start():
        return service.start(scope, spec["plan_ref"], "evaluate_and_improve", click)

    def interrupt(*args, **kwargs):
        raise OSError("generated interruption before exchange admission")

    if change == "source-expiry":
        assert service.plan(scope) is None
        with pytest.raises(ValueError, match="eve_public_fit_source_expiry"):
            start()
        assert exchange.get(reservation) is None
        assert ledger.get(reservation).execution.stage == fd.Stage.RESERVED
        return

    assert service.plan(scope).can_improve
    with monkeypatch.context() as failure:
        failure.setattr(exchange, "admit", interrupt)
        with pytest.raises(lr.LearningRunError, match="learning_run_unavailable") as fault:
            start()
        assert str(fault.value.__cause__) == "generated interruption before exchange admission"
    claimed = ledger.get(reservation)
    assert claimed.execution.stage == fd.Stage.SUBMITTING
    assert claimed.execution.submissions == 1
    assert exchange.get(reservation) is None

    if change == "pending-retired":
        leases.retire(site.tenant, site.engagement)
        assert service.plan(scope) is None
        assert service.retired_status(scope.actor, scope.workflow, client) is None
        with pytest.raises(ValueError, match="epoch_terminal"):
            start()
        assert exchange.get(reservation) is None
        assert ledger.get(reservation) == claimed
        return

    if change in {"withdrawn", "replaced"}:
        if change == "withdrawn":
            source_intake.withdraw_intake(site.store, _TRAINING_ATTESTATION)
        else:
            path = site.directory / "grant.json"
            grant = json.loads(path.read_bytes())
            grant["dataset_id"] = "generated-replacement"
            private(path, json.dumps(grant).encode())
        assert service.plan(scope) is None
        with pytest.raises(lr.LearningRunError, match="learning_run_unavailable") as denied:
            start()
        assert str(denied.value.__cause__) == (
            "source_training_not_authorized"
            if change == "withdrawn"
            else "unverified_source_authority"
        )
        assert exchange.get(reservation) is None
        assert ledger.get(reservation) == claimed
        return

    assert service.plan(scope).can_improve
    queued = start()
    assert start() == queued
    assert ledger.get(reservation) == claimed
    before = exchange.get(reservation)["permit_until"]
    now = time.time() + 1
    monkeypatch.setattr(ea.time, "time", lambda: now)
    ea.renew_host_permit(site.directory, site.tenant)
    allowed = exchange.get(reservation)["permit_until"]
    assert allowed > before
    if change == "active-retired":
        leases.retire(site.tenant, site.engagement)
    else:
        source_intake.withdraw_intake(site.store, _TRAINING_ATTESTATION)
    assert start() == queued
    assert service.plan(scope).current_run == queued.run_ref
    assert not service.plan(scope).can_improve
    now += 1
    ea.renew_host_permit(site.directory, site.tenant)
    row = exchange.get(reservation)
    assert row["state"] == "queued" and row["trainer_id"] is None
    assert row["permit_until"] == allowed
    assert ledger.get(reservation) == claimed
    assert exchange.observe(row, "running", trainer_id="generated-trainer", step=1, seconds=2)
    now += 1
    ea.renew_host_permit(site.directory, site.tenant)
    assert exchange.get(reservation)["permit_until"] == allowed
    assert ledger.get(reservation).execution.stage == fd.Stage.SUBMITTING

    def control(action):
        current = service.status(scope, queued.run_ref)
        run = journal.opaque("learning_run", [scope.__dict__, queued.run_ref])
        version = journal.opaque("control", [run, spec["plan_ref"], current.revision, digest(spec)])
        key = journal.opaque("learning_control", [run + "." + version, action])
        return service.control(scope, queued.run_ref, action, current.revision, key)

    assert service.status(scope, queued.run_ref).completed_steps == 1
    if change != "active-retired":
        assert service.retired_status(scope.actor, scope.workflow, client) is None
    assert control("pause").state == "pausing"
    assert exchange.observe(exchange.get(reservation), "paused", checkpoint=1)
    if change == "active-retired":
        with pytest.raises(ValueError, match="epoch_terminal"):
            control("resume")
    else:
        with pytest.raises(lr.LearningRunError, match="learning_run_unavailable") as denied:
            control("resume")
        assert str(denied.value.__cause__) == "source_training_not_authorized"
    if change == "active-retired":
        assert service.retired_status(scope.actor, scope.workflow, "other-app") is None
        assert service.retired_status("other-reviewer", scope.workflow, client) is None
        with exchange.transaction() as db:
            db.execute(
                "UPDATE eve_jobs SET approval_key='forged' WHERE reservation_ref=?", (reservation,)
            )
        assert service.retired_status(scope.actor, scope.workflow, client) is None
        with exchange.transaction() as db:
            db.execute(
                "UPDATE eve_jobs SET approval_key=? WHERE reservation_ref=?", (click, reservation)
            )
        plan, observed = service.retired_status(scope.actor, scope.workflow, client)
        assert plan.current_run == queued.run_ref and not plan.can_improve
        assert observed.state == "paused" and observed.controls() == ("stop",)
        assert observed.completed_steps is observed.checkpoint_step is observed.total_steps is None
        run = journal.opaque("learning_run", [scope.__dict__, queued.run_ref])
        version = journal.opaque(
            "control", [run, spec["plan_ref"], observed.revision, digest(spec)]
        )
        key = journal.opaque("learning_control", [run + "." + version, "stop"])
        with pytest.raises(ValueError, match="eve_learning_unavailable"):
            service.stop_retired(scope, queued.run_ref, observed.revision, "forged", client)
        service.stop_retired(scope, queued.run_ref, observed.revision, key, client)
        assert exchange.get(reservation)["state"] == "stopping"
    else:
        assert control("stop").state == "stopping"
    assert exchange.observe(exchange.get(reservation), "stopped")
    ea.renew_host_permit(site.directory, site.tenant)
    accounted = ledger.get(reservation).execution
    assert accounted.stage == fd.Stage.HELD
    assert accounted.hold_reason == "usage_unverifiable"
    assert accounted.charged_minor_units == spec["max_cents"]
    assert exchange.unreported() == []
    if change == "active-retired":
        _, observed = service.retired_status(scope.actor, scope.workflow, client)
        assert observed.state == "stopped" and not observed.controls()
    ea.renew_host_permit(site.directory, site.tenant)
    assert ledger.get(reservation).execution == accounted


def test_native_fit_reservation_holds_effect_guard_through_commit(approved):
    site, _, ledger, _, payload = approved
    key = payload["reservation"]["reservation_ref"]
    initial = ledger.get(key)
    guarded = []
    available = True

    @contextmanager
    def reserve_guard(record):
        assert record == initial.record
        if not available:
            raise ValueError("generated public source retired")
        yield
        # A distinct database reader can see the reservation alias only after the commit.
        with sqlite3.connect(site.registry.path) as db:
            guarded.append(db.execute("SELECT count(*) FROM dispatch_aliases").fetchone()[0])

    checked = MandateFitLedger(site.registry, reserve_guard=reserve_guard)
    assert checked.reserve(
        initial.record,
        client="fixture",
        operation_key="new-alias",
        recheck=lambda _: pytest.fail("a replay cannot charge again"),
    ).replayed
    assert guarded == [initial.aliases + 1]
    available = False
    with pytest.raises(ValueError, match="generated public source retired"):
        checked.reserve(
            initial.record,
            client="fixture",
            operation_key="must-not-appear",
            recheck=lambda _: pytest.fail("a retired source cannot charge"),
        )
    actual = ledger.get(key)
    assert actual.execution == initial.execution
    assert actual.aliases == initial.aliases + 1
