"""Project signed public EVE source authority into one inspection-only scope."""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from opentour_cell.pilot import autonomous_cycle, repair_workflow, signed_records, workplace_context
from opentour_cell.pilot.eve_scan import read_discovery_scope
from opentour_cell.pilot.intake_mcp import require_ref
from opentour_cell.pilot.learning_mandate import PUBLIC_EVE_MANDATE
from opentour_cell.pilot.operating_point import digest
from opentour_cell.pilot.repair_bundle import _private_directory
from opentour_cell.pilot.training import PUBLIC_EVE_ENGAGEMENT

_PROJECTION = "opentour.pilot.eve-public-source.v1"
_FEATURES = ["evidence", "passage_id", "question"]


def _require(condition: object) -> None:
    if not condition:
        raise ValueError("public_eve_source_authority_unavailable")


def public_source_grant(
    directory: Path, organization: str, workflow: str, *, connection_revision: str | None = None
) -> dict[str, Any]:
    """Verify current authority and derive a grant without opening a source or enrolling state."""
    _private_directory(directory)
    cfg = repair_workflow._private_json(directory / "cycle.json")
    _require(
        cfg.get("engagement") == PUBLIC_EVE_ENGAGEMENT
        and cfg.get("mandate_id") == PUBLIC_EVE_MANDATE
    )
    _, _, standing, agreement, path = autonomous_cycle._context(directory, organization, cfg)
    connection = repair_workflow._private_json(path)
    revision = digest(connection)
    source = connection["scope"]
    slack = agreement["slack_review"]
    reviewer = require_ref(standing["reviewer"])
    dataset = require_ref(source["dataset_id"])
    expires = source["expires_at"]
    features = source["permitted_features"]
    _require(
        connection["schema_version"] == workplace_context.CONNECTION
        and (connection_revision is None or revision == connection_revision)
        and connection["destination"] == connection["data_location"] == "owner_local"
        and source["evaluation_allowed"] is True
        and source["owner_id"] == standing["owner_id"] == reviewer
        and source["owner_attestation"] == slack["owner_attestation"]
        and source["workflow"] == standing["workflow"] == workflow
        and isinstance(features, list)
        and all(isinstance(feature, str) for feature in features)
        and sorted(features) == standing["fields"] == _FEATURES
        and type(expires) is int
        and repair_workflow.ATTESTATION.fullmatch(source["owner_attestation"])
        and re.fullmatch(r"terms-[0-9a-f]{16,64}", str(source["retention_terms"]))
    )

    try:
        discovery = read_discovery_scope(directory, organization, slack["team"], slack["channel"])
    except signed_records.PilotRecordRefused as error:
        raise ValueError("public_eve_source_authority_unavailable") from error
    _require(
        discovery["engagement_id"] == PUBLIC_EVE_ENGAGEMENT
        and discovery["mandate_id"] == PUBLIC_EVE_MANDATE
        and discovery["workflow"] == workflow
        and discovery["connection_revision"] == agreement["connection_revision"] == revision
        and discovery["reviewer"] == reviewer
    )
    end = datetime.fromisoformat(discovery["not_after"])
    expires_at = min(expires, int(end.timestamp()), standing["expires_at"], slack["expires_at"])
    _require(time.time() < expires_at)

    trace = connection["roles"]["trace"]
    workplace_context._validate_mapping("trace", trace, source)
    resource = require_ref(standing["trace_source"])
    namespace = require_ref(trace["authority"])
    dataset_revision = digest([_PROJECTION, "dataset", organization, workflow, dataset, revision])
    lineage = digest(
        [_PROJECTION, "trace", dataset_revision, resource, trace["namespace"], namespace]
    )
    return {
        "schema_version": "opentour.pilot.live-authority.v1",
        "tenant": require_ref(organization),
        "workflow_ref": require_ref(workflow),
        "engagement_epoch": PUBLIC_EVE_ENGAGEMENT,
        "dataset_ref": dataset,
        "dataset_revision": dataset_revision,
        "custodian": reviewer,
        "expires_at": expires_at,
        "state": "current",
        "actors": {reviewer: ["inspect"]},
        "grants": [
            {
                "resource": resource,
                "kind": "decision",
                "revision": digest([_PROJECTION, "decision", lineage]),
                "source_revision": lineage,
                "deciding_namespace": namespace,
                # The first snapshot has no ordered generic feed or row-ingest capability.
                "checkpoint": 0,
                "lease_ref": "eve-public-lease-" + digest([_PROJECTION, "lease", lineage]),
                "verifier": None,
            }
        ],
        "engagement_ledger_required": True,
    }
