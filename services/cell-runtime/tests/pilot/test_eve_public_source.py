"""Exercise the installed public-source projection with generated signing keys."""

import hashlib
import json
import time

import pytest
from opentour_cell.pilot import autonomous_cycle as ac
from opentour_cell.pilot import eve_public_source as eps
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot import source_intake as si
from opentour_cell.pilot import workplace_context as wc
from opentour_cell.pilot.eve_scan import DISCOVERY_FILE
from opentour_cell.pilot.learning_mandate import LearningMandates
from opentour_cell.pilot.operating_point import digest
from test_public_eve_standing_mandate import (
    ORG,
    OWNER,
    entry,
    private,
    standing,  # noqa: F401
    write_standing,
)
from test_signed_records import kit, sign, stamp  # noqa: F401


def save(directory, name, value):
    private(directory / name, json.dumps(value).encode())


@pytest.fixture
def projected(standing):  # noqa: F811
    directory, body, keys = standing
    mandate = body["mandate"]
    fields = ["evidence", "passage_id", "question"]
    team, channel = "T123TEAM", "C123CHAN"
    expires = int(time.time()) + 480
    owner_attestation = "att-" + "a" * 64
    connection = {
        "schema_version": wc.CONNECTION,
        "reader": {
            "provider": mandate["connectors"][0],
            "executable": str(directory / "generated-reader"),
            "sha256": "c" * 64,
            "env_names": [],
        },
        "scope": {
            "organization": ORG,
            "engagement": body["engagement_id"],
            "dataset_id": "generated-public-eve",
            "workflow": mandate["workflow"],
            "field": mandate["field"],
            "owner_id": OWNER,
            "owner_attestation": owner_attestation,
            "permitted_features": fields,
            "retention_terms": "terms-" + "b" * 64,
            "expires_at": expires,
            "evaluation_allowed": True,
            "policy_version": "generated-policy",
            "source_schema_version": "generated-v1",
            "permitted_slices": [],
            "adjudicators": ["generated-adjudicator"],
            "as_of": int(time.time()) - 5,
            "split": {"mode": "chronological", "cutoff": int(time.time()) - 60},
        },
        "roles": {
            "trace": {
                "authority": "generated-issuer",
                "namespace": "workplace://generated/approved/trace/",
                "columns": {col: "src_" + col for col in si.TRACE - {"features"}},
                "feature_columns": {name: "feature_" + name for name in fields},
            },
            "correction": {
                "authority": "generated-correction-issuer",
                "namespace": "workplace://generated/approved/correction/",
                "columns": {col: "src_" + col for col in si.OUTCOME},
            },
        },
        "purposes": ["decision_context", "independent_verification"],
        "destination": "owner_local",
        "data_location": "owner_local",
    }
    agreement = {
        "incumbent_revision": "generated-incumbent",
        "terms": {},
        "rule": {},
        "handoff": {},
        "release_review": {
            "team": team,
            "channel": channel,
            "reviewer": OWNER,
            "audience": OWNER,
            "provider": "slack",
        },
        "slack_review": {
            "team": team,
            "channel": channel,
            "audience": OWNER,
            "aggregate": True,
            "expires_at": expires + 10,
            "owner_attestation": owner_attestation,
        },
        "connection_revision": digest(connection),
    }
    mandate.update(fields=fields, agreement_revision=digest(agreement))
    cfg = {
        "schema_version": ac.SCHEMA,
        "organization": ORG,
        "engagement": body["engagement_id"],
        "mandate_id": mandate["mandate_id"],
        "delegate": mandate["delegate"],
        "connector": mandate["connectors"][0],
        "connection_file": "connection.json",
        "agreement_file": "agreement.json",
    }
    discovery = {
        "profile_version": "1.0",
        "kind": "eve_source_discovery",
        "tenant": ORG,
        "engagement_id": body["engagement_id"],
        "workspace": team,
        "channel": channel,
        "reviewer": OWNER,
        "workflow": mandate["workflow"],
        "mandate_id": mandate["mandate_id"],
        "connection_revision": digest(connection),
        "issued_at": stamp(-60),
        "not_after": stamp(500),
    }
    write_standing((directory, body, keys))
    assert entry(directory) == 0
    save(directory, "cycle.json", cfg)
    save(directory, "connection.json", connection)
    save(directory, "agreement.json", agreement)
    (directory / "binding").mkdir(mode=0o700)

    def write_discovery(data=None, issued_by=None):
        record = sign(
            data or discovery, sr.GRANT_PURPOSE, keys.customer, issued_by or keys.operator
        )
        private(directory / DISCOVERY_FILE, record)

    write_discovery()
    return directory, connection, discovery, write_discovery, keys, mandate


def fingerprint(directory):
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.rglob("*")
        if path.is_file()
    }


def test_projection_reads_exact_verified_native_scope_without_changing_state(projected):
    path, connection, signed, _, keys, mandate = projected
    before = fingerprint(path), fingerprint(keys.state)
    first = eps.public_source_grant(path, ORG, signed["workflow"])
    assert first == eps.public_source_grant(path, ORG, signed["workflow"])
    assert before == (fingerprint(path), fingerprint(keys.state))
    assert first["dataset_ref"] == connection["scope"]["dataset_id"]
    assert len(first["dataset_revision"]) == 64
    assert first["expires_at"] == connection["scope"]["expires_at"]
    assert first["actors"] == {OWNER: ["inspect"]}
    assert first["engagement_ledger_required"] is True
    assert len(first["grants"]) == 1
    assert first["grants"][0]["resource"] == mandate["trace_source"]
    assert first["grants"][0]["kind"] == "decision"
    assert first["grants"][0]["checkpoint"] == 0
    assert first["grants"][0]["verifier"] is None


@pytest.mark.parametrize(
    "reason",
    [
        "wrong-workflow",
        "changed-source",
        "expired-discovery",
        "foreign-reviewer",
        "unsigned-discovery",
        "withdrawn",
    ],
)
def test_mismatch_or_revocation_holds(projected, reason):
    path, connection, signed, write_discovery, _, mandate = projected
    workflow = signed["workflow"]
    if reason == "wrong-workflow":
        workflow = "foreign-workflow"
    elif reason == "changed-source":
        connection["scope"]["dataset_id"] = "foreign-dataset"
        save(path, "connection.json", connection)
    elif reason == "expired-discovery":
        write_discovery(signed | {"not_after": stamp(-1)})
    elif reason == "foreign-reviewer":
        write_discovery(signed | {"reviewer": "U999FOREIGN"})
    elif reason == "unsigned-discovery":
        save(path, DISCOVERY_FILE, signed)
    elif reason == "withdrawn":
        LearningMandates(path, ORG, signed["engagement_id"]).withdraw(
            mandate["mandate_id"], actor=OWNER
        )
    with pytest.raises(ValueError):
        eps.public_source_grant(path, ORG, workflow)
