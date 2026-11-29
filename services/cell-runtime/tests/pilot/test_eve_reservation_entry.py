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
