"""Prepare one exact public EVE spend request for independent signing."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opentour_journal.models import JournalError, strict_json

from opentour_cell.pilot import eve_authority as ea
from opentour_cell.pilot import eve_task, source_intake
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import learning_runs as lr
from opentour_cell.pilot import model_connector as mc
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot.eve_scan import EveScanService
from opentour_cell.pilot.intake_mcp import IntakePrincipal
from opentour_cell.pilot.learning_mandate import PUBLIC_EVE_MANDATE as MANDATE
from opentour_cell.pilot.live_authority import PrivateLiveAuthority
from opentour_cell.pilot.operating_point import digest
from opentour_cell.pilot.repair_bundle import _read

ENGAGEMENT = ea.PUBLIC_EVE_ENGAGEMENT
REGISTRY = "public-eve-rehearsal-training-issuers"
PROFILE = "eve-24b-qlora"
DRAFT_SCHEMA = "opentour.pilot.eve-reservation-draft.v1"
HOST_FIELDS = frozenset({"case_ref", "family_ref", "messages", "answer"})
_HASH = re.compile(r"[0-9a-f]{64}")
_DRAFT_FIELDS = {
    "schema_version",
    "intake_revision",
    "development_sha256",
    "protected_sha256",
    "incumbent_ref",
    "benchmark_ref",
    "baseline_ref",
    "evaluation_id",
    "evaluation_revision",
    "grant_revision",
    "license_ref",
    "capability_receipt_ref",
    "recipe",
    "host_ref",
    "region",
    "credential_ref",
    "image_id",
    "issued_at",
    "not_after",
    "starts_at",
    "deadline",
    "max_cents",
    "hourly_cents",
    "max_rows",
}


@dataclass(frozen=True)
class Prepared:
    plan: lr.LearningPlan
    dispatch: fd.DispatchRequest
    spend: dict[str, Any]
    intake_revision: str
    authority_revision: str


@dataclass(frozen=True)
class ResidualBinding:
    """Projection of the independently authenticated current OPE-562 result."""

    intake_revision: str
    authority_revision: str
    source_revision: str
    generation: int
    evaluation_revision: str
    development_sha256: str
    protected_sha256: str
    host_ref: str
    image_id: str


@dataclass(frozen=True)
class Admission:
    dispatcher: fd.FitDispatcher
    residual: ResidualBinding
    current: Callable[[], bool] | None = None


@dataclass(frozen=True)
class NativeSource:
    discovery: dict[str, Any]
    receipt: dict[str, Any]
    authority: dict[str, Any]
    dataset_ref: str
    dataset_revision: str
    generation: int
    development_count: int


class ReservationHeld(ValueError):
    """A private reservation could not move forward."""


def _need(condition: object, reason: str) -> None:
    if not condition:
        raise ReservationHeld(reason)


def _draft(value: object, *, derive_evaluation: bool = False) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReservationHeld("invalid_eve_reservation_draft")
    fields = _DRAFT_FIELDS
    if derive_evaluation and "evaluation_revision" not in value:
        fields = fields - {"evaluation_revision"}
    _need(value.keys() == fields, "invalid_eve_reservation_draft")
    _need(
        value["schema_version"] == DRAFT_SCHEMA
        and all(
            isinstance(value[field], str) and _HASH.fullmatch(value[field])
            for field in ("intake_revision", "development_sha256", "protected_sha256")
        )
        and all(
            type(value[field]) is int
            for field in ("starts_at", "deadline", "max_cents", "hourly_cents", "max_rows")
        ),
        "invalid_eve_reservation_draft",
    )
    return value


def _checked_inputs(directory: Path, draft: dict[str, Any], native_development: int) -> None:
    def artifact(name: str) -> object:
        checksum = draft[name]
        wire = _read(directory / "eve-host-inputs" / f"{checksum}.json", 8 * 1024 * 1024)
        _need(hashlib.sha256(wire).hexdigest() == checksum, "eve_fit_artifact_changed")
        return strict_json(wire, limit=8 * 1024 * 1024)

    rows = artifact("development_sha256")
    membership = artifact("protected_sha256")
    _need(
        isinstance(rows, list)
        and 0 < len(rows) <= min(draft["max_rows"], native_development)
        and all(isinstance(row, dict) and row.keys() == HOST_FIELDS for row in rows)
        and isinstance(membership, dict)
        and membership.keys() == {"case_refs", "family_refs", "prompt_digests"}
        and all(isinstance(values, list) and values for values in membership.values()),
        "eve_fit_artifact_changed",
    )
    assert isinstance(rows, list) and isinstance(membership, dict)
    _need(
        all(
            isinstance(ref, str) and _HASH.fullmatch(ref)
            for values in membership.values()
            for ref in values
        ),
        "eve_fit_artifact_changed",
    )
    seen_cases = set(membership["case_refs"])
    protected_families = set(membership["family_refs"])
    seen_prompts = set(membership["prompt_digests"])
    for row in rows:
        case, family, messages, answer = (
            row["case_ref"],
            row["family_ref"],
            row["messages"],
            row["answer"],
        )
        _need(
            isinstance(case, str)
            and _HASH.fullmatch(case)
            and case not in seen_cases
            and isinstance(family, str)
            and _HASH.fullmatch(family)
            and family not in protected_families
            and isinstance(answer, str)
            and answer.strip()
            and isinstance(messages, list)
            and len(messages) == 2
            and all(
                isinstance(message, dict)
                and message.keys() == {"role", "content"}
                and message["role"] == role
                and isinstance(message["content"], str)
                and message["content"].strip()
                for message, role in zip(messages, ("system", "user"), strict=True)
            ),
            "eve_fit_artifact_changed",
        )
        prompt = hashlib.sha256(
            json.dumps(messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        _need(prompt not in seen_prompts, "eve_fit_artifact_changed")
        seen_prompts.add(prompt)
        seen_cases.add(case)


def _native_source(
    directory: Path, service: EveScanService, owner: str, intake_revision: str, *, deadline: int
) -> NativeSource:
    with service.current(owner, write=False) as discovery:
        _need(
            discovery["engagement_id"] == ENGAGEMENT
            and discovery["mandate_id"] == MANDATE
            and discovery["can_control"],
            "eve_public_mandate_required",
        )
        organization, workflow = discovery["tenant"], discovery["workflow"]
        authority = PrivateLiveAuthority(directory, organization, workflow)
        with authority.guard(IntakePrincipal(organization, owner, "slack"), workflow) as live:
            _need(
                live.can_inspect and live.engagement_epoch == ENGAGEMENT, "eve_public_scope_changed"
            )
            intake = ea.check_public_training_intake(
                directory, organization, MANDATE, intake_revision, deadline=deadline
            )
            store = lr.LocalLearningRunGrant(directory / ea.SELECTION_FILE).store
            _, source_grant = source_intake._verified_marker(store, intake_revision)
            ledger, source = source_intake._delegated_run(store, source_grant)
            native = ledger.dispatch_authority(MANDATE, source["run_id"], actor=source["delegate"])
            with service.read_db() as db:
                row = service.existing_row(db, discovery["binding"])
                _need(
                    row["state"] == "watching"
                    and row["source"] == source["source_revision"]
                    and row["generation"] >= 1
                    and row["last_scan"] is not None
                    and row["problem"] is None
                    and row["source_scope"] == discovery["discovery_revision"]
                    and intake["workflow"] == workflow
                    and intake["dataset_id"] == live.dataset_ref,
                    "eve_current_scan_required",
                )
                generation = int(row["generation"])
            return NativeSource(
                discovery,
                source,
                native,
                live.dataset_ref,
                live.dataset_revision,
                generation,
                int(intake["development_count"]),
            )


def _prepare_request(
    draft: dict[str, Any],
    context: NativeSource,
    binding: mc.ModelBinding,
    now: float,
) -> Prepared:
    discovery, source, native = context.discovery, context.receipt, context.authority
    revision = native["mandate_revision"]
    caps, starts, deadline = native["caps"], draft["starts_at"], draft["deadline"]
    cost, hourly = draft["max_cents"], draft["hourly_cents"]
    _need(
        native["profile"] == PROFILE
        and native["owner_id"] == discovery["reviewer"]
        and native["delegate"] == source["delegate"]
        and native["trainer"] != native["delegate"]
        and native["trainer"] != native["owner_id"]
        and native["delegate"] != native["owner_id"]
        and caps["max_fits"] == 1
        and 0 < cost <= caps["max_cost_cents"] <= 1000
        and 0 < hourly
        and 0
        < deadline - starts
        <= caps["max_seconds_per_fit"]
        <= caps["max_total_seconds"]
        <= 14400
        and deadline <= native["expires_at"]
        and now < deadline
        and 0 < draft["max_rows"] <= caps["max_rows_per_run"]
        and binding.model_ref == PROFILE
        and binding.task == ea.EVE_TASK
        and binding.immutable_revision == ea.EVE
        and binding.route is mc.Route.LOCAL
        and binding.account_or_host == draft["host_ref"]
        and binding.tenant == discovery["tenant"],
        "eve_public_fit_outside_authority",
    )
    recipe = fd.DispatchRecipe.from_json(draft["recipe"])
    _need(recipe.stopping_rule == fd.FIXED_STEPS, "eve_fixed_steps_required")
    plan = lr.LearningPlan(
        discovery["tenant"],
        ENGAGEMENT,
        discovery["workflow"],
        MANDATE,
        revision,
        source["source_revision"],
        draft["incumbent_ref"],
        draft["benchmark_ref"],
        draft["baseline_ref"],
        recipe.revision,
        PROFILE,
        True,
    )
    plan_revision = digest(plan.document())
    request = fd.DispatchRequest(
        plan.tenant,
        ENGAGEMENT,
        native["delegate"],
        MANDATE,
        source["run_id"],
        draft["evaluation_id"],
        draft["evaluation_revision"],
        plan_revision,
        binding,
        plan.benchmark_ref,
        draft["grant_revision"],
        draft["development_sha256"],
        HOST_FIELDS,
        mc.FitBound("USD", cost, deadline - starts, draft["max_rows"], recipe.step_limit),
        recipe,
        draft["license_ref"],
        draft["capability_receipt_ref"],
    ).validate()
    identity = fd.intent_key(
        plan.tenant, revision, plan.source_revision, plan_revision, fd.model_digest(binding)
    )
    reservation = {
        "tenant": plan.tenant,
        "engagement_id": ENGAGEMENT,
        "workspace": discovery["workspace"],
        "channel": discovery["channel"],
        "reviewer": discovery["reviewer"],
        "workflow": plan.workflow_ref,
        "dataset": context.dataset_ref,
        "dataset_revision": context.dataset_revision,
        "mandate_id": MANDATE,
        "mandate_revision": revision,
        "reservation_ref": fd.execution_id_for(identity),
        "payer_ref": native["payer"],
        "plan_ref": plan.plan_ref,
        "benchmark_ref": plan.benchmark_ref,
        "host_ref": binding.account_or_host,
        "model_revision": binding.immutable_revision,
        "image_id": draft["image_id"],
        "development_sha256": draft["development_sha256"],
        "protected_sha256": draft["protected_sha256"],
        "fit_intent_digest": digest(
            fd._canonical_intent(request, revision, plan.source_revision, native["payer"])
        ),
        "scan_generation": context.generation,
        "source_snapshot": plan.source_revision,
        "starts_at": starts,
        "deadline": deadline,
        "max_cents": cost,
        "hourly_cents": hourly,
        "steps": recipe.step_limit,
        "max_rows": draft["max_rows"],
    }
    spend = {
        "profile_version": "1.0",
        "tenant": plan.tenant,
        "engagement_id": ENGAGEMENT,
        "issued_at": draft["issued_at"],
        "not_after": draft["not_after"],
        "reservation": reservation,
    }
    ea.parse_grant(spend, now)
    return Prepared(plan, request, spend, draft["intake_revision"], discovery["authority_revision"])


def prepare(
    directory: Path,
    organization: str,
    workspace: str,
    channel: str,
    owner: str,
    draft_path: Path,
    *,
    proof_directory: Path | None = None,
) -> Prepared:
    # This reads the build-pinned root, not a registry or path selected by the operator.
    pin, _ = sr._load_root_pin()
    _need(pin.registry_id == REGISTRY, "eve_training_only_root_required")
    draft = _draft(
        strict_json(_read(draft_path, 32768)), derive_evaluation=proof_directory is not None
    )
    service = EveScanService(directory, organization, workspace, channel, existing_only=True)
    context = _native_source(
        directory, service, owner, draft["intake_revision"], deadline=draft["deadline"]
    )
    _checked_inputs(directory, draft, context.development_count)
    if proof_directory is not None:
        from opentour_cell.pilot.eve_public_admission import project_evaluation_revision

        revision = project_evaluation_revision(service, proof_directory, owner, draft)
        _need(
            draft.get("evaluation_revision", revision) == revision,
            "eve_evaluation_revision_changed",
        )
        draft["evaluation_revision"] = revision
    registry_path = directory / "eve-registry.json"
    # Enforce private permissions before passing the installed registry to its owning reader.
    _read(registry_path, 32768)
    registered = eve_task.EveRegistry(registry_path).require(PROFILE)
    _need(
        {eve_task.Capability.TRAIN, eve_task.Capability.GENERATE} <= registered.capabilities,
        "eve_model_not_trainable",
    )
    binding = eve_task.binding_for(
        registered,
        tenant=organization,
        route=mc.Route.LOCAL,
        region=draft["region"],
        credential_ref=draft["credential_ref"],
    )
    item = _prepare_request(draft, context, binding, time.time())
    service.check_proposal(item.spend["reservation"], claim=False)
    return item


def _exact_grant(directory: Path, item: Prepared) -> ea.Grant:
    verifier = sr.PilotVerifier(_read(directory / ea.REGISTRY_FILE, sr.MAX_CONFIG_BYTES))
    payload = verifier.verify(_read(directory / ea.CAP_FILE, 32768), sr.SPEND_MANDATE_PURPOSE)
    _need(payload == item.spend, "eve_signed_spend_changed")
    return ea.parse_grant(payload, time.time())


def reserve(
    directory: Path,
    current: Callable[[], Prepared],
    installed_admission: Callable[[Prepared], Admission],
) -> fd.DispatchStatus:
    """Use only a trusted installed admission port. The signed proposal is a separate input."""
    item = current()
    grant = _exact_grant(directory, item)
    admission = installed_admission(item)
    _need(isinstance(admission, Admission), "eve_native_admission_port_unavailable")
    spec = grant.spec
    expected_residual = ResidualBinding(
        item.intake_revision,
        item.authority_revision,
        spec["source_snapshot"],
        spec["scan_generation"],
        item.dispatch.evaluation_revision,
        spec["development_sha256"],
        spec["protected_sha256"],
        spec["host_ref"],
        spec["image_id"],
    )
    _need(admission.residual == expected_residual, "eve_authenticated_residual_scope_changed")
    port = ea.reservation_dispatcher(
        admission.dispatcher, item.dispatch, public_intake_revision=item.intake_revision
    )
    mandates = port.mandates
    _need(
        getattr(mandates, "directory", None) == directory
        and getattr(mandates, "organization", None) == item.plan.tenant
        and getattr(mandates, "engagement", None) == ENGAGEMENT,
        "eve_admission_scope_changed",
    )
    _need(current() == item, "eve_preparation_changed")
    _exact_grant(directory, item)
    if admission.current is not None:
        _need(admission.current(), "eve_current_evidence_changed")
    try:
        lr.publish_plan(directory, item.plan, replace_existing=False)
    except lr.LearningRunError as error:
        raise ReservationHeld("eve_current_plan_conflict") from error
    # OPE-563 reserve-only path checks current scope, source, plan and signatures inside the
    # transactional charge. The same key replay returns its existing row without new charges.
    return port.reserve_only(
        item.dispatch,
        client="public-eve-reservation",
        operation_key=grant.reservation_ref,
        expected_id=grant.reservation_ref,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    installed_admission: Callable[[Prepared], Admission] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("prepare", "reserve"))
    for arg in ("organization", "workspace", "channel", "owner"):
        parser.add_argument(f"--{arg}", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--draft", type=Path, required=True)
    parser.add_argument("--proof-directory", type=Path)
    args = parser.parse_args(argv)
    args.directory = args.directory.absolute()
    try:

        def current() -> Prepared:
            return prepare(
                args.directory,
                args.organization,
                args.workspace,
                args.channel,
                args.owner,
                args.draft,
                proof_directory=args.proof_directory,
            )

        admission = installed_admission
        if args.action == "reserve" and admission is None and args.proof_directory is not None:
            from opentour_cell.pilot.eve_public_admission import compose

            def installed(item: Prepared) -> Admission:
                return compose(args.directory, args.proof_directory, item)

            admission = installed
        if args.action == "reserve" and admission is not None:
            result = reserve(args.directory, current, admission)
            if result.stage != "reserved":
                raise ReservationHeld(result.reason or "eve_reservation_held")
            print(json.dumps({"state": "reserved", "reservation_ref": result.execution_id}))
            return 0

        item = current()
        if args.action == "reserve":
            _exact_grant(args.directory, item)
            raise ReservationHeld("eve_native_admission_port_unavailable")
        # A signing input is private. Write only once, or confirm an identical replay.
        path = args.draft.with_name("eve-reservation-spend-request.json")
        try:
            lr._write_private(path, item.spend, replace=False)
        except FileExistsError:
            _need(strict_json(_read(path, 32768)) == item.spend, "eve_preparation_changed")
    except ReservationHeld as error:
        print(json.dumps({"state": "held", "reason": str(error)}))
        return 2
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        sqlite3.Error,
        sr.PilotRecordRefused,
        JournalError,
    ):
        print('{"state":"held","reason":"eve_reservation_inputs_unavailable"}')
        return 2
    result_payload = {"state": "prepared", "plan_ref": item.plan.plan_ref}
    if args.proof_directory is not None:
        result_payload["evaluation_revision"] = item.dispatch.evaluation_revision
    print(json.dumps(result_payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
