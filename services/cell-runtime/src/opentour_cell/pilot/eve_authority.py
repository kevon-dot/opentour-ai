"""Authorize the one preallocated EVE fit against the current plan and issuer-signed cap."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import learning_runs as lr
from opentour_cell.pilot.eve_exchange import Exchange, digest, run_ref
from opentour_cell.pilot.learning_mandate import PUBLIC_EVE_MANDATE, LearningMandates
from opentour_cell.pilot.mandate_fit_ledger import MandateFitLedger
from opentour_cell.pilot.operating_point import digest as plan_digest
from opentour_cell.pilot.repair_bundle import _read
from opentour_cell.pilot.slack_learning import LearningScope

CAP_FILE = "eve-spend-mandate.json"
SELECTION_FILE = "eve-learning-selection.json"
REGISTRY_FILE = "pilot-issuer-registry.json"
EVE = "b4965c4acbb27299078e4f97171530644fcc839f"
EVE_TASK = "eve.question-evidence.v1"
PUBLIC_EVE_ENGAGEMENT = "public-eve-rehearsal"
REF_FIELDS = {
    "tenant",
    "engagement_id",
    "workspace",
    "channel",
    "reviewer",
    "workflow",
    "dataset",
    "mandate_id",
    "reservation_ref",
    "payer_ref",
    "plan_ref",
    "benchmark_ref",
    "host_ref",
}
HASH_FIELDS = {
    "dataset_revision",
    "mandate_revision",
    "development_sha256",
    "protected_sha256",
    "fit_intent_digest",
}
INT_FIELDS = {"starts_at", "deadline", "max_cents", "hourly_cents", "steps", "max_rows"}


@dataclass(frozen=True)
class Grant:
    plan_ref: str
    reservation_ref: str
    benchmark_ref: str
    reviewer: str
    max_cents: int
    spec: dict[str, Any]
    can_control: bool = False


def parse_grant(payload: dict[str, object], now: float, *, read_only: bool = False) -> Grant:
    spec = payload.get("reservation")
    required = REF_FIELDS | HASH_FIELDS | INT_FIELDS | {"model_revision", "image_id"}
    if (
        set(payload)
        != {"profile_version", "tenant", "engagement_id", "issued_at", "not_after", "reservation"}
        or payload["profile_version"] != "1.0"
        or not isinstance(spec, dict)
        or (
            set(spec) != required and set(spec) != required | {"scan_generation", "source_snapshot"}
        )
    ):
        raise ValueError("invalid_eve_spend_mandate")
    if (
        any(
            not isinstance(spec[k], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", spec[k])
            for k in REF_FIELDS
        )
        or any(
            not isinstance(spec[k], str) or not re.fullmatch(r"[0-9a-f]{64}", spec[k])
            for k in HASH_FIELDS
        )
        or any(type(spec[k]) is not int for k in INT_FIELDS)
        or (
            "scan_generation" in spec
            and (
                type(spec["scan_generation"]) is not int
                or spec["scan_generation"] < 1
                or not isinstance(spec["source_snapshot"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", spec["source_snapshot"])
            )
        )
        or spec["model_revision"] != EVE
        or not isinstance(spec["image_id"], str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", spec["image_id"])
        or spec["tenant"] != payload["tenant"]
        or spec["engagement_id"] != payload["engagement_id"]
        or spec["development_sha256"] == spec["protected_sha256"]
    ):
        raise ValueError("invalid_eve_reservation")
    try:
        start = datetime.fromisoformat(str(payload["issued_at"]))
        end = datetime.fromisoformat(str(payload["not_after"]))
        valid_time = (
            start.utcoffset() is not None
            and end.utcoffset() is not None
            and start.timestamp() <= spec["starts_at"] <= now
            and spec["starts_at"] < spec["deadline"] <= end.timestamp()
            and (read_only or now < spec["deadline"])
        )
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("invalid_eve_window") from error
    window = spec["deadline"] - spec["starts_at"]
    if (
        not valid_time
        or not 8 <= spec["steps"] <= 16
        or not 1 <= spec["max_rows"] <= 5000
        or not 0 <= spec["hourly_cents"]
        or spec["max_cents"] < 0
        or (window * spec["hourly_cents"] + 3599) // 3600 > spec["max_cents"]
    ):
        raise ValueError("eve_window_outside_cap")
    return Grant(
        spec["plan_ref"],
        spec["reservation_ref"],
        spec["benchmark_ref"],
        spec["reviewer"],
        spec["max_cents"],
        spec,
    )


def _signed_grant(directory: Path, *, read_only: bool = False) -> Grant:
    from opentour_cell.pilot.signed_records import (
        MAX_CONFIG_BYTES,
        SPEND_MANDATE_PURPOSE,
        PilotVerifier,
    )

    raw = _read(directory / CAP_FILE, 32768)
    registry = _read(directory / REGISTRY_FILE, MAX_CONFIG_BYTES)
    return parse_grant(
        PilotVerifier(registry).verify(raw, SPEND_MANDATE_PURPOSE),
        time.time(),
        read_only=read_only,
    )


def _check_record(grant: Grant, execution_id: str, record: fd.Json) -> None:
    """Match the dispatcher's canonical record to every overlapping signed dimension."""
    spec = grant.spec
    bound, model = record["bound"], record["model"]
    if (
        execution_id != grant.reservation_ref
        or record["intent_digest"] != spec["fit_intent_digest"]
        or ("eve_proposal_digest" in record and record["eve_proposal_digest"] != digest(spec))
        or record["development_digest"] != spec["development_sha256"]
        or ("source_snapshot" in spec and record.get("snapshot_ref") != spec["source_snapshot"])
        or record["tenant"] != spec["tenant"]
        or record["engagement"] != spec["engagement_id"]
        or record["mandate_id"] != spec["mandate_id"]
        or record["mandate_revision"] != spec["mandate_revision"]
        or record["owner_id"] != grant.reviewer
        or record["payer"] != spec["payer_ref"]
        or "plan-" + record["plan_revision"][:40] != grant.plan_ref
        or record["benchmark_revision"] != grant.benchmark_ref
        or model["route"] != "local_open_weight"
        or model["immutable_revision"] != EVE
        or model["account_or_host"] != spec["host_ref"]
        or bound["currency"] != "USD"
        or bound["maximum_minor_units"] != grant.max_cents
        or bound["maximum_steps"] != spec["steps"]
        or bound["maximum_rows"] != spec["max_rows"]
        or bound["maximum_seconds"] != spec["deadline"] - spec["starts_at"]
    ):
        raise ValueError("eve_fit_reservation_changed")


def check_public_training_intake(
    directory: Path, organization: str, mandate_id: str, revision: object, *, deadline: int
) -> fd.Json:
    """Read explicit training consent for the dedicated public EVE rehearsal."""
    from opentour_cell.pilot import source_intake

    if mandate_id != PUBLIC_EVE_MANDATE:
        raise ValueError("eve_public_mandate_required")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError("eve_authenticated_public_intake_required")
    # The verified paired EVE residual, checked by reserve, supplies recurrence on this route.
    current = source_intake.check_current_intake(
        directory, organization, PUBLIC_EVE_ENGAGEMENT, revision
    )
    expiry = current["training_expires_at"]
    source_intake.require(
        current["training_authorized"] is True and type(expiry) is int and time.time() < expiry,
        "source_training_not_authorized",
    )
    source_intake.require(deadline <= expiry, "eve_fit_outside_source_consent_window")
    return current


def _require_public_intake(directory: Path, spec: fd.Json, revision: object) -> None:
    """Check the exact committed public intake before admission or an active permit."""
    if spec["engagement_id"] != PUBLIC_EVE_ENGAGEMENT:
        return
    current = check_public_training_intake(
        directory, spec["tenant"], spec["mandate_id"], revision, deadline=spec["deadline"]
    )
    if current["workflow"] != spec["workflow"] or current["dataset_id"] != spec["dataset"]:
        raise ValueError("eve_authenticated_public_intake_changed")


@contextmanager
def _public_fit_source(directory: Path, spec: fd.Json) -> Iterator[None]:
    from opentour_cell.pilot.live_authority import public_eve_source_guard

    with public_eve_source_guard(directory, spec["tenant"], spec["workflow"]) as source:
        if (source["dataset_ref"], source["dataset_revision"]) != (
            spec["dataset"],
            spec["dataset_revision"],
        ):
            raise ValueError("eve_public_fit_source_changed")
        if spec["deadline"] > source["expires_at"]:
            raise ValueError("eve_public_fit_source_expiry")
        yield


@contextmanager
def _public_reservation_source(directory: Path, record: fd.Json) -> Iterator[None]:
    grant = _signed_grant(directory)
    _check_record(grant, record["execution_id"], record)
    with _public_fit_source(directory, grant.spec):
        yield


class EveAuthority:
    def __init__(self, directory: Path, organization: str, workspace: str, channel: str) -> None:
        self.directory = directory
        self.organization, self.workspace, self.channel = organization, workspace, channel

    @property
    def configured(self) -> bool:
        return os.path.lexists(self.directory / SELECTION_FILE)

    def _grant(self, *, read_only: bool = False) -> Grant:
        return _signed_grant(self.directory, read_only=read_only)

    def _reservation(
        self, grant: Grant, *, read_only: bool = False, require_current_intake: bool = False
    ) -> tuple[MandateFitLedger, fd.LedgerEntry]:
        """Bind the Slack request to the dispatcher's existing priced reservation."""
        spec = grant.spec
        mandates = LearningMandates(self.directory, spec["tenant"], spec["engagement_id"])
        ledger = MandateFitLedger(mandates)
        entry = ledger.get(grant.reservation_ref)
        if entry is None:
            raise ValueError("eve_fit_reservation_required")
        _check_record(grant, entry.execution_id, entry.record)
        execution = entry.execution
        if execution.stage == fd.Stage.RESERVED or require_current_intake:
            _require_public_intake(self.directory, spec, entry.record.get("eve_intake_revision"))
        if (
            (not read_only and execution.charged_minor_units != grant.max_cents)
            or (not read_only and execution.cancel_requested)
            or (
                not read_only
                and execution.stage
                not in {fd.Stage.RESERVED, fd.Stage.SUBMITTING, fd.Stage.RUNNING}
            )
            or (
                execution.stage != fd.Stage.RESERVED
                and execution.job_ref != run_ref(grant.reservation_ref, spec)
            )
        ):
            raise ValueError("eve_fit_reservation_changed")
        return ledger, entry

    def _check_scan(self, grant: Grant, *, claim: bool) -> None:
        from opentour_cell.pilot import eve_scan

        if "scan_generation" in grant.spec or eve_scan.installed(self.directory):
            scanner = eve_scan.EveScanService(
                self.directory, self.organization, self.workspace, self.channel
            )
            scanner.check_proposal(grant.spec, claim=claim)

    @contextmanager
    def source_effect(self, grant: Grant, *, required: bool = True) -> Iterator[None]:
        """Hold source authority across a productive operation under the training guard."""
        if not required or grant.spec["engagement_id"] != PUBLIC_EVE_ENGAGEMENT:
            yield
            return
        with _public_fit_source(self.directory, grant.spec):
            self._reservation(grant, read_only=True, require_current_intake=True)
            yield

    def proposed_run(self, grant: Grant) -> str | None:
        """Project a current scanner-bound reservation without claiming it."""
        with self.source_effect(grant):
            if "scan_generation" not in grant.spec:
                return None
            self._check_scan(grant, claim=False)
            return run_ref(grant.reservation_ref, grant.spec)

    def claim(self, grant: Grant, *, pending_admission: bool = True) -> None:
        """Claim one already charged execution after the Slack HMAC has been verified."""
        ledger, entry = self._reservation(grant, require_current_intake=pending_admission)
        self._check_scan(grant, claim=True)
        if entry.execution.stage == fd.Stage.RESERVED:
            job = run_ref(grant.reservation_ref, grant.spec)
            ledger.transition(
                entry.execution_id,
                version=entry.execution.version,
                execution=replace(
                    entry.execution,
                    stage=fd.Stage.SUBMITTING,
                    job_ref=job,
                    submissions=1,
                    lease_owner=job,
                    lease_until=grant.spec["deadline"],
                    submitted_at=time.time(),
                ),
                event="eve_slack_approval",
            )

    def acknowledge(self, grant: Grant, job: dict[str, Any], *, finished: bool) -> None:
        # Active acknowledgement precedes permit renewal. Terminal accounting records prior use.
        ledger, entry = self._reservation(
            grant, read_only=True, require_current_intake=not finished
        )
        ex = entry.execution
        if ex.job_ref != job["run_ref"]:
            raise ValueError("eve_fit_reservation_changed")
        if ex.stage == fd.Stage.SUBMITTING and job["trainer_id"]:
            # A terminal receipt may carry the first observation of the exact trainer.
            entry = ledger.transition(
                entry.execution_id,
                version=ex.version,
                execution=replace(ex, stage=fd.Stage.RUNNING, evidence_ref=job["run_ref"]),
                event="eve_trainer_acknowledged",
            )
            ex = entry.execution
        if not finished or ex.stage in {fd.Stage.HELD, fd.Stage.SETTLED}:
            return
        # A terminal optimizer receipt does not measure provider charges. Preserve the
        # full charge until the authorized reconciler supplies the provider's bill.
        ledger.transition(
            entry.execution_id,
            version=ex.version,
            execution=replace(
                ex,
                stage=fd.Stage.HELD,
                hold_reason="usage_unverifiable",
                lease_until=0,
                lease_owner="",
                evidence_ref=job["run_ref"],
            ),
            event="eve_trainer_finished_awaiting_usage",
        )

    @contextmanager
    def _current_plan(
        self, scope: LearningScope, grant: Grant, *, write: bool
    ) -> Iterator[tuple[lr.LearningPlan, bool]]:
        spec = grant.spec
        if (
            scope != scope_from(spec)
            or self.organization != scope.organization
            or self.workspace != scope.workspace
            or self.channel != spec["channel"]
        ):
            raise ValueError("eve_scope_changed")
        authority = lr.LocalLearningRunGrant(self.directory / SELECTION_FILE)
        principal = authority.principal
        if (
            principal.channel != "slack"
            or principal.actor != scope.actor
            or principal.tenant != scope.organization
            or principal.role != "owner"
        ):
            raise ValueError("eve_reviewer_not_enrolled")
        with authority.guard(principal, write=write) as enrolled:
            if (
                enrolled.engagement_epoch != scope.engagement
                or enrolled.workflow_ref != scope.workflow
                or enrolled.mandate_id != spec["mandate_id"]
                or "read" not in enrolled.permissions
                or (write and not {"start", "cancel"} <= enrolled.permissions)
            ):
                raise ValueError("eve_permission_changed")
            mandate = lr.LocalMandateSource(self.directory).current(enrolled, principal)
            plan = lr.SealedPlanSource(self.directory).current_plan(enrolled, mandate)
            if (
                mandate.state != "active"
                or not mandate.training
                or mandate.max_fits < 1
                or mandate.max_runs < 1
                or mandate.mandate_revision != spec["mandate_revision"]
                or not isinstance(plan, lr.LearningPlan)
                or not plan.training_capable
                or plan.tenant != scope.organization
                or plan.engagement_epoch != scope.engagement
                or plan.workflow_ref != scope.workflow
                or plan.mandate_id != mandate.mandate_id
                or plan.mandate_revision != mandate.mandate_revision
                or plan.plan_ref != grant.plan_ref
                or ("source_snapshot" in spec and plan.source_revision != spec["source_snapshot"])
                or plan.benchmark_ref != grant.benchmark_ref
                or plan.model_route_ref != "eve-24b-qlora"
            ):
                raise ValueError("eve_proposal_changed")
            yield plan, {"start", "cancel"} <= enrolled.permissions

    @contextmanager
    def current(self, scope: LearningScope, *, write: bool) -> Iterator[Grant]:
        grant = self._grant(read_only=not write)
        with self._current_plan(scope, grant, write=write) as (_, permits_control):
            _, entry = self._reservation(grant, read_only=not write)
            if entry.execution.stage == fd.Stage.RESERVED:
                self._check_scan(grant, claim=False)
            yield replace(
                grant,
                can_control=permits_control
                and time.time() < grant.spec["deadline"]
                and not entry.execution.cancel_requested
                and entry.execution.stage
                in {fd.Stage.RESERVED, fd.Stage.SUBMITTING, fd.Stage.RUNNING},
            )


class _EveReservationDispatcher(fd.FitDispatcher):
    """Validate the signed EVE price before preflight and again inside the native charge."""

    public_intake_revision: str | None = None

    def _authorize(self, record: fd.Json) -> str:
        try:
            from opentour_cell.pilot.signed_records import PilotRecordRefused
        except ImportError as error:
            raise fd.DispatchError("eve_reservation_unauthorized") from error

        assert isinstance(self.ledger, MandateFitLedger)
        native = self.ledger.mandates
        try:
            grant = _signed_grant(native.directory)
            spec = grant.spec
            if (
                "scan_generation" not in spec
                or spec["engagement_id"] != native.engagement
                or record["model"]["task"] != EVE_TASK
            ):
                raise ValueError("eve_source_bound_reservation_required")
            _check_record(grant, record["execution_id"], record)
            _require_public_intake(native.directory, spec, record.get("eve_intake_revision"))
            current = EveAuthority(
                native.directory, native.organization, spec["workspace"], spec["channel"]
            )
            # The native ledger already holds the engagement's write guard at commit. A read
            # guard here observes its current enrollment without taking a second writer lock.
            with current._current_plan(scope_from(spec), grant, write=False) as (
                plan,
                permits_control,
            ):
                if not permits_control or plan_digest(plan.document()) != record["plan_revision"]:
                    raise ValueError("eve_permission_changed")
                current._check_scan(grant, claim=False)
            return digest(spec)
        except (
            ImportError,
            OSError,
            sqlite3.Error,
            ValueError,
            KeyError,
            TypeError,
            PilotRecordRefused,
        ) as error:
            raise fd.DispatchError("eve_reservation_unauthorized") from error

    def _admission_record(
        self, request: fd.DispatchRequest, expected_id: str | None
    ) -> tuple[fd.Json, fd._Authority]:
        record, standing = super()._admission_record(request, expected_id)
        if request.engagement == PUBLIC_EVE_ENGAGEMENT:
            record["eve_intake_revision"] = self.public_intake_revision
        # Image, protected split and absolute deadline are signed but not fields of the
        # dispatch intent. Preserve their original commitment in the native reservation.
        record["eve_proposal_digest"] = self._authorize(record)
        return record, standing

    def _recheck(self, record: fd.Json, usage: fd.LedgerUsage) -> None:
        super()._recheck(record, usage)
        self._authorize(record)

    @staticmethod
    def _require_pending(entry: fd.LedgerEntry) -> None:
        if "eve_proposal_digest" not in entry.record:
            raise fd.DispatchError("eve_reservation_unauthorized")
        bound = entry.record.get("bound")
        if (
            entry.execution.stage != fd.Stage.RESERVED
            or entry.execution.cancel_requested
            or entry.execution.hold_reason
            or not isinstance(bound, dict)
            or entry.execution.charged_minor_units != bound.get("maximum_minor_units")
        ):
            raise fd.DispatchError("eve_reservation_inactive")

    def _get(self, execution_id: str) -> fd.LedgerEntry | None:
        entry = super()._get(execution_id)
        if entry is not None:
            self._require_pending(entry)
            self._authorize(entry.record)
        return entry

    def _admit(
        self,
        request: fd.DispatchRequest,
        client: str,
        operation_key: str,
        *,
        expected_id: str | None = None,
    ) -> fd.LedgerEntry:
        entry = super()._admit(request, client, operation_key, expected_id=expected_id)
        # Native retries return the actual existing row without rerunning the new-charge check.
        self._require_pending(entry)
        if entry.replayed:
            self._authorize(entry.record)
        return entry


def reservation_dispatcher(
    dispatcher: fd.FitDispatcher,
    request: fd.DispatchRequest,
    *,
    public_intake_revision: str | None = None,
) -> fd.FitDispatcher:
    """Choose the checked reserve-only port for the EVE task or its pinned base model."""
    if request.binding.immutable_revision != EVE and request.binding.task != EVE_TASK:
        return dispatcher
    ledger = dispatcher.ledger
    if (
        not isinstance(ledger, MandateFitLedger)
        or not isinstance(dispatcher.mandates, LearningMandates)
        or dispatcher.mandates.path != ledger.mandates.path
        or dispatcher.mandates.scope != ledger.mandates.scope
    ):
        raise lr.LedgerHold("fit_intent_requires_reconciliation")
    if request.engagement == PUBLIC_EVE_ENGAGEMENT:
        ledger = MandateFitLedger(
            ledger.mandates,
            reserve_guard=partial(_public_reservation_source, ledger.mandates.directory),
        )
    checked = _EveReservationDispatcher(
        ledger=ledger,
        mandates=dispatcher.mandates,
        preflight=dispatcher.preflight,
        routing=dispatcher.routing,
        evidence=dispatcher.evidence,
        development=dispatcher.development,
        worker_id=dispatcher.worker_id,
        clock=dispatcher.clock,
        lease_seconds=dispatcher.lease_seconds,
    )
    checked.public_intake_revision = public_intake_revision
    return checked


def scope_from(spec: dict[str, Any]) -> LearningScope:
    return LearningScope(
        spec["tenant"],
        spec["engagement_id"],
        spec["workspace"],
        spec["reviewer"],
        spec["workflow"],
        spec["dataset"],
        spec["dataset_revision"],
    )


def renew_host_permit(directory: Path, organization: str) -> None:
    """Reconcile admitted terminal receipts and renew only a currently authorized live fit."""
    selected = os.path.lexists(directory / SELECTION_FILE)
    if not selected and not os.path.lexists(directory / "eve-exchange" / "controls.sqlite3"):
        return
    from opentour_cell.pilot.eve_learning_service import EveLearningService
    from opentour_cell.pilot.signed_records import PilotRecordRefused

    try:
        exchange = Exchange(directory / "eve-exchange")
        finished = exchange.unreported()
    except (OSError, ValueError, sqlite3.Error):
        return
    for row in finished:
        # Closure can only retain an existing charge and hold its exact previously claimed job.
        # It must remain possible after withdrawal, expiry or deletion of the grant selection.
        try:
            spec = row["spec"]
            if spec["tenant"] != organization or row["spec_digest"] != digest(spec):
                continue
            grant = Grant(
                spec["plan_ref"],
                spec["reservation_ref"],
                spec["benchmark_ref"],
                spec["reviewer"],
                spec["max_cents"],
                spec,
            )
            authority = EveAuthority(directory, organization, spec["workspace"], spec["channel"])
            authority.acknowledge(grant, row, finished=True)
            exchange.mark_reported(row)
        except (KeyError, TypeError, OSError, ValueError, sqlite3.Error):
            continue
    if not selected:
        return
    try:
        job = exchange.active()
        if job is None:
            return
        spec = job["spec"]
        authority = EveAuthority(directory, organization, spec["workspace"], spec["channel"])
        scope = scope_from(spec)
        with authority.current(scope, write=True) as grant:
            if digest(grant.spec) != job["spec_digest"]:
                return
            EveLearningService(authority, exchange, directory, spec["channel"]).verify_start(
                scope, grant.plan_ref, job["approval_key"], digest(grant.spec)
            )
            with authority.source_effect(grant):
                authority.acknowledge(grant, job, finished=False)
                exchange.renew(grant.reservation_ref, digest(grant.spec))
    except (KeyError, TypeError, OSError, ValueError, sqlite3.Error, PilotRecordRefused):
        # The last permit expires without reauthorizing an uncertain fit.
        return
