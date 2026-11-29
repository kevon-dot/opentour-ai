"""Generated EVE scanner, spend signers and remote ports with the real native reservation DB."""

import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fit_dispatch_doubles import SimulatedBackend
from opentour_cell.pilot import eve_authority as ea
from opentour_cell.pilot import eve_task
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import learning_runs as lr
from opentour_cell.pilot import model_connector as mc
from opentour_cell.pilot import repair_routing as rr
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot.learning_fit_dispatch import LearningFitLedger
from opentour_cell.pilot.mandate_fit_ledger import MandateFitLedger
from test_eve_authority import approved, private  # noqa: F401
from test_eve_scan import watcher  # noqa: F401
from test_fit_dispatch import FIXED, binding
from test_signed_records import kit, sign  # noqa: F401

SOURCE = "b" * 64
pytestmark = pytest.mark.parametrize("approved", [(SOURCE, SOURCE, False)], indirect=True)


@pytest.fixture
def producer(watcher, monkeypatch):  # noqa: F811
    scan, click, site, issuers, ledger, authority, payload = watcher
    spec = payload["reservation"]
    standing = site.registry.inspect(spec["mandate_id"])["scope"]
    source = {k: standing[k] for k in ("workflow", "trace_source", "correction_source", "field")}
    source.update(
        source_revision=SOURCE,
        trace_sha256="c" * 64,
        correction_sha256="d" * 64,
        connector=standing["connectors"][0],
        fields=standing["model_fields"],
        rows=12,
    )
    actor = standing["delegate"]
    run = site.registry.authorize_source(spec["mandate_id"], source, actor=actor)["run_id"]
    plan = replace(site.plan(SOURCE), model_route_ref="eve-24b-qlora")
    assert lr.publish_plan(site.directory, plan) == spec["plan_ref"]
    generation = click("start_scan")["generation"]
    assert (
        scan.tick(site.directory / "cycle.json", 300, lambda *_: SOURCE)["source_revision"]
        == SOURCE
    )

    model = binding(
        tenant=site.tenant,
        model_ref="generated-eve",
        task=eve_task.TASK,
        immutable_revision=ea.EVE,
        account_or_host=spec["host_ref"],
    )
    assert ea.EVE_TASK == eve_task.TASK
    bound = mc.FitBound("USD", 25, 60, 12, 8)
    recipe = replace(FIXED, step_limit=8, evaluation_every_steps=1)
    request = fd.DispatchRequest(
        site.tenant,
        site.engagement,
        actor,
        spec["mandate_id"],
        run,
        "generated-evaluation",
        "a" * 64,
        lr.digest(plan.document()),
        model,
        plan.benchmark_ref,
        "generated-grant",
        spec["development_sha256"],
        frozenset(standing["model_fields"]),
        bound,
        recipe,
        "generated-license",
        "generated-capability",
    )
    # Generated qualification/routing ports. The tested port computes the actual intent and
    # the native dispatcher owns validation, SQLite serialization, budget check and charge.
    routing = Mock()
    routing.read.return_value = {
        "revision": request.evaluation_revision,
        "organization": site.tenant,
        "run_id": run,
        "mandate_ref": request.mandate_id,
        "outcome": "fit_eligible",
        "snapshot_ref": SOURCE,
        "recipe_selection": {
            "selected": {
                **recipe.as_json(),
                "model_ref": model.model_ref,
                "task": model.task,
                "capability_receipt_ref": request.capability_receipt_ref,
                "trial_limit": 1,
                "allowed_params": [],
            }
        },
    }
    routing.current_eligibility.return_value = {"eligible": True}
    backend = SimulatedBackend(time.time)
    grant = mc.Grant(
        actor,
        model,
        mc.Purpose.TRAINING,
        request.grant_revision,
        int(time.time()) + 600,
        request.fields,
        int(time.time()) + 600,
        bound,
        frozenset({request.benchmark_revision}),
    )
    preflight = mc.Preflight(backend, lambda *_: grant)
    snapshot = rr.AdmittedSnapshot(
        site.tenant,
        standing["workflow"],
        run,
        SOURCE,
        "generated-evidence",
        "generated-docs",
        int(time.time()),
    )

    def open_port():
        dispatcher = fd.FitDispatcher(
            ledger=MandateFitLedger(site.registry),
            mandates=site.registry,
            preflight=preflight,
            routing=routing,
            evidence=lambda _: snapshot,
            development=lambda _: (),
            worker_id="generated-worker",
        )
        return LearningFitLedger(
            dispatcher,
            actor=actor,
            client="generated-worker",
            resolve=lambda ref: request if ref == "learning-generated" else None,
        )

    intent = lr.FitIntent(
        site.tenant,
        request.mandate_id,
        plan.mandate_revision,
        SOURCE,
        plan.plan_ref,
        fd.model_digest(model),
        "learning-generated",
        request.evaluation_revision,
        bound.maximum_seconds,
    )
    now = int(time.time())
    spec.update(
        payer_ref=standing["payer"],
        scan_generation=generation,
        source_snapshot=SOURCE,
        starts_at=now - 1,
        deadline=now + 59,
        reservation_ref=fd.execution_id_for(
            fd.intent_key(
                site.tenant,
                plan.mandate_revision,
                SOURCE,
                request.plan_revision,
                intent.model_digest,
            )
        ),
        fit_intent_digest=fd.digest(
            fd._canonical_intent(request, plan.mandate_revision, SOURCE, standing["payer"])
        ),
    )

    def signed(**changes):
        changed = payload | {"reservation": spec | changes}
        private(
            site.directory / ea.CAP_FILE,
            sign(changed, sr.SPEND_MANDATE_PURPOSE, issuers.customer, issuers.operator),
        )

    actual_native_view = site.registry.dispatch_authority

    def simulated_paid_profile():
        # The public enrollment writer has no EVE paid profile yet. Inject only the generated
        # upstream authority response here, never a reservation or a production signing key.
        def qualified(*args, **kwargs):
            result = actual_native_view(*args, **kwargs)
            return result | {
                "profile": model.model_ref,
                "caps": result["caps"] | {"max_cost_cents": 25},
            }

        monkeypatch.setattr(site.registry, "dispatch_authority", qualified)

    def counts():
        with site.registry._db(write=False) as db:
            return tuple(
                db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for table in ("dispatch_fits", "dispatch_aliases", "dispatch_events")
            )

    signed()
    return SimpleNamespace(
        open=open_port,
        intent=intent,
        spec=spec,
        site=site,
        ledger=ledger,
        authority=authority,
        click=click,
        scan=scan,
        signed=signed,
        simulated_paid_profile=simulated_paid_profile,
        counts=counts,
        backend=backend,
        preflight=preflight,
        payload=payload,
    )


def test_generated_paid_reservation_is_durable_and_never_submits(producer):
    p = producer
    p.simulated_paid_profile()
    assert p.open().lookup(p.intent) is None and p.counts() == (0, 0, 0)
    first = p.open().reserve(p.intent, operation_key="first")
    assert first.reservation_ref == p.spec["reservation_ref"]
    assert p.open().lookup(p.intent) == first
    assert p.open().reserve(p.intent, operation_key="first") == first
    assert p.open().reserve(p.intent, operation_key="retry") == first
    entry = p.ledger.get(first.reservation_ref)
    assert p.counts() == (1, 2, 1) and entry.execution.charged_minor_units == 25
    assert entry.execution.stage == fd.Stage.RESERVED and entry.execution.submissions == 0
    assert entry.record["intent_digest"] == p.spec["fit_intent_digest"]
    assert p.backend.jobs_created() == 0
    with p.authority.current(ea.scope_from(p.spec), write=False) as current:
        assert p.authority.proposed_run(current)
    with p.scan.db() as db:
        assert db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
    p.click("done_for_now")
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="parked-retry")
    assert p.counts() == (1, 2, 1)


def test_real_zero_budget_native_enrollment_cannot_reserve_a_paid_eve_fit(producer):
    p = producer
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="no-native-paid-profile")
    assert p.counts() == (0, 0, 0) and p.backend.jobs_created() == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("fit_intent_digest", "0" * 64),
        ("payer_ref", "another-payer"),
        ("max_cents", 26),
        ("host_ref", "another-host"),
        ("development_sha256", "0" * 64),
        ("scan_generation", 2),
        ("source_snapshot", "e" * 64),
        ("reservation_ref", "other"),
    ],
)
def test_changed_signed_authority_cannot_charge(producer, field, value):
    p = producer
    p.simulated_paid_profile()
    p.signed(**{field: value})
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="wrong-signed-request")
    assert p.counts() == (0, 0, 0) and p.backend.jobs_created() == 0


def test_park_between_preflight_and_native_charge_is_atomic(producer, monkeypatch):
    p = producer
    p.simulated_paid_profile()
    prepare = p.preflight.prepare

    def park(*args):
        estimate = prepare(*args)
        p.click("done_for_now")
        return estimate

    monkeypatch.setattr(p.preflight, "prepare", park)
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="parked-in-preflight")
    assert p.counts() == (0, 0, 0) and p.backend.jobs_created() == 0


@pytest.mark.parametrize("event", ["cancel_requested", "submitting", "hold_reason"])
def test_replay_checks_the_entry_returned_by_native_ledger(producer, monkeypatch, event):
    p = producer
    p.simulated_paid_profile()
    allocated = p.open().reserve(p.intent, operation_key="same")
    reserve = MandateFitLedger.reserve

    def race(native, record, **kwargs):
        # Another actor transitions the real row after the dispatcher's preliminary get.
        prior = native.get(allocated.reservation_ref)
        submitting = native.transition(
            prior.execution_id,
            version=prior.execution.version,
            execution=replace(prior.execution, stage=fd.Stage.SUBMITTING),
            event="generated-dispatch",
        )
        if event != "submitting":
            changes = (
                {"cancel_requested": True}
                if event == "cancel_requested"
                else {"hold_reason": "on_hold"}
            )
            native.transition(
                prior.execution_id,
                version=submitting.execution.version,
                execution=replace(submitting.execution, stage=fd.Stage.RESERVED, **changes),
                event="generated-reconciliation",
            )
        return reserve(native, record, **kwargs)

    monkeypatch.setattr(MandateFitLedger, "reserve", race)
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="same")
    assert p.counts() == (1, 1, 2 if event == "submitting" else 3)
    assert p.backend.jobs_created() == 0
    with pytest.raises(lr.LedgerHold):
        p.open().lookup(p.intent)


@pytest.mark.parametrize(
    "condition", ["missing", "unsigned", "verified-without-scan", "expired", "withdrawn"]
)
def test_producer_needs_current_endorsements_selection_and_scan(producer, condition):
    p = producer
    p.simulated_paid_profile()
    if condition == "missing":
        (p.site.directory / ea.CAP_FILE).unlink()
    elif condition == "unsigned":
        import json

        private(p.site.directory / ea.CAP_FILE, json.dumps(p.payload).encode())
    elif condition == "verified-without-scan":
        del p.spec["source_snapshot"], p.spec["scan_generation"]
        p.signed()
    elif condition == "expired":
        now = int(time.time())
        p.signed(starts_at=now - 30, deadline=now - 1)
    else:
        p.site.registry.withdraw(p.spec["mandate_id"], actor=p.spec["reviewer"])
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="held")
    assert p.counts() == (0, 0, 0) and p.backend.jobs_created() == 0


def test_same_native_intent_keeps_original_protected_split_and_image(producer, monkeypatch):
    p = producer
    p.simulated_paid_profile()
    prepare = p.preflight.prepare

    def replace_image(*args):
        estimate = prepare(*args)
        p.signed(image_id="sha256:" + "e" * 64)
        return estimate

    monkeypatch.setattr(p.preflight, "prepare", replace_image)
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="changed-image")
    assert p.counts() == (0, 0, 0)
    monkeypatch.setattr(p.preflight, "prepare", prepare)
    p.signed()
    p.open().reserve(p.intent, operation_key="first")
    p.signed(protected_sha256="7" * 64)
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="other-split")
    with pytest.raises(lr.LedgerHold):
        p.open().lookup(p.intent)
    with pytest.raises(ValueError):
        with p.authority.current(ea.scope_from(p.spec), write=False):
            pytest.fail("a reserved image or protected split cannot move")
    assert p.counts() == (1, 1, 1) and p.backend.jobs_created() == 0


def test_competing_legacy_reservation_without_signed_commitment_is_never_returned(
    producer, monkeypatch
):
    p = producer
    p.simulated_paid_profile()
    reserve = MandateFitLedger.reserve

    def legacy_wins(native, record, **kwargs):
        legacy = {k: v for k, v in record.items() if k != "eve_proposal_digest"}
        reserve(
            native,
            legacy,
            client="generated-legacy",
            operation_key="first",
            recheck=kwargs["recheck"],
        )
        return reserve(native, record, **kwargs)

    monkeypatch.setattr(MandateFitLedger, "reserve", legacy_wins)
    with pytest.raises(lr.LedgerHold):
        p.open().reserve(p.intent, operation_key="raced")
    entry = p.ledger.get(p.spec["reservation_ref"])
    assert "eve_proposal_digest" not in entry.record
    assert p.counts()[0] == 1 and entry.execution.charged_minor_units == 25
    with pytest.raises(lr.LedgerHold):
        p.open().lookup(p.intent)
    assert p.backend.jobs_created() == 0
