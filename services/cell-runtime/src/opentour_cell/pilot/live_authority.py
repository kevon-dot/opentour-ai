"""Resolve live authority from a locally sealed configuration and current custody.

Integrity here is a self-consistency check, not issuer authentication: see `PrivateLiveAuthority`.
"""

from __future__ import annotations

import hmac
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any

from opentour_cell.pilot.engagement_epochs import EngagementLedger
from opentour_cell.pilot.intake_admission import DurableIntake
from opentour_cell.pilot.intake_mcp import (
    CatalogFeed,
    CatalogPage,
    HistoricalPair,
    IntakeError,
    IntakePrincipal,
    LiveBinding,
    Starter,
    require_ref,
)
from opentour_cell.pilot.live_evidence import (
    FeedGrant,
    LiveEvidence,
    LiveScope,
    _canonical,
    _digest,
)
from opentour_cell.pilot.onboarding_mcp import _read_private
from opentour_cell.pilot.receipt_recovery import _has_table, _open_db
from opentour_cell.pilot.training import PUBLIC_EVE_ENGAGEMENT, LocalTrainingStore
from opentour_cell.pilot.workflow_benchmarks import BenchmarkScope, WorkflowBenchmarks

SCHEMA = "opentour.pilot.live-authority.v1"
SELECTION_SCHEMA = "opentour.pilot.local-live-selection.v1"
_FIELDS = {
    "schema_version",
    "tenant",
    "workflow_ref",
    "engagement_epoch",
    "dataset_ref",
    "dataset_revision",
    "custodian",
    "expires_at",
    "state",
    "actors",
    "grants",
}
LEDGER_REQUIRED_MISSING = "engagement_ledger_required_missing"
# Shown to the authenticated caller. It names exactly what a grant must carry.
LEDGER_REQUIRED_MISSING_MESSAGE = (
    LEDGER_REQUIRED_MISSING + ': the grant body must carry "engagement_ledger_required": true'
)
_ROLES = {"inspect", "intake", "custodian", "verify", "workflow_owner"}


def _require(value: object) -> None:
    if not value:
        raise IntakeError("live_evidence_unavailable")


def _public_eve_document(
    directory: Path, tenant: str, workflow: str, *, connection_revision: str | None = None
) -> dict[str, Any]:
    from opentour_cell.pilot.eve_public_source import public_source_grant

    try:
        return public_source_grant(
            directory, tenant, workflow, connection_revision=connection_revision
        )
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        raise IntakeError("public_eve_source_authority_unavailable") from error


def _require_admitted_workflow(
    directory: Path, tenant: str, workflow: str, epoch: str, public_resource: str | None = None
) -> None:
    with _open_db(directory / "intake.sqlite3") as db:
        _require(db is not None)
        assert db is not None
        existing = db.execute(
            "SELECT epoch,resource FROM intake_workflows WHERE tenant=? AND workflow_ref=?",
            (tenant, workflow),
        ).fetchone()
        if existing is not None:
            _require(
                existing[0] == epoch and (public_resource is None or existing[1] == public_resource)
            )
            return
        _require(public_resource is None and _has_table(db, "intake_benchmark_admissions"))
        historical = db.execute(
            "SELECT 1 FROM intake_benchmark_admissions b JOIN intake_runs r "
            "USING(tenant,run_ref,workflow_ref) "
            "WHERE b.tenant=? AND b.workflow_ref=? AND b.epoch=? "
            "AND json_type(r.request,'$.pair_ref')='text' LIMIT 1",
            (tenant, workflow, epoch),
        ).fetchone()
        _require(
            historical is not None
            and WorkflowBenchmarks(directory).observed_workflow(
                BenchmarkScope(tenant, epoch, workflow)
            )
        )


@contextmanager
def public_eve_source_guard(
    directory: Path, organization: str, workflow: str, *, connection_revision: str | None = None
) -> Iterator[dict[str, Any]]:
    """Fence a source effect under the caller's existing native training engagement guard."""
    with ExitStack() as stack:
        try:
            ledger = EngagementLedger(directory, existing_only=True)
            stack.enter_context(ledger.pin())
            body = _public_eve_document(
                directory, organization, workflow, connection_revision=connection_revision
            )
            grant = FeedGrant(**body["grants"][0])
            _require_admitted_workflow(
                directory, organization, workflow, PUBLIC_EVE_ENGAGEMENT, grant.resource
            )
            checkpoint = ledger.live_gate(
                organization,
                PUBLIC_EVE_ENGAGEMENT,
                grant.resource,
                grant.lease_ref,
                authority_digest=_digest(body),
            )
            _require(checkpoint == grant.checkpoint)
        except IntakeError:
            raise
        except (OSError, sqlite3.Error, ValueError) as error:
            raise IntakeError("engagement_epoch_hold") from error
        yield body


class PrivateLiveAuthority:
    """Consume an existing grant; setup never mints custodian or source authority.

    Configuration replacement belongs to the local custody writer and must use
    the existing engagement guard. The file itself is bounded and private. Every
    operation reloads it; no UI role or event can override it.

    What the "seal" is, and is not. `seal_sha256` is an HMAC-SHA256 over the canonical
    grant body, keyed by the symmetric hex key in `live-authority-key.json`, which sits in
    the same private directory as the grant and the engagement ledger. It proves the grant
    is self-consistent with that key. It does not authenticate an issuer: anyone able to
    write this directory can mint or alter a grant. No key-custody or custodian-identity
    contract exists yet.

    Epoch enforcement is mandatory; there is no opt-out. A grant MUST carry
    `"engagement_ledger_required": true` in its body (the sealed `grant` object, beside
    `state` and `grants`). A grant without the field is refused with
    `engagement_ledger_required_missing`; `false` and any other value are refused with
    `live_evidence_unavailable`. With `true`, the engagement-epoch ledger must exist and be
    enrolled, else the operation holds with `engagement_epoch_hold`. To migrate an older
    grant, add that one field and re-seal it. An engagement that does not want epoch
    enforcement must not use live evidence.
    """

    def __init__(self, directory: Path, tenant: str, workflow_ref: str):
        self.directory = directory
        self.tenant = require_ref(tenant)
        self.workflow_ref = require_ref(workflow_ref)
        _require(directory.is_absolute() and directory.resolve(strict=True) == directory)
        self.path = directory / f"live-authority-{workflow_ref}.json"

    def _document(self, *, engagement: str | None = None) -> dict[str, Any]:
        if engagement == PUBLIC_EVE_ENGAGEMENT:
            return _public_eve_document(self.directory, self.tenant, self.workflow_ref)
        keys = _read_private(self.directory / "live-authority-key.json", 4096)
        envelope = _read_private(self.path, 32768)
        _require(set(keys) == {"key"} and set(envelope) == {"grant", "seal_sha256"})
        key, body, signature = keys["key"], envelope["grant"], envelope["seal_sha256"]
        _require(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key))
        _require(isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature))
        _require(
            isinstance(body, dict)
            and _FIELDS <= body.keys()
            and body.keys() <= _FIELDS | {"slack_verifiers", "engagement_ledger_required"}
        )
        _require(body.get("engagement_ledger_required", True) is True)
        _require(
            hmac.compare_digest(
                signature,
                hmac.digest(bytes.fromhex(key), _canonical(body).encode(), "sha256").hex(),
            )
        )
        if "engagement_ledger_required" not in body:
            # Checked after the seal so the guidance is only given for a self-consistent grant.
            raise IntakeError(LEDGER_REQUIRED_MISSING_MESSAGE)
        _require(body["schema_version"] == SCHEMA and body["state"] == "current")
        _require(body["tenant"] == self.tenant and body["workflow_ref"] == self.workflow_ref)
        _require(type(body["expires_at"]) is int and int(time.time()) < body["expires_at"] < 2**63)
        for name in ("engagement_epoch", "dataset_ref", "dataset_revision", "custodian"):
            require_ref(body[name])
        _require(isinstance(body["actors"], dict) and len(body["actors"]) <= 128)
        for actor, roles in body["actors"].items():
            require_ref(actor)
            _require(isinstance(roles, list) and all(isinstance(r, str) for r in roles))
            _require(set(roles) <= _ROLES and len(roles) == len(set(roles)))
        _require("custodian" in body["actors"].get(body["custodian"], []))
        _require(isinstance(body["grants"], list) and 0 < len(body["grants"]) <= 50)
        resources = set()
        for raw in body["grants"]:
            _require(isinstance(raw, dict) and set(raw) == FeedGrant.__dataclass_fields__.keys())
            _require(raw["kind"] in {"decision", "independent_outcome"})
            for name in (
                "resource",
                "revision",
                "source_revision",
                "deciding_namespace",
                "lease_ref",
            ):
                require_ref(raw[name])
            _require(raw["resource"] not in resources)
            resources.add(raw["resource"])
            _require(type(raw["checkpoint"]) is int and 0 <= raw["checkpoint"] < 2**63)
            if raw["kind"] == "independent_outcome":
                require_ref(raw["verifier"])
            else:
                _require(raw["verifier"] is None)
        assignments = body.get("slack_verifiers", {})
        _require(isinstance(assignments, dict) and len(assignments) <= 50)
        for resource, subject in assignments.items():
            _require(isinstance(subject, str) and re.fullmatch(r"[UW][A-Z0-9]{2,31}", subject))
            _require("verify" in body["actors"].get(subject, []))
            _require(
                any(
                    g["resource"] == resource
                    and g["kind"] == "independent_outcome"
                    and g["verifier"] == subject
                    for g in body["grants"]
                )
            )
        return dict(body)

    def engagement_gate(self, scope: LiveScope) -> EngagementLedger:
        """Open the engagement ledger; always enforcing, never None.

        `_document` has already refused a grant whose `engagement_ledger_required` is absent
        (`engagement_ledger_required_missing`) or anything other than true. The seal is a
        locally keyed HMAC with a co-located key; it proves self-consistency only, so anyone
        with write access to the directory can mint or alter a grant (though one without the
        requirement is refused), and could also replace the ledger itself.
        """
        body = self._document(engagement=scope.engagement_epoch)
        _require(_digest(body) == scope.authority_revision)
        try:
            ledger = EngagementLedger(self.directory, existing_only=True)
            constraints = (
                {"authority_digest": scope.authority_revision}
                if scope.engagement_epoch == PUBLIC_EVE_ENGAGEMENT
                else {}
            )
            for grant in scope.grants:
                checkpoint = ledger.live_gate(
                    scope.tenant,
                    scope.engagement_epoch,
                    grant.resource,
                    grant.lease_ref,
                    **constraints,
                )
                if grant.checkpoint < checkpoint:
                    raise ValueError("source_checkpoint_mismatch")
        except (ValueError, sqlite3.Error):
            raise IntakeError("engagement_epoch_hold") from None
        return ledger

    @contextmanager
    def guard(self, actor: IntakePrincipal, workflow_ref: str) -> Iterator[LiveScope]:
        _require(actor.tenant == self.tenant and workflow_ref == self.workflow_ref)
        training = LocalTrainingStore(
            self.directory / "training.sqlite3", self.tenant, existing_only=True
        )
        with training.engagement_guard(read_only=True):
            engagement = training.engagement_id
            public_eve = engagement == PUBLIC_EVE_ENGAGEMENT
            _require(not public_eve or actor.role == "slack")
            body = self._document(engagement=engagement)
            _require(body["engagement_epoch"] == engagement)
            roles = body["actors"].get(actor.actor, [])
            _require(bool(roles))
            # Check admitted identity separately from the signed live permissions.
            _require_admitted_workflow(
                self.directory,
                self.tenant,
                workflow_ref,
                engagement,
                body["grants"][0]["resource"] if public_eve else None,
            )
            scope = LiveScope(
                self.tenant,
                self.workflow_ref,
                body["engagement_epoch"],
                body["dataset_ref"],
                body["dataset_revision"],
                tuple(FeedGrant(**grant) for grant in body["grants"]),
                "custodian" in roles,
                "intake" in roles,
                "inspect" in roles,
                body["custodian"],
                body["expires_at"],
                _digest(body),
                tuple(sorted(body.get("slack_verifiers", {}).items())),
                "verify" in roles and actor.role == "slack",
                "workflow_owner" in roles and actor.role == "slack",
            )
            pin = (
                EngagementLedger(self.directory, existing_only=True).pin()
                if public_eve
                else nullcontext()
            )
            with pin:
                self.engagement_gate(scope)
                yield scope
                _require(self._document(engagement=engagement) == body)


def enroll_public_eve_source(directory: Path, organization: str, workflow: str) -> None:
    """Enroll one signed, read-only public source through the native stores."""
    authority = PrivateLiveAuthority(directory, organization, workflow)
    training = LocalTrainingStore(directory / "training.sqlite3", organization, existing_only=True)
    engagement = PUBLIC_EVE_ENGAGEMENT
    with training.engagement_guard(engagement_id=engagement):
        body = authority._document(engagement=engagement)
        grant = FeedGrant(**body["grants"][0])
        intake = DurableIntake(directory, LocalLiveIntake(authority, body["custodian"]))
        ledger = EngagementLedger(directory)
        with ledger.pin(exclusive=True):
            _require(authority._document(engagement=engagement) == body)
            recorded = ledger.record_engagement(
                organization,
                engagement,
                lease_ref=grant.lease_ref,
                authority_digest=_digest(body),
                resources=(grant.resource,),
                lineage_ref=grant.source_revision,
                checkpoint=grant.checkpoint,
                budget_limit=0,
            )
            _require(recorded.state in {"recorded", "active"})
            intake.enroll_public_eve_workflow(organization, workflow, grant.resource)
            _require(authority._document(engagement=engagement) == body)
            ledger.activate(organization, engagement)


class LocalLiveIntake:
    """The OPE-430 typed admission port backed by the actual durable binding store."""

    def __init__(self, authority: PrivateLiveAuthority, actor: str):
        self.authority = authority
        self.principal = IntakePrincipal(authority.tenant, require_ref(actor), "intake")
        self.live = LiveEvidence(authority.directory, authority)

    def historical(self, actor: IntakePrincipal, request: HistoricalPair) -> None:
        return None

    def starter(self, actor: IntakePrincipal, request: Starter) -> None:
        return None

    def benchmark(self, actor: IntakePrincipal, workflow_ref: str) -> None:
        return None

    @contextmanager
    def guard(self, actor: IntakePrincipal) -> Iterator[None]:
        _require(actor == self.principal)
        with self.authority.guard(actor, self.authority.workflow_ref) as scope:
            _require(scope.can_ingest)
            yield

    def resolve(
        self, feed_binding_ref: str, authenticated_actor: IntakePrincipal
    ) -> LiveBinding | None:
        if authenticated_actor != self.principal:
            return None
        return self.live.resolve(feed_binding_ref, authenticated_actor)

    def permits_live_revision(
        self, actor: IntakePrincipal, binding: LiveBinding, source_revision: str
    ) -> bool:
        with self.authority.guard(actor, self.authority.workflow_ref) as scope:
            return scope.can_ingest and any(
                grant.resource == binding.resource
                and grant.revision == binding.grant_revision
                and grant.source_revision == source_revision == binding.source_revision
                for grant in scope.grants
            )

    def discover(self, actor: IntakePrincipal, *, limit: int, cursor: str | None) -> CatalogPage:
        _require(type(limit) is int and 1 <= limit <= 50)
        with self.authority.guard(actor, self.authority.workflow_ref) as scope:
            _require(scope.can_ingest)
            try:
                with self.live._db() as db:
                    rows = db.execute(
                        "SELECT ref FROM live_bindings WHERE tenant=? AND workflow=? AND epoch=? "
                        "AND successor IS NULL ORDER BY ref",
                        (scope.tenant, scope.workflow_ref, scope.engagement_epoch),
                    ).fetchall()
            except FileNotFoundError:
                _require(
                    not any(
                        os.path.lexists(str(self.live.path) + suffix)
                        for suffix in ("-wal", "-shm", "-journal")
                    )
                )
                _require(cursor is None)
                return CatalogPage(())
            feeds = []
            for row in rows:
                binding = self.resolve(row[0], actor)
                if binding and binding.state == "current":
                    feeds.append(
                        CatalogFeed(
                            row[0],
                            binding.binding_version,
                            binding.feed_kind,
                            binding.source_revision,
                        )
                    )
            if cursor is not None:
                positions = [i for i, feed in enumerate(feeds) if feed.feed_binding_ref == cursor]
                _require(len(positions) == 1)
                feeds = feeds[positions[0] + 1 :]
            page = feeds[:limit]
            return CatalogPage(
                tuple(page), page[-1].feed_binding_ref if len(feeds) > limit else None
            )

    def live_reader_available(self, actor: IntakePrincipal, workflow_ref: str) -> bool:
        from opentour_cell.pilot.live_reader import available

        return available(self.authority, actor, workflow_ref)


def open_live_intake(selection: Path) -> tuple[IntakePrincipal, DurableIntake]:
    body = _read_private(selection, 4096)
    _require(set(body) == {"schema_version", "tenant", "workflow_ref", "actor"})
    _require(body["schema_version"] == SELECTION_SCHEMA)
    authority = PrivateLiveAuthority(selection.parent, body["tenant"], body["workflow_ref"])
    intake = LocalLiveIntake(authority, body["actor"])
    with intake.guard(intake.principal):
        return intake.principal, DurableIntake(selection.parent, intake)
