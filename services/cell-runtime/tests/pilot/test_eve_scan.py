"""Generated source intake, installed watcher and native priced approval fence."""

import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from opentour_cell.pilot import (
    autonomous_cycle,
    cycle_worker,
    eve_authority,
    eve_scan,
    live_authority,
    source_intake,
)
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot.eve_exchange import digest
from opentour_cell.pilot.slack_adapter import Journal, _json
from test_autonomous_cycle import Customer
from test_eve_authority import approved, private  # noqa: F401
from test_learning_runs import DELEGATE, MANDATE, OWNER, WORKFLOW, Site
from test_signed_records import kit, sign, stamp  # noqa: F401
from test_source_intake import Sample


@pytest.fixture
def watcher(approved):  # noqa: F811
    site, issuer, ledger, authority, payload = approved
    spec = payload["reservation"]
    scope = {
        k: spec[k]
        for k in (
            "tenant",
            "engagement_id",
            "workspace",
            "channel",
            "reviewer",
            "workflow",
            "mandate_id",
        )
    }
    scope.update(
        profile_version="1.0",
        kind="eve_source_discovery",
        connection_revision="1" * 64,
        issued_at=stamp(-60),
        not_after=stamp(600),
    )
    private(
        site.directory / eve_scan.DISCOVERY_FILE,
        sign(scope, sr.GRANT_PURPOSE, issuer.customer, issuer.operator),
    )
    service = eve_scan.EveScanService(
        site.directory, site.tenant, spec["workspace"], spec["channel"]
    )
    journal = Journal(
        site.directory / "slack-pilot.sqlite3",
        _json([site.tenant, spec["workspace"], "AFIX", spec["channel"], str(site.directory)]),
    )

    def click(action):
        revision = service.status(spec["reviewer"])["revision"]
        key = journal.opaque(
            "eve_scan",
            [site.tenant, spec["workspace"], spec["channel"], spec["reviewer"], action, revision],
        )
        return service.act(spec["reviewer"], action, revision, key)

    return service, click, site, issuer, ledger, authority, payload


@pytest.mark.parametrize("approved", [("b" * 64, "b" * 64)], indirect=True)
def test_normal_entry_waits_coalesces_and_fences_native_paid_start(watcher, monkeypatch, capsys):
    scanner, click, site, issuer, ledger, authority, payload = watcher
    spec = payload["reservation"]
    scope = eve_authority.scope_from(spec)
    config = site.directory / "cycle.json"
    private(config, b"{}")
    monkeypatch.setattr(autonomous_cycle, "cycle_once", lambda *_: pytest.fail("legacy fit"))
    monkeypatch.setattr(cycle_worker, "learning_tick", lambda *_: pytest.fail("legacy scheduler"))
    snapshots = []

    def intake(*args):
        snapshots.append("a" * 64 if len(snapshots) < 2 else "b" * 64)
        return snapshots[-1]

    monkeypatch.setattr(eve_scan, "discover_sources", intake)

    def tick():
        result = cycle_worker.run(
            site.directory, site.tenant, config, 300, once=True, stopped=threading.Event()
        )
        return result, json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    def stage(source, generation):
        spec.update(source_snapshot=source, scan_generation=generation)
        private(
            site.directory / eve_authority.CAP_FILE,
            sign(payload, sr.SPEND_MANDATE_PURPOSE, issuer.customer, issuer.operator),
        )

    def claim():
        with authority.current(scope, write=True) as grant:
            authority.claim(grant)

    assert tick()[1]["state"] == "ready" and snapshots == []
    g = click("start_scan")["generation"]
    assert tick()[1]["source_revision"] == "a" * 64
    assert tick()[1]["state"] == "watching" and len(snapshots) == 1
    stage("a" * 64, g)
    with pytest.raises(ValueError):
        claim()
    assert click("done_for_now")["state"] == "parked"
    assert tick()[1]["state"] == "parked" and len(snapshots) == 1
    with pytest.raises(ValueError):
        claim()
    assert ledger.get(spec["reservation_ref"]).execution.stage == fd.Stage.RESERVED
    next_g = click("start_scan")["generation"]
    assert tick()[1]["source_revision"] == "a" * 64
    with pytest.raises(ValueError):
        claim()
    stage("a" * 64, next_g)
    click("another_scan")
    assert tick()[1]["source_revision"] == "b" * 64
    with pytest.raises(ValueError):
        claim()
    stage("b" * 64, next_g)
    with authority.current(scope, write=False) as current:
        assert current.can_control
        proposed = authority.proposed_run(current)
        assert proposed == eve_authority.run_ref(spec["reservation_ref"], spec)
    with scanner.db() as db:
        assert db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
    assert ledger.get(spec["reservation_ref"]).execution.stage == fd.Stage.RESERVED
    claim()
    claim()
    entry = ledger.get(spec["reservation_ref"]).execution
    assert (
        entry.submissions == 1 and entry.stage == fd.Stage.SUBMITTING and entry.job_ref == proposed
    )
    with pytest.raises(ValueError):
        scanner.check_proposal(spec | {"reservation_ref": "another-job"}, claim=True)
    with scanner.db() as db:
        assert db.execute("SELECT count(*) FROM seen").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 1
    (site.directory / eve_scan.DISCOVERY_FILE).unlink()
    assert tick()[0] == 2 and len(snapshots) == 3


@pytest.mark.parametrize("approved", [("a" * 64, "b" * 64), ("b" * 64, "a" * 64)], indirect=True)
def test_frozen_plan_and_native_reservation_must_both_match_observed_source(watcher):
    scanner, click, site, issuer, ledger, authority, payload = watcher
    spec = payload["reservation"]
    generation = click("start_scan")["generation"]
    row = scanner.tick(site.directory / "cycle.json", 300, lambda *_: "b" * 64)
    assert row["source_revision"] == "b" * 64
    spec.update(source_snapshot=row["source_revision"], scan_generation=generation)
    private(
        site.directory / eve_authority.CAP_FILE,
        sign(payload, sr.SPEND_MANDATE_PURPOSE, issuer.customer, issuer.operator),
    )
    with pytest.raises(ValueError):
        with authority.current(eve_authority.scope_from(spec), write=True) as grant:
            authority.claim(grant)
    assert ledger.get(spec["reservation_ref"]).execution.stage == fd.Stage.RESERVED


def test_done_during_read_fences_result_across_worker_restart(watcher):
    scanner, click, site, _, ledger, _, payload = watcher
    click("start_scan")

    def in_flight(*args):
        assert click("done_for_now")["state"] == "parked"
        return "e" * 64

    assert scanner.tick(site.directory / "cycle.json", 300, in_flight)["state"] == "parked"
    spec = payload["reservation"]
    restarted = eve_scan.open_eve_scan_service(
        site.directory, site.tenant, spec["workspace"], spec["channel"]
    )
    assert restarted.status(spec["reviewer"])["source_revision"] is None
    assert (
        restarted.tick(site.directory / "cycle.json", 300, lambda *_: pytest.fail("parked"))[
            "state"
        ]
        == "parked"
    )
    assert ledger.get(spec["reservation_ref"]).execution.submissions == 0


def test_private_native_stdio_reader_binds_trace_and_correction_without_dispatch(
    tmp_path, monkeypatch
):
    site = Customer(tmp_path, real_reader=True)
    scope = {
        "workflow": site.scope["workflow"],
        "engagement_id": site.eng,
        "mandate_id": site.mandate,
        "connection_revision": site.agreement["connection_revision"],
    }
    monkeypatch.setattr(
        autonomous_cycle, "_execute", lambda *_: pytest.fail("source scan did a fit")
    )
    revision = eve_scan.discover_sources(site.owner, site.org, site.owner / "cycle.json", scope)
    assert isinstance(revision, str) and len(revision) == 64
    assert (
        eve_scan.discover_sources(site.owner, site.org, site.owner / "cycle.json", scope)
        == revision
    )
    assert site.ledger.inspect(site.mandate, actor=site.delegate)["cumulative_runs"] == 1
    with pytest.raises(ValueError):
        eve_scan.discover_sources(
            site.owner,
            site.org,
            site.owner / "cycle.json",
            scope | {"connection_revision": digest("other")},
        )


@pytest.fixture
def public_freeze_scan(tmp_path, kit, monkeypatch):  # noqa: F811
    connector = "generated-source"
    site = Site(
        tmp_path,
        tenant="generated-co",
        field="account",
        trace_source="trace-export",
        correction_source="accountant-ledger",
        connectors=[connector],
        fields=["description"],
    )
    site.authorize(eve_scan.SELECTION.removesuffix(".json"))
    sample = Sample(site.directory)
    source_revision = "f" * 64
    location = site.directory / "workplace-snapshots" / source_revision
    location.parent.mkdir(mode=0o700)
    location.mkdir(mode=0o700)
    sample.traces, sample.outcomes = location / "trace.jsonl", location / "correction.jsonl"
    sample.g.update(workflow=WORKFLOW, owner_id=OWNER, expires_at=site.receipt["expires_at"])
    for row in sample.t + sample.o:
        row["workflow"] = WORKFLOW
    sample.save()
    mandate = site.receipt["scope"]
    admitted = site.registry.authorize_source(
        MANDATE,
        {
            **{
                key: sample.g[key]
                for key in (
                    "workflow",
                    "field",
                    "trace_source",
                    "correction_source",
                    "trace_sha256",
                    "correction_sha256",
                )
            },
            "connector": connector,
            "fields": sample.g["permitted_features"],
            "source_revision": source_revision,
            "rows": len(sample.t) + len(sample.o),
        },
        actor=DELEGATE,
    )
    sample.grant = site.directory / f"cycle-source-{admitted['run_id']}.json"
    sample.g.update(
        delegation={
            "authority_kind": "standing_customer_mandate",
            "run_id": admitted["run_id"],
            "delegate": DELEGATE,
        },
        training_attestation=admitted["training_attestation"],
        training_expires_at=mandate["expires_at"],
    )
    sample.save()

    spec = {
        "profile_version": "1.0",
        "kind": "eve_source_discovery",
        "tenant": site.tenant,
        "engagement_id": site.engagement,
        "workspace": "T-FIXTURE",
        "channel": "C-FIXTURE",
        "reviewer": OWNER,
        "workflow": WORKFLOW,
        "mandate_id": MANDATE,
        "connection_revision": "1" * 64,
        "issued_at": stamp(-60),
        "not_after": stamp(600),
    }
    registry = kit.registry()
    private(site.directory / eve_authority.REGISTRY_FILE, registry)
    sr.PilotVerifier(registry).pin_customer_anchor(kit.enrolment(engagement_id=site.engagement))
    private(
        site.directory / eve_scan.DISCOVERY_FILE,
        sign(spec, sr.GRANT_PURPOSE, kit.customer, kit.operator),
    )
    scanner = eve_scan.EveScanService(
        site.directory, site.tenant, spec["workspace"], spec["channel"]
    )
    journal = Journal(
        site.directory / "slack-pilot.sqlite3",
        _json([site.tenant, spec["workspace"], "AFIX", spec["channel"], str(site.directory)]),
    )

    def click(action):
        revision = scanner.status(OWNER)["revision"]
        key = journal.opaque(
            "eve_scan", [site.tenant, spec["workspace"], spec["channel"], OWNER, action, revision]
        )
        return scanner.act(OWNER, action, revision, key)

    # The provider and live-source permission boundary are generated. Preserve the actual
    # signed scanner, native source receipt, exports, sealed intake, and custody locks.
    private(
        site.directory / "cycle.json",
        json.dumps({"engagement": site.engagement, "mandate_id": MANDATE}).encode(),
    )
    monkeypatch.setattr(eve_scan, "PUBLIC_EVE_ENGAGEMENT", site.engagement)
    monkeypatch.setattr(eve_scan, "PUBLIC_EVE_MANDATE", MANDATE)
    monkeypatch.setattr(
        autonomous_cycle,
        "_context",
        Mock(
            return_value=(
                site.store,
                site.registry,
                mandate,
                {"connection_revision": spec["connection_revision"]},
                site.directory / "connection.json",
            )
        ),
    )
    admit = Mock(
        return_value=(
            admitted,
            {
                "snapshot_revision": source_revision,
                "trace_path": str(sample.traces),
                "correction_path": str(sample.outcomes),
            },
            sample.grant,
        )
    )
    monkeypatch.setattr(autonomous_cycle, "_admit", admit)
    monkeypatch.setattr(autonomous_cycle, "_execute", lambda *_: pytest.fail("generic cycle"))
    live = SimpleNamespace(
        can_inspect=True, engagement_epoch=site.engagement, dataset_ref=sample.g["dataset_id"]
    )

    @contextmanager
    def guard(self, actor, workflow):
        assert actor.actor == OWNER and workflow == WORKFLOW
        yield live

    monkeypatch.setattr(live_authority.PrivateLiveAuthority, "guard", guard)

    @contextmanager
    def source_guard(directory, organization, workflow, *, connection_revision):
        assert directory == site.directory and organization == site.tenant
        assert workflow == WORKFLOW and connection_revision == spec["connection_revision"]
        yield

    monkeypatch.setattr(live_authority, "public_eve_source_guard", source_guard)
    click("start_scan")
    current = scanner.tick(site.directory / "cycle.json", 300)
    assert current["state"] == "watching" and current["source_revision"] == source_revision
    command = [
        "--store",
        str(site.store.path),
        "--organization",
        site.tenant,
        "freeze-public",
        "--workspace",
        spec["workspace"],
        "--channel",
        spec["channel"],
        "--actor",
        OWNER,
        "--scan-generation",
        str(current["generation"]),
        "--source-revision",
        source_revision,
    ]
    return site, sample, spec, click, command, admit, live


def test_installed_public_freeze_emits_native_intake_without_categorical_confirmation(
    public_freeze_scan, capsys
):
    site, _, _, _, command, admit, _ = public_freeze_scan
    capsys.readouterr()
    assert source_intake.main(command[: command.index("--scan-generation")]) == 0
    frozen = json.loads(capsys.readouterr().out)
    assert set(frozen) == {"intake_revision"}
    proof = source_intake.check_current_intake(
        site.directory, site.tenant, site.engagement, frozen["intake_revision"]
    )
    assert proof["training_authorized"] and not proof["confirmed_recurring_error"]
    assert proof["development_count"] == proof["protected_count"] == 3
    assert source_intake.main(command) == 0
    assert json.loads(capsys.readouterr().out) == frozen
    admit.assert_called_once()


@pytest.mark.parametrize(
    "change", ["generation", "source", "partial", "withdrawal", "scope", "concurrent_park"]
)
def test_public_freeze_holds_stale_or_unauthorized_native_handoff(
    public_freeze_scan, capsys, monkeypatch, change
):
    site, sample, spec, click, command, admit, live = public_freeze_scan
    if change == "generation":
        command[command.index("--scan-generation") + 1] = "2"
    elif change == "source":
        command[-1] = "d" * 64
    elif change == "partial":
        del command[-2:]
    elif change == "withdrawal":
        source_intake.withdraw_intake(site.store, sample.g["training_attestation"])
    elif change == "scope":
        live.dataset_ref = "unapproved-dataset"
    else:
        read = eve_scan._read
        handoff = eve_scan._handoff_path(site.directory, spec, command[-1])

        def read_then_park(path, size):
            data = read(path, size)
            if path == handoff:
                assert click("done_for_now")["state"] == "parked"
            return data

        monkeypatch.setattr(eve_scan, "_read", read_then_park)
    capsys.readouterr()
    assert source_intake.main(command) == 1
    held = capsys.readouterr()
    assert held.out == "" and held.err == "eve_public_source_freeze_held\n"
    assert list(site.directory.glob("source-intake-*.json")) == []
    assert list(site.directory.glob("eve-public-frozen-*.json")) == []
    admit.assert_called_once()
