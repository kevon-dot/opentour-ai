"""Generated-only entry, price, artifact and reserve handoff tests."""

import hashlib
import json
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from opentour_cell.pilot import eve_authority as ea
from opentour_cell.pilot import eve_reservation_entry as entry
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import model_connector as mc
from opentour_cell.pilot import source_intake


def stamp(second):
    return datetime.fromtimestamp(second, UTC).isoformat()


@pytest.fixture
def proposal():
    now = int(time.time())
    draft = {
        "schema_version": entry.DRAFT_SCHEMA,
        "intake_revision": "a" * 64,
        "development_sha256": "b" * 64,
        "protected_sha256": "c" * 64,
        "incumbent_ref": "generated-incumbent",
        "benchmark_ref": "generated-benchmark",
        "baseline_ref": "generated-baseline",
        "evaluation_id": "generated-evaluation",
        "evaluation_revision": "d" * 64,
        "grant_revision": "generated-grant",
        "license_ref": "generated-license",
        "capability_receipt_ref": "generated-capability",
        "recipe": {
            "recipe": ["generated-eve", 1],
            "validation_split": "generated-development",
            "metric": "loss",
            "direction": "minimize",
            "stopping_rule": fd.FIXED_STEPS,
            "step_limit": 8,
            "evaluation_every_steps": 1,
            "min_improvement": 0,
            "patience": 1,
            "fit_count": 1,
            "fixed_length_fallback": False,
        },
        "host_ref": "generated-host",
        "region": "us-central1",
        "credential_ref": "generated-local",
        "image_id": "sha256:" + "e" * 64,
        "issued_at": stamp(now - 10),
        "not_after": stamp(now + 120),
        "starts_at": now - 1,
        "deadline": now + 59,
        "max_cents": 25,
        "hourly_cents": 500,
        "max_rows": 1,
    }
    ctx = entry.NativeSource(
        {
            "tenant": "generated-tenant",
            "reviewer": "generated-owner",
            "workspace": "generated-team",
            "channel": "generated-channel",
            "workflow": "generated-workflow",
            "authority_revision": "7" * 64,
        },
        {
            "source_revision": "1" * 64,
            "delegate": "generated-delegate",
            "run_id": "generated-run",
        },
        {
            "mandate_revision": "2" * 64,
            "profile": entry.PROFILE,
            "owner_id": "generated-owner",
            "delegate": "generated-delegate",
            "trainer": "generated-trainer",
            "payer": "generated-payer",
            "expires_at": now + 120,
            "caps": {
                "max_fits": 1,
                "max_cost_cents": 1000,
                "max_seconds_per_fit": 14400,
                "max_total_seconds": 14400,
                "max_rows_per_run": 4,
            },
        },
        "generated-dataset",
        "3" * 64,
        1,
        1,
    )
    binding = mc.ModelBinding(
        "generated-tenant",
        entry.PROFILE,
        ea.EVE,
        ea.EVE_TASK,
        "eve-question-evidence-v1",
        "eve-answer-citations-v1",
        "generated-preprocessing",
        mc.Route.LOCAL,
        "generated-host",
        draft["region"],
        draft["credential_ref"],
    )
    return draft, ctx, binding, now


def test_prepare_exact_identity_and_scope(proposal):
    draft, ctx, binding, now = proposal
    item = entry._prepare_request(entry._draft(draft), ctx, binding, now)
    assert entry._prepare_request(draft, ctx, binding, now + 1) == item
    spec = item.spend["reservation"]
    assert spec["plan_ref"] == item.plan.plan_ref
    assert spec["reservation_ref"] == fd.execution_id_for(
        fd.intent_key(
            ctx.discovery["tenant"],
            item.plan.mandate_revision,
            ctx.receipt["source_revision"],
            item.dispatch.plan_revision,
            fd.model_digest(binding),
        )
    )
    assert spec["fit_intent_digest"] == fd.digest(
        fd._canonical_intent(
            item.dispatch,
            item.plan.mandate_revision,
            ctx.receipt["source_revision"],
            ctx.authority["payer"],
        )
    )
    assert ea.scope_from(spec).dataset_revision == ctx.dataset_revision
    assert ea.parse_grant(item.spend, now).max_cents == 25
    assert item.dispatch.fields == entry.HOST_FIELDS
    other = entry._prepare_request(
        draft, replace(ctx, receipt=ctx.receipt | {"source_revision": "9" * 64}), binding, now
    )
    assert other.plan.plan_ref != item.plan.plan_ref
    assert other.spend["reservation"]["reservation_ref"] != spec["reservation_ref"]


@pytest.mark.parametrize(
    "edits",
    [
        {"max_cents": 1001},
        {"hourly_cents": 1900},
        {"deadline": 0},
        {"host_ref": "generated-wrong-host"},
        {"max_rows": 5},
    ],
)
def test_invalid_quote_or_bound_holds(proposal, edits):
    draft, ctx, binding, now = proposal
    with pytest.raises(ValueError):
        entry._prepare_request(draft | edits, ctx, binding, now)


def test_refuses_swapped_identity_and_more_than_one_fit(proposal):
    draft, ctx, binding, now = proposal
    for authority in (
        ctx.authority | {"trainer": ctx.authority["delegate"]},
        ctx.authority | {"caps": ctx.authority["caps"] | {"max_fits": 2}},
    ):
        with pytest.raises(entry.ReservationHeld, match="eve_public_fit_outside_authority"):
            entry._prepare_request(draft, replace(ctx, authority=authority), binding, now)


def _private_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)


def test_artifact_rehash_and_protected_overlap(tmp_path):
    root = tmp_path.resolve()
    root.chmod(0o700)
    folder = root / "eve-host-inputs"
    folder.mkdir(mode=0o700)

    def artifact(value):
        raw = json.dumps(value).encode()
        checksum = hashlib.sha256(raw).hexdigest()
        path = folder / f"{checksum}.json"
        _private_json(path, value)
        return path, checksum

    row = {
        "case_ref": "b" * 64,
        "family_ref": "c" * 64,
        "messages": [
            dict(role="system", content="generated rules"),
            dict(role="user", content="generated question"),
        ],
        "answer": "generated answer",
    }
    path, development = artifact([row])
    wrong_split, protected = artifact(
        {
            "case_refs": ["4" * 64],
            "family_refs": ["5" * 64],
            "prompt_digests": ["6" * 64],
        }
    )
    draft = {"development_sha256": development, "protected_sha256": protected, "max_rows": 1}
    entry._checked_inputs(root, draft, 1)
    _, overlapping = artifact(
        {
            "case_refs": ["4" * 64],
            "family_refs": [row["family_ref"]],
            "prompt_digests": ["6" * 64],
        }
    )
    with pytest.raises(entry.ReservationHeld, match="eve_fit_artifact_changed"):
        entry._checked_inputs(root, draft | {"protected_sha256": overlapping}, 1)
    _private_json(path, [row | {"answer": "generated tamper"}])
    with pytest.raises(entry.ReservationHeld, match="eve_fit_artifact_changed"):
        entry._checked_inputs(root, draft, 1)
    assert wrong_split.exists()


def test_cli_prepares_once_and_holds_without_port(tmp_path, proposal, monkeypatch, capsys):
    directory = tmp_path.resolve()
    directory.chmod(0o700)
    item = entry._prepare_request(*proposal)
    monkeypatch.setattr(entry, "prepare", Mock(return_value=item))
    monkeypatch.setattr(
        entry, "_exact_grant", Mock(return_value=ea.parse_grant(item.spend, time.time()))
    )
    publish = Mock()
    monkeypatch.setattr(entry.lr, "publish_plan", publish)
    args = [
        "--directory",
        str(directory),
        "--draft",
        str(directory / "draft.json"),
        "--organization",
        "generated-tenant",
        "--workspace",
        "generated-team",
        "--channel",
        "generated-channel",
        "--owner",
        "generated-owner",
    ]
    assert entry.main(["prepare", *args]) == 0
    path = directory / "eve-reservation-spend-request.json"
    assert json.loads(path.read_bytes()) == item.spend
    assert path.stat().st_mode & 0o777 == 0o600
    assert entry.main(["prepare", *args]) == 0
    assert entry.main(["reserve", *args]) == 2
    assert "eve_native_admission_port_unavailable" in capsys.readouterr().out
    publish.assert_not_called()
    _private_json(path, {"tampered": True})
    assert entry.main(["prepare", *args]) == 2
    assert json.loads(path.read_bytes()) == {"tampered": True}


def test_reserve_rechecks_before_sealing_and_calls_only_fixed_reservation(
    tmp_path,
    proposal,
    monkeypatch,
):
    item = entry._prepare_request(*proposal)
    changed = replace(item, plan=replace(item.plan, source_revision="9" * 64))
    grant = ea.parse_grant(item.spend, time.time())
    signed = Mock(return_value=grant)
    monkeypatch.setattr(entry, "_exact_grant", signed)
    port = Mock(
        mandates=SimpleNamespace(
            directory=tmp_path, organization=item.plan.tenant, engagement=entry.ENGAGEMENT
        )
    )
    gate = Mock(return_value=port)
    monkeypatch.setattr(ea, "reservation_dispatcher", gate)
    publish = Mock()
    monkeypatch.setattr(entry.lr, "publish_plan", publish)
    residual = entry.ResidualBinding(
        item.intake_revision,
        item.authority_revision,
        grant.spec["source_snapshot"],
        grant.spec["scan_generation"],
        item.dispatch.evaluation_revision,
        grant.spec["development_sha256"],
        grant.spec["protected_sha256"],
        grant.spec["host_ref"],
        grant.spec["image_id"],
    )
    factory = Mock(return_value=entry.Admission(port, residual))
    with pytest.raises(entry.ReservationHeld, match="eve_preparation_changed"):
        entry.reserve(tmp_path, Mock(side_effect=[item, changed]), factory)
    publish.assert_not_called()
    port.reserve_only.assert_not_called()
    signed.side_effect = entry.ReservationHeld("eve_signed_spend_changed")
    factory.reset_mock()
    with pytest.raises(entry.ReservationHeld, match="eve_signed_spend_changed"):
        entry.reserve(tmp_path, lambda: item, factory)
    factory.assert_not_called()
    publish.assert_not_called()
    signed.side_effect = None
    assert entry.reserve(tmp_path, lambda: item, factory) == port.reserve_only.return_value
    publish.assert_called_once_with(tmp_path, item.plan, replace_existing=False)
    port.reserve_only.assert_called_once_with(
        item.dispatch,
        client="public-eve-reservation",
        operation_key=grant.reservation_ref,
        expected_id=grant.reservation_ref,
    )
    port.advance.assert_not_called()
    publish.reset_mock()
    port.reserve_only.reset_mock()
    factory.return_value = entry.Admission(port, replace(residual, protected_sha256="9" * 64))
    with pytest.raises(entry.ReservationHeld, match="eve_authenticated_residual_scope_changed"):
        entry.reserve(tmp_path, lambda: item, factory)
    publish.assert_not_called()
    port.reserve_only.assert_not_called()


def test_exact_grant_checks_independent_full_payload(tmp_path, proposal, monkeypatch):
    item = entry._prepare_request(*proposal)
    read = Mock(side_effect=[b"generated-registry", b"generated-signed-record"] * 2)
    monkeypatch.setattr(entry, "_read", read)
    verifier = Mock()
    verify = verifier.return_value.verify
    verify.return_value = item.spend | {"not_after": stamp(int(time.time()) + 180)}
    monkeypatch.setattr(entry.sr, "PilotVerifier", verifier)
    with pytest.raises(entry.ReservationHeld, match="eve_signed_spend_changed"):
        entry._exact_grant(tmp_path, item)
    verify.return_value = item.spend
    assert entry._exact_grant(tmp_path, item) == ea.parse_grant(item.spend, time.time())
    verifier.assert_called_with(b"generated-registry")
    verify.assert_called_with(b"generated-signed-record", entry.sr.SPEND_MANDATE_PURPOSE)


def test_existing_watcher_reads_do_not_create_or_repair_scan_state(tmp_path):
    directory = tmp_path.resolve()
    directory.chmod(0o700)
    args = (directory, "generated-tenant", "generated-team", "generated-channel")
    storage = directory / "eve-discovery"
    with pytest.raises(FileNotFoundError):
        entry.EveScanService(*args, existing_only=True)
    assert not storage.exists()
    storage.mkdir(mode=0o700)
    service = entry.EveScanService(*args, existing_only=True)
    path = storage / "scan.sqlite3"
    with pytest.raises(ValueError, match="eve_scan_unavailable"), service.read_db():
        pytest.fail("a missing DB was opened")
    assert not path.exists()

    path.touch(mode=0o600)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE invalid_fixture(v TEXT)")
    prior = path.read_bytes()
    with pytest.raises(sqlite3.OperationalError), service.read_db() as connection:
        service.existing_row(connection, "absent")
    assert path.read_bytes() == prior

    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE watch(binding TEXT PRIMARY KEY)")
    prior = path.read_bytes()
    with pytest.raises(ValueError, match="eve_scan_unavailable"), service.read_db() as connection:
        service.existing_row(connection, "absent")
    assert path.read_bytes() == prior
    assert [item.name for item in storage.iterdir()] == [path.name]


def test_second_plan_cannot_replace_a_sealed_current_plan(tmp_path, proposal, monkeypatch):
    directory = tmp_path.resolve()
    directory.chmod(0o700)
    item = entry._prepare_request(*proposal)
    newer = replace(item.plan, source_revision="9" * 64)
    monkeypatch.setattr(entry.lr, "_key", Mock(return_value="2" * 64))
    path = entry.lr.plan_record_path(directory, item.plan.tenant, item.plan.workflow_ref)
    assert entry.lr.publish_plan(directory, item.plan, replace_existing=False) == item.plan.plan_ref
    before = path.read_bytes()
    assert entry.lr.publish_plan(directory, item.plan, replace_existing=False) == item.plan.plan_ref
    with pytest.raises(entry.lr.LearningRunError, match="published_learning_plan_conflict"):
        entry.lr.publish_plan(directory, newer, replace_existing=False)
    assert before == path.read_bytes()


def _host_probe(proposal, *, flex_window=None):
    from opentour_cell.pilot import eve_public_admission as live

    draft, context, binding, now = proposal
    if flex_window:
        draft = draft | {"max_cents": 1000, "hourly_cents": 350}
    tokenizer, template = live._TOKENIZER, live._TEMPLATE
    host_ref = "gce-1234567890123"
    fingerprint = (
        "eve-fp:" + live.eve_task.digest(["sha256:" + tokenizer, "sha256:" + template])[7:]
    )
    item = entry._prepare_request(
        draft | {"host_ref": host_ref},
        context,
        replace(binding, account_or_host=host_ref, preprocessing_revision=fingerprint),
        now,
    )
    spec = item.spend["reservation"]
    observation = {
        **{field: spec[field] for field in live._PRICE},
        "project": "generated-eve-pilot",
        "zone": "us-central1-a",
        "instance_id": "1234567890123",
        "host_ref": host_ref,
        "status": "RUNNING",
        "provisioning_model": "SPOT",
        "machine_type": "a2-ultragpu-1g",
        "service_accounts": [],
        "ssh_host_sha256": "SHA256:" + "K" * 43,
        "termination_action": "DELETE",
        "provider_created_at": now - 5,
        "provider_deadline": now + 65,
        "observed_at": now - 1,
        "gpu_model": "NVIDIA A100-SXM4-80GB",
        "gpu_memory_mib": 81920,
        "driver": "580.65.06",
        "cuda": "13.0",
        "free_disk_bytes": 150_000_000_000,
        "model_revision": ea.EVE,
        "model_sha256": live._MODEL,
        "tokenizer_sha256": tokenizer,
        "template_sha256": template,
        "image_manifest_sha256": "4" * 64,
        "image_id": spec["image_id"],
        "network_isolated": True,
        "model_readonly": True,
        "trainer_ready": True,
        "estimated_all_in_cents": 20,
        "capability_receipt_ref": item.dispatch.capability_receipt_ref,
        "capture_witness_sha256": "5" * 64,
        "capture_digest": "6" * 64,
        "benchmark_manifest_digest": "sha256:" + "7" * 64,
        "request_sha256": "8" * 64,
    }
    if flex_window:
        runtime, outer, zone = flex_window
        submitted, started = now - 800, now - 80
        observation.update(
            provisioning_model="FLEX_START",
            zone=zone,
            provider_created_at=submitted,
            provider_deadline=started + runtime,
            estimated_all_in_cents=(outer * spec["hourly_cents"] + 3599) // 3600,
            flex={
                "request_id": "abcdef01-2345-4678-9abc-def012345678",
                "request_sha256": "a" * 64,
                "operation_name": "operation-42-generated",
                "target_instance_id": observation["instance_id"],
                "submitted_at": submitted,
                "first_started_at": started,
                "last_started_at": started,
                "queue_seconds": 600,
                "max_run_seconds": runtime,
                "cleanup_deadline": submitted + outer,
            },
        )
    payload = {
        **{field: spec[field] for field in live._SCOPE},
        "profile_version": "1.0",
        "kind": live.HOST_KIND,
        "issued_at": stamp(now - 1),
        "not_after": stamp(now + 60),
        "fit_intent_digest": spec["fit_intent_digest"],
        "observation": observation,
    }
    return live, item, payload, now


@pytest.fixture
def host_probe(proposal):
    return _host_probe(proposal)


@pytest.fixture(
    params=[
        (7800, 8820, "us-central1-a"),
        (4680, 5700, "us-central1-a"),
        (4680, 5700, "us-central1-c"),
    ],
    ids=["historical-a", "short-a", "short-c"],
)
def flex_window(request):
    return request.param


@pytest.fixture
def flex_host_probe(proposal, flex_window):
    return _host_probe(proposal, flex_window=flex_window)


@pytest.mark.parametrize(
    "changed",
    [
        {"provider_deadline": 1},
        {"instance_id": "2345678901234"},
        {"zone": "us-east1-b"},
        {"service_accounts": ["generated-service"]},
        {"gpu_memory_mib": 40960},
        {"driver": "580.65.05"},
        {"cuda": "12.9"},
        {"image_id": "sha256:" + "9" * 64},
        {"estimated_all_in_cents": 5},
        {"estimated_all_in_cents": 1001},
        {"tokenizer_sha256": "0" * 64},
        {"free_disk_bytes": 149_999_999_999},
        {"trainer_ready": False},
        {"capture_digest": "sha256:" + "6" * 64},
        {"benchmark_manifest_digest": "7" * 64},
    ],
)
def test_signed_host_binding_refuses_wrong_host_readiness_or_price(host_probe, changed):
    live, item, payload, now = host_probe
    observation = payload["observation"] | changed
    with pytest.raises(entry.ReservationHeld):
        live._host_from_payload(payload | {"observation": observation}, item, now)


def test_flex_host_at_queue_cutoff_covers_cleanup_without_extending_fit(
    flex_host_probe, flex_window
):
    live, item, payload, now = flex_host_probe
    host = live._host_from_payload(payload, item, now)
    assert host.valid_until == item.spend["reservation"]["deadline"]
    assert host.details["flex"]["first_started_at"] == host.details["flex"]["submitted_at"] + 720
    assert host.details["flex"]["cleanup_deadline"] == host.details["provider_deadline"] + 300
    assert live._covered_host_seconds(host.details) == flex_window[1]


@pytest.mark.parametrize("seconds_earlier", [14, 720])
def test_flex_host_accepts_earlier_provider_deadline(flex_host_probe, flex_window, seconds_earlier):
    live, item, payload, now = flex_host_probe
    observation = payload["observation"]
    deadline = observation["provider_deadline"] - seconds_earlier
    observation["provider_deadline"] = observation["deadline"] = deadline
    item.spend["reservation"]["deadline"] = deadline
    payload["not_after"] = stamp(deadline)

    host = live._host_from_payload(payload, item, now)

    assert host.valid_until == deadline
    assert host.details["provider_deadline"] == deadline
    assert live._covered_host_seconds(host.details) == flex_window[1]


@pytest.mark.parametrize("reservation_overrun", [False, True])
def test_flex_host_refuses_expiry_after_earlier_provider_deadline(
    flex_host_probe, reservation_overrun
):
    live, item, payload, now = flex_host_probe
    observation = payload["observation"]
    deadline = observation["provider_deadline"] - 14
    observation["provider_deadline"] = deadline
    reservation_deadline = deadline + 1 if reservation_overrun else deadline
    observation["deadline"] = item.spend["reservation"]["deadline"] = reservation_deadline
    payload["not_after"] = stamp(deadline + 1)

    with pytest.raises(entry.ReservationHeld, match="eve_precharge_host_unverified"):
        live._host_from_payload(payload, item, now)


@pytest.mark.parametrize(
    "changed",
    [
        {"request_id": "abcdef01-2345-3678-9abc-def012345678"},
        {"request_id": "ABCDEF01-2345-4678-9abc-def012345678"},
        {"request_id": "abcdef01-2345-4678-7abc-def012345678"},
        {"request_sha256": "sha256:" + "a" * 64},
        {"operation_name": "operations/operation-42"},
        {"operation_name": "operation-"},
        {"target_instance_id": "2345678901234"},
        {"target_instance_id": 1234567890123},
        {"submitted_at": True},
        {"queue_seconds": 601},
        {"max_run_seconds": 7799},
        {"max_run_seconds": 4679},
        {"max_run_seconds": True},
        {"cleanup_deadline": None},
        {"unknown_cleanup": True},
    ],
)
def test_flex_host_refuses_changed_or_ambiguous_operation(flex_host_probe, changed):
    live, item, payload, now = flex_host_probe
    payload["observation"]["flex"].update(changed)
    with pytest.raises(entry.ReservationHeld, match="eve_precharge_flex"):
        live._host_from_payload(payload, item, now)


@pytest.mark.parametrize(
    "field",
    [
        "restarted",
        "started_late",
        "before_provider_created",
        "observed_before_start",
        "provider_deadline_too_early",
        "provider_deadline_too_late",
        "cleanup_deadline_changed",
        "mixed_window",
        "fallback_zone",
        "pending",
        "underpriced_cleanup",
        "past_cap",
    ],
)
def test_flex_host_refuses_unbounded_or_unavailable_run(flex_host_probe, field):
    live, item, payload, now = flex_host_probe
    observation = payload["observation"]
    flex = observation["flex"]
    started = flex["first_started_at"]
    deadline = observation["provider_deadline"]
    runtime = flex["max_run_seconds"]
    earliest_deadline = flex["submitted_at"] + runtime
    estimate = observation["estimated_all_in_cents"]
    observation_change, flex_change = {
        "restarted": ({}, {"last_started_at": started + 1}),
        "started_late": (
            {"provider_deadline": deadline + 1},
            {"first_started_at": started + 1, "last_started_at": started + 1},
        ),
        "before_provider_created": ({"provider_created_at": started + 1}, {}),
        "observed_before_start": ({"observed_at": started - 1}, {}),
        "provider_deadline_too_early": ({"provider_deadline": earliest_deadline - 1}, {}),
        "provider_deadline_too_late": ({"provider_deadline": deadline + 1}, {}),
        "cleanup_deadline_changed": ({}, {"cleanup_deadline": flex["cleanup_deadline"] - 1}),
        "mixed_window": ({}, {"max_run_seconds": 4680 if runtime == 7800 else 7800}),
        "fallback_zone": ({"zone": "us-central1-f"}, {}),
        "pending": ({"status": "PROVISIONING"}, {}),
        "underpriced_cleanup": ({"estimated_all_in_cents": estimate - 1}, {}),
        "past_cap": ({"estimated_all_in_cents": 1001}, {}),
    }[field]
    observation.update(observation_change)
    flex.update(flex_change)
    with pytest.raises(entry.ReservationHeld):
        live._host_from_payload(payload, item, now)


def test_flex_host_refuses_stale_authority_before_provider_cutoff(flex_host_probe):
    live, item, payload, _ = flex_host_probe
    with pytest.raises(entry.ReservationHeld, match="eve_precharge_host_unverified"):
        live._host_from_payload(payload, item, item.spend["reservation"]["deadline"])


@pytest.mark.parametrize("zone", ["us-central1-c", ["us-central1-a"]])
def test_legacy_flex_window_rejects_other_zone_or_malformed_zone(proposal, zone):
    live, item, payload, now = _host_probe(proposal, flex_window=(7800, 8820, "us-central1-a"))
    payload["observation"]["zone"] = zone
    with pytest.raises(entry.ReservationHeld, match="eve_precharge_flex_window_unverified"):
        live._host_from_payload(payload, item, now)


def test_host_provisioning_keeps_exact_spot_and_requires_flex_extension(
    host_probe, flex_host_probe
):
    live, item, spot_payload, now = host_probe
    live._host_from_payload(spot_payload, item, now)
    spot_payload["observation"]["zone"] = "us-central1-c"
    live._host_from_payload(spot_payload, item, now)
    _, flex_item, flex_payload, flex_now = flex_host_probe
    spot_payload["observation"]["flex"] = flex_payload["observation"].pop("flex")
    with pytest.raises(entry.ReservationHeld, match="eve_precharge_host_scope_changed"):
        live._host_from_payload(spot_payload, item, now)
    with pytest.raises(entry.ReservationHeld, match="eve_precharge_host_scope_changed"):
        live._host_from_payload(flex_payload, flex_item, flex_now)


def test_host_port_can_reserve_metadata_and_cannot_launch(host_probe):
    live, item, payload, now = host_probe
    host = live._host_from_payload(payload, item, now)
    fresh = Mock(return_value=True)
    metadata = live.HostMetadata(item, host, fresh)
    request = item.dispatch
    preflight = mc.Preflight(metadata, metadata.grant)
    capability = preflight.discover(request.actor, request.binding, mc.Purpose.TRAINING)
    assert capability.state is mc.State.TRAINABLE
    observed = metadata.observe(request.binding, mc.Purpose.TRAINING)
    assert not observed.checkpoint_recovery
    intent = mc.FitIntent(
        request.binding,
        request.grant_revision,
        request.benchmark_revision,
        request.development_digest,
        "generated-intent",
        request.fields,
        request.bound,
    )
    assert metadata.estimate(intent).maximum_minor_units == 20
    assert metadata.estimate(replace(intent, grant_revision="changed")) is None
    with pytest.raises(mc.CapabilityError, match="eve_slack_launch_required"):
        metadata.submit(intent)
    fresh.return_value = False
    assert metadata.grant(request.actor, request.binding, mc.Purpose.TRAINING) is None
    assert metadata.estimate(intent) is None


def test_membership_pins_frozen_protected_fingerprints(host_probe):
    live, item, payload, now = host_probe
    host = live._host_from_payload(payload, item, now)
    spec = item.spend["reservation"]
    origin = SimpleNamespace(
        manifest_digest=host.details["benchmark_manifest_digest"],
        heldout_content_digest="sha256:" + "9" * 64,
        protected_sha256=spec["protected_sha256"],
    )
    membership = {
        **{field: spec[field] for field in live._SCOPE},
        "profile_version": "1.0",
        "kind": live.MEMBERSHIP_KIND,
        "issued_at": payload["issued_at"],
        "not_after": payload["not_after"],
        "intake_revision": item.intake_revision,
        "authority_revision": item.authority_revision,
        "source_snapshot": spec["source_snapshot"],
        "scan_generation": spec["scan_generation"],
        **vars(origin),
    }
    assert live._membership(membership, item, host, origin)
    for change in (
        {"kind": live.HOST_KIND},
        {"scan_generation": True},
        {"source_snapshot": "0" * 64},
        {"protected_sha256": "0" * 64},
        {"heldout_content_digest": "sha256:" + "0" * 64},
        {"manifest_digest": "sha256:" + "0" * 64},
    ):
        assert not live._membership(membership | change, item, host, origin)


def test_builtin_admission_missing_proof_holds_before_plan(
    tmp_path, host_probe, monkeypatch, capsys
):
    live, item, _, now = host_probe
    monkeypatch.setattr(entry, "prepare", Mock(return_value=item))
    monkeypatch.setattr(entry, "_exact_grant", Mock(return_value=ea.parse_grant(item.spend, now)))
    publish = Mock()
    monkeypatch.setattr(entry.lr, "publish_plan", publish)
    args = [
        "reserve",
        "--directory",
        str(tmp_path),
        "--proof-directory",
        str(tmp_path / "absent"),
        "--draft",
        str(tmp_path / "draft.json"),
        "--organization",
        "generated-tenant",
        "--workspace",
        "generated-team",
        "--channel",
        "generated-channel",
        "--owner",
        "generated-owner",
    ]
    assert entry.main(args) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "eve_current_operator_proofs_missing"
    publish.assert_not_called()
    assert not (tmp_path / live.HOST_FILE).exists()


def test_composed_reservation_rechecks_private_evidence(tmp_path, host_probe, monkeypatch):
    live, item, host_payload, now = host_probe
    spec = item.spend["reservation"]
    directory = tmp_path.resolve()
    directory.chmod(0o700)
    proofs = directory / "proofs"
    proofs.mkdir(mode=0o700)
    inputs = directory / "eve-host-inputs"
    inputs.mkdir(mode=0o700)
    membership = SimpleNamespace(
        manifest_digest=host_payload["observation"]["benchmark_manifest_digest"],
        heldout_content_digest="sha256:" + "9" * 64,
        protected_sha256=spec["protected_sha256"],
    )
    membership_payload = {
        **{field: spec[field] for field in live._SCOPE},
        "profile_version": "1.0",
        "kind": live.MEMBERSHIP_KIND,
        "issued_at": host_payload["issued_at"],
        "not_after": host_payload["not_after"],
        "intake_revision": item.intake_revision,
        "authority_revision": item.authority_revision,
        "source_snapshot": spec["source_snapshot"],
        "scan_generation": spec["scan_generation"],
        **vars(membership),
    }
    request = proofs / "request.json"
    _private_json(request, {"cases": [{"case_id": "generated-case"}], "max_new_tokens": 12})
    request_hash = hashlib.sha256(request.read_bytes()).hexdigest()
    host_payload["observation"]["request_sha256"] = request_hash
    origin = SimpleNamespace(
        host_ref=spec["host_ref"],
        image_id=spec["image_id"],
        witness_sha256=host_payload["observation"]["capture_witness_sha256"],
        request_sha256=request_hash,
        capture_digest=host_payload["observation"]["capture_digest"],
        model_revision=ea.EVE,
    )
    for name in ("manifest.json", "capture.json", "development-judgments.json"):
        _private_json(proofs / name, {})
    for name in (live.HOST_FILE, live.REVIEW_FILE, live.MEMBERSHIP_FILE):
        _private_json(proofs / name, name)
    _private_json(directory / live.ea.REGISTRY_FILE, {})
    source_file = directory / f"source-development-{item.intake_revision}.json"
    _private_json(source_file, {})
    for field in ("development_sha256", "protected_sha256"):
        _private_json(inputs / f"{spec[field]}.json", {})

    # Generated proof verifiers model the OPE-562 boundary. The threaded native reservation
    # tests supply actual #276 ledger evidence separately.
    signed = Mock(side_effect=[host_payload, host_payload, membership_payload])
    monkeypatch.setattr(live.sr, "PilotVerifier", Mock(return_value=SimpleNamespace(verify=signed)))
    monkeypatch.setattr(live, "EveScanService", Mock())
    live.LearningMandates(directory, spec["tenant"], entry.ENGAGEMENT, owner=spec["reviewer"])
    current_source = {
        "workflow": spec["workflow"],
        "dataset_id": spec["dataset"],
        "training_authorized": True,
        "training_expires_at": spec["deadline"],
        "confirmed_recurring_error": False,
    }
    monkeypatch.setattr(source_intake, "check_current_intake", Mock(return_value=current_source))

    def verified(*_args, verify_capture_origin, verify_protected_membership):
        assert verify_capture_origin(origin)
        assert verify_protected_membership(membership)
        return SimpleNamespace(
            intake_revision=item.intake_revision,
            authority_revision=item.authority_revision,
            source_revision=spec["source_snapshot"],
            generation=spec["scan_generation"],
            evaluation_revision=item.dispatch.evaluation_revision,
            development_sha256=spec["development_sha256"],
            protected_sha256=spec["protected_sha256"],
            origin=origin,
            manifest_digest=membership.manifest_digest,
            evidence_tier="operator_observed",
            residual_rows=2,
        )

    modules = {
        "eve_public_residual": SimpleNamespace(
            verify_public_residual=verified, PublicResidual=SimpleNamespace
        ),
        "eve_benchmark": SimpleNamespace(manifest_from_json=Mock(return_value=object())),
        "eve_capture_custodian": SimpleNamespace(_judgments=Mock(return_value=[])),
    }
    monkeypatch.setattr(
        live, "importlib", SimpleNamespace(import_module=lambda name: modules[name.split(".")[-1]])
    )
    monkeypatch.setattr(live.time, "time", lambda: now)
    admission = live.compose(directory, proofs, item)
    assert admission.current() is True
    assert admission.dispatcher._receipt(item.dispatch)["snapshot_ref"] == spec["source_snapshot"]
    assert signed.call_count == 3
    assert all(call.args[1] == live.sr.GRANT_PURPOSE for call in signed.call_args_list)
    current_source["training_authorized"] = False
    assert admission.current() is False
    assert admission.dispatcher.routing.read(item.dispatch.evaluation_id) is None
    current_source["training_authorized"] = True

    for path in (source_file, proofs / "development-judgments.json", proofs / live.REVIEW_FILE):
        before = path.read_bytes()
        _private_json(path, {"tampered": True})
        assert admission.current() is False
        with pytest.raises(fd.DispatchError, match="evaluation_unavailable"):
            admission.dispatcher._receipt(item.dispatch)
        path.write_bytes(before)
    assert admission.current() is True


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ("derived", None),
        ("exact", None),
        ("mismatch", "eve_evaluation_revision_changed"),
        ("missing", "eve_current_operator_proofs_missing"),
        ("stale", "eve_reservation_inputs_unavailable"),
        ("wrong-host", "eve_operator_review_host_changed"),
        ("changed-request", "eve_signed_capture_request_changed"),
    ],
)
def test_normal_prepare_reads_only_prefit_projection(
    tmp_path, proposal, monkeypatch, capsys, change, refusal
):
    from opentour_cell.pilot import eve_public_admission as live

    draft, native, binding, now = proposal
    directory = tmp_path.resolve()
    directory.chmod(0o700)
    review_dir = directory / "review"
    review_dir.mkdir(mode=0o700)
    inputs = directory / "eve-host-inputs"
    inputs.mkdir(mode=0o700)
    for path in live._artifact_paths(directory, draft):
        _private_json(path, [])
    request_path = review_dir / "request.json"
    _private_json(request_path, {"cases": [{"case_id": "generated-case"}], "max_new_tokens": 12})
    review = {
        "host_ref": draft["host_ref"],
        "image_id": draft["image_id"],
        "development_sha256": draft["development_sha256"],
        "protected_sha256": draft["protected_sha256"],
        "request_sha256": hashlib.sha256(request_path.read_bytes()).hexdigest(),
        "not_after": stamp(now + 120),
    }
    for name in ("manifest.json", "capture.json", "development-judgments.json"):
        _private_json(review_dir / name, {})
    if change == "missing":
        (review_dir / "capture.json").unlink()
    if change == "wrong-host":
        review["host_ref"] = "generated-other-host"
    if change == "changed-request":
        _private_json(
            request_path,
            {
                "cases": [{"case_id": "generated-case", "question": "tampered"}],
                "max_new_tokens": 12,
            },
        )
    _private_json(review_dir / live.REVIEW_FILE, {"payload": review})
    _private_json(directory / "eve-registry.json", {})

    draft_path = review_dir / "draft.json"
    original = dict(draft)
    revision = original["evaluation_revision"]
    if change == "derived":
        del original["evaluation_revision"]
    if change == "mismatch":
        original["evaluation_revision"] = "0" * 64
    _private_json(draft_path, original)
    before = {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    projected = Mock(return_value=revision)
    if change == "stale":
        projected.side_effect = ValueError("current_scan_required")
    verifies = Mock()
    modules = {
        "eve_public_residual": SimpleNamespace(
            prepare_evaluation_revision=projected, verify_public_residual=verifies
        ),
        "eve_benchmark": SimpleNamespace(manifest_from_json=Mock(return_value=object())),
        "eve_capture_custodian": SimpleNamespace(_judgments=Mock(return_value=[])),
    }
    monkeypatch.setattr(
        live, "importlib", SimpleNamespace(import_module=lambda name: modules[name.split(".")[-1]])
    )
    monkeypatch.setattr(
        entry.sr, "_load_root_pin", lambda: (SimpleNamespace(registry_id=entry.REGISTRY), {})
    )
    watcher = Mock()
    watcher.return_value.directory = directory
    monkeypatch.setattr(entry, "EveScanService", watcher)
    monkeypatch.setattr(entry, "_native_source", Mock(return_value=native))
    monkeypatch.setattr(entry, "_checked_inputs", Mock())
    capabilities = {entry.eve_task.Capability.TRAIN, entry.eve_task.Capability.GENERATE}
    registration = Mock()
    registration.return_value.require.return_value = SimpleNamespace(capabilities=capabilities)
    monkeypatch.setattr(entry.eve_task, "EveRegistry", registration)
    monkeypatch.setattr(entry.eve_task, "binding_for", Mock(return_value=binding))
    spend, publish = Mock(), Mock()
    monkeypatch.setattr(entry, "_exact_grant", spend)
    monkeypatch.setattr(entry.lr, "publish_plan", publish)
    args = [
        "prepare",
        "--directory",
        str(directory),
        "--proof-directory",
        str(review_dir),
        "--draft",
        str(draft_path),
        "--organization",
        "generated-tenant",
        "--workspace",
        "generated-team",
        "--channel",
        "generated-channel",
        "--owner",
        "generated-owner",
    ]
    assert entry.main(args) == (2 if refusal else 0)
    result = json.loads(capsys.readouterr().out)
    artifact = review_dir / "eve-reservation-spend-request.json"
    if refusal:
        assert result == {"state": "held", "reason": refusal}
        assert not artifact.exists()
    else:
        assert result["state"] == "prepared"
        assert result["evaluation_revision"] == revision
        assert json.loads(artifact.read_bytes()) == entry._prepare_request(*proposal).spend
        watcher.return_value.check_proposal.assert_called_once()
        assert watcher.return_value.check_proposal.call_args.kwargs == {"claim": False}
    assert {path: path.read_bytes() for path in before} == before
    assert {path for path in directory.rglob("*") if path.is_file()} - before.keys() == (
        {artifact} if not refusal else set()
    )
    assert watcher.call_args.kwargs == {"existing_only": True}
    verifies.assert_not_called()
    spend.assert_not_called()
    publish.assert_not_called()
