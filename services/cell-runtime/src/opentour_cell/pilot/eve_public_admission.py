"""Compose the public EVE native reservation from verified installed proofs."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Never

from opentour_journal.models import strict_json

from opentour_cell.pilot import eve_authority as ea
from opentour_cell.pilot import eve_reservation_entry as entry
from opentour_cell.pilot import eve_task
from opentour_cell.pilot import fit_dispatch as fd
from opentour_cell.pilot import model_connector as mc
from opentour_cell.pilot import repair_routing as rr
from opentour_cell.pilot import signed_records as sr
from opentour_cell.pilot.eve_scan import EveScanService
from opentour_cell.pilot.learning_mandate import LearningMandates
from opentour_cell.pilot.mandate_fit_ledger import MandateFitLedger
from opentour_cell.pilot.repair_bundle import _read

HOST_FILE = "eve-public-training-host.json"
HOST_KIND = "eve_public_training_host"
MEMBERSHIP_FILE = "eve-public-protected-membership.json"
MEMBERSHIP_KIND = "eve_public_protected_membership"
REVIEW_FILE = "eve-public-operator-review.json"
_INPUT_LIMIT = 8 * 1024 * 1024
_PREFIT_LIMITS = {
    REVIEW_FILE: sr.MAX_CONFIG_BYTES,
    "manifest.json": _INPUT_LIMIT,
    "request.json": _INPUT_LIMIT,
    "capture.json": _INPUT_LIMIT,
    "development-judgments.json": _INPUT_LIMIT,
}
_PROOF_LIMITS = _PREFIT_LIMITS | {HOST_FILE: 32768, MEMBERSHIP_FILE: 32768}
_SCOPE = ("tenant", "engagement_id", "workspace", "channel", "reviewer", "workflow", "mandate_id")
_HASH = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,4}){1,2}")
_SSH = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_INSTANCE = re.compile(r"[1-9][0-9]{0,19}")
_REQUEST_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_OPERATION = re.compile(r"operation-[A-Za-z0-9][A-Za-z0-9_-]{0,117}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_MODEL = "150815d5b113536a83f24099528794686055675953cfcc14cdc6dbdadd86edfc"
_TOKENIZER = "286acad9b0e27fce778ac429763536accf618ccb6ed72963b6f94685e531c5c7"
_TEMPLATE = "c7b796d8290d47053174a4de00a5c3091cb5584fdb9d681b10bdc30c2ea3110d"
_PRICE = {"starts_at", "deadline", "max_cents", "hourly_cents", "max_rows", "steps"}
_HOST_FIELDS = _PRICE | {
    "project",
    "zone",
    "instance_id",
    "host_ref",
    "status",
    "provisioning_model",
    "machine_type",
    "service_accounts",
    "ssh_host_sha256",
    "termination_action",
    "provider_created_at",
    "provider_deadline",
    "observed_at",
    "gpu_model",
    "gpu_memory_mib",
    "driver",
    "cuda",
    "free_disk_bytes",
    "model_revision",
    "model_sha256",
    "tokenizer_sha256",
    "template_sha256",
    "image_manifest_sha256",
    "image_id",
    "network_isolated",
    "model_readonly",
    "trainer_ready",
    "estimated_all_in_cents",
    "capability_receipt_ref",
    "capture_witness_sha256",
    "capture_digest",
    "benchmark_manifest_digest",
    "request_sha256",
}
_HEX_FIELDS = {
    "model_sha256",
    "tokenizer_sha256",
    "template_sha256",
    "image_manifest_sha256",
    "capture_witness_sha256",
    "capture_digest",
    "request_sha256",
}
_NUMBERS = {
    "provider_created_at",
    "provider_deadline",
    "observed_at",
    "gpu_memory_mib",
    "free_disk_bytes",
    "estimated_all_in_cents",
}
_FLEX_TIMES = {
    "submitted_at",
    "first_started_at",
    "last_started_at",
    "queue_seconds",
    "max_run_seconds",
    "cleanup_deadline",
}
_FLEX_FIELDS = _FLEX_TIMES | {
    "request_id",
    "request_sha256",
    "operation_name",
    "target_instance_id",
}
_FLEX_QUEUE_SECONDS = 600
_FLEX_START_CUTOFF_SECONDS = 720
_FLEX_ZONE_WINDOWS = (
    ("us-central1-a", 7800, 8820),
    ("us-central1-a", 4680, 5700),
    ("us-central1-c", 4680, 5700),
)


@dataclass(frozen=True)
class Host:
    details: dict[str, Any]
    valid_until: int


def _need(condition: object, reason: str) -> None:
    if not condition:
        raise entry.ReservationHeld(reason)


def _version(value: object) -> tuple[int, ...]:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise entry.ReservationHeld("eve_host_version_invalid")
    return tuple(int(part) for part in value.split("."))


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _covered_host_seconds(observation: dict[str, Any]) -> int:
    if observation["provisioning_model"] == "SPOT":
        return int(observation["provider_deadline"] - observation["provider_created_at"])

    flex = observation["flex"]
    _need(
        isinstance(flex, dict)
        and flex.keys() == _FLEX_FIELDS
        and all(type(flex[name]) is int for name in _FLEX_TIMES)
        and _matches(flex["request_id"], _REQUEST_UUID)
        and _matches(flex["request_sha256"], _HASH)
        and _matches(flex["operation_name"], _OPERATION)
        and _matches(flex["target_instance_id"], _INSTANCE)
        and flex["target_instance_id"] == observation["instance_id"],
        "eve_precharge_flex_request_unverified",
    )
    submitted, started, cleanup = (
        flex[name] for name in ("submitted_at", "first_started_at", "cleanup_deadline")
    )
    runtime = flex["max_run_seconds"]
    covered_seconds = cleanup - submitted
    provider_deadline = observation["provider_deadline"]
    _need(
        (observation["zone"], runtime, covered_seconds) in _FLEX_ZONE_WINDOWS
        and flex["queue_seconds"] == _FLEX_QUEUE_SECONDS
        and 0 < submitted <= observation["provider_created_at"] <= started
        and started <= submitted + _FLEX_START_CUTOFF_SECONDS
        and started == flex["last_started_at"]
        and started <= observation["observed_at"]
        and submitted + runtime <= provider_deadline <= started + runtime,
        "eve_precharge_flex_window_unverified",
    )
    # Runtime authority still ends on the provider deadline. Pricing covers cleanup as well.
    return covered_seconds


def _host_from_payload(payload: dict[str, object], item: entry.Prepared, now: float) -> Host:
    spec = item.spend["reservation"]
    observation = payload.get("observation")
    provisioning = observation.get("provisioning_model") if isinstance(observation, dict) else None
    fields = _HOST_FIELDS | {"flex"} if provisioning == "FLEX_START" else _HOST_FIELDS
    _need(
        payload.keys()
        == {
            *_SCOPE,
            "profile_version",
            "kind",
            "issued_at",
            "not_after",
            "fit_intent_digest",
            "observation",
        }
        and payload["profile_version"] == "1.0"
        and payload["kind"] == HOST_KIND
        and all(payload[field] == spec[field] for field in (*_SCOPE, "fit_intent_digest"))
        and isinstance(observation, dict)
        and observation.keys() == fields,
        "eve_precharge_host_scope_changed",
    )
    assert isinstance(observation, dict)
    born, expiry = (
        datetime.fromisoformat(str(payload[k])).timestamp() for k in ("issued_at", "not_after")
    )
    _need(
        all(type(observation[field]) is int for field in _PRICE | _NUMBERS)
        and all(_matches(observation[field], _HASH) for field in _HEX_FIELDS)
        and _matches(observation["benchmark_manifest_digest"], _DIGEST)
        and _matches(observation["ssh_host_sha256"], _SSH),
        "eve_precharge_host_receipt_invalid",
    )
    binding = item.dispatch.binding
    identity = observation["instance_id"]
    end = observation["provider_deadline"]
    _need(provisioning in ("SPOT", "FLEX_START"), "eve_precharge_host_unverified")
    covered_seconds = _covered_host_seconds(observation)
    _need(
        _matches(identity, _INSTANCE)
        and spec["host_ref"] == observation["host_ref"] == f"gce-{identity}"
        and _matches(observation["project"], re.compile(r"[a-z][a-z0-9-]{4,29}"))
        and _matches(observation["zone"], re.compile(re.escape(binding.region) + r"-[a-z]"))
        and observation["status"] == "RUNNING"
        and observation["machine_type"] == "a2-ultragpu-1g"
        and observation["service_accounts"] == []
        and observation["termination_action"] == "DELETE"
        and observation["gpu_model"]
        in (
            "NVIDIA A100 80GB PCIe",
            "NVIDIA A100-SXM4-80GB",
        )
        and observation["gpu_memory_mib"] >= 80000
        and _version(observation["driver"]) >= (580, 65, 6)
        and _version(observation["cuda"])[0] >= 13
        and observation["free_disk_bytes"] >= 150_000_000_000
        and observation["model_revision"] == spec["model_revision"] == ea.EVE
        and observation["model_sha256"] == _MODEL
        and observation["tokenizer_sha256"] == _TOKENIZER
        and observation["template_sha256"] == _TEMPLATE
        and observation["image_id"] == spec["image_id"]
        and observation["capability_receipt_ref"] == item.dispatch.capability_receipt_ref
        and observation["network_isolated"] is True
        and observation["model_readonly"] is True
        and observation["trainer_ready"] is True
        and all(observation[name] == spec[name] for name in _PRICE)
        and 0
        < (covered_seconds * spec["hourly_cents"] + 3599) // 3600
        <= observation["estimated_all_in_cents"]
        <= spec["max_cents"]
        <= 1000
        and 0 < covered_seconds <= 14400
        and observation["provider_created_at"] <= min(spec["starts_at"], observation["observed_at"])
        and observation["observed_at"] <= born <= now < min(expiry, spec["deadline"])
        and spec["deadline"] <= expiry <= end,
        "eve_precharge_host_unverified",
    )
    fingerprint = (
        "eve-fp:"
        + eve_task.digest(
            [
                "sha256:" + observation["tokenizer_sha256"],
                "sha256:" + observation["template_sha256"],
            ]
        )[7:]
    )
    _need(fingerprint == binding.preprocessing_revision, "eve_precharge_model_registration_changed")
    return Host(observation, int(min(expiry, spec["deadline"], end)))


class CurrentEvidence:
    def __init__(
        self,
        item: entry.Prepared,
        snapshot: rr.AdmittedSnapshot,
        current: Callable[[], bool],
    ) -> None:
        self.item, self.snapshot, self.current = item, snapshot, current

    def read(self, evaluation_id: str) -> fd.Json | None:
        request = self.item.dispatch
        if evaluation_id != request.evaluation_id or not self.current():
            return None
        return {
            "revision": request.evaluation_revision,
            "organization": request.tenant,
            "run_id": request.run_id,
            "mandate_ref": request.mandate_id,
            "outcome": "fit_eligible",
            "snapshot_ref": self.snapshot.snapshot_ref,
            "recipe_selection": {
                "selected": {
                    **request.recipe.as_json(),
                    "model_ref": request.binding.model_ref,
                    "task": request.binding.task,
                    "capability_receipt_ref": request.capability_receipt_ref,
                    "trial_limit": 1,
                    "allowed_params": [],
                }
            },
        }

    def current_eligibility(
        self,
        evaluation_id: str,
        *,
        snapshot: rr.AdmittedSnapshot,
        mandate: rr.MandateView,
    ) -> fd.Json:
        ok = (
            evaluation_id == self.item.dispatch.evaluation_id
            and snapshot == self.snapshot
            and mandate.mandate_ref == self.item.plan.mandate_id
            and mandate.mandate_revision == self.item.plan.mandate_revision
            and mandate.active
            and "train" in mandate.uses
            and mandate.has_budget
            and self.current()
        )
        return {
            "eligible": ok,
            "reason_code": "fit_eligible" if ok else "eve_current_evidence_changed",
        }

    def admitted(self, run_id: str) -> rr.AdmittedSnapshot:
        _need(run_id == self.snapshot.run_id, "eve_current_evidence_changed")
        return self.snapshot


class HostMetadata:
    """The reserve port observes and estimates. All fit effects belong to Slack."""

    def __init__(self, item: entry.Prepared, host: Host, current: Callable[[], bool]) -> None:
        self.item, self.host, self.current = item, host, current

    def observe(self, binding: mc.ModelBinding, purpose: mc.Purpose) -> mc.Observation:
        request = self.item.dispatch
        if binding != request.binding or purpose is not mc.Purpose.TRAINING or not self.current():
            raise mc.CapabilityError("eve_precharge_host_stale")
        return mc.Observation(
            binding,
            request.capability_receipt_ref,
            self.host.details["observed_at"],
            self.host.valid_until,
            binding.immutable_revision,
            inference_supported=True,
            training_supported=True,
            hard_cost_cap=True,
            cancellation=False,
            progress=False,
            checkpoint_recovery=False,
            capture={},
        )

    def estimate(self, intent: mc.FitIntent) -> mc.FitBound | None:
        request = self.item.dispatch
        if (
            intent.binding != request.binding
            or intent.grant_revision != request.grant_revision
            or intent.benchmark_revision != request.benchmark_revision
            or intent.development_digest != request.development_digest
            or intent.bound != request.bound
            or not self.current()
        ):
            return None
        return mc.FitBound(
            "USD",
            self.host.details["estimated_all_in_cents"],
            request.bound.maximum_seconds,
            request.bound.maximum_rows,
            request.bound.maximum_steps,
        )

    def grant(self, actor: str, binding: mc.ModelBinding, purpose: mc.Purpose) -> mc.Grant | None:
        request = self.item.dispatch
        if (
            actor != request.actor
            or binding != request.binding
            or purpose is not mc.Purpose.TRAINING
            or not self.current()
        ):
            return None
        return mc.Grant(
            actor,
            binding,
            purpose,
            request.grant_revision,
            self.host.valid_until,
            request.fields,
            self.host.valid_until,
            request.bound,
            frozenset({request.benchmark_revision}),
        )

    def _no_launch(self, *_args: object, **_kwargs: object) -> Never:
        raise mc.CapabilityError("eve_slack_launch_required")

    serialize_development = _no_launch
    submit = _no_launch
    lookup = _no_launch
    status = _no_launch
    cancel = _no_launch
    collect = _no_launch
    predict_for_replay = _no_launch


def _host_origin(host: Host, observed: Any) -> bool:
    return all(
        getattr(observed, key, None) == host.details[field]
        for key, field in (
            ("host_ref", "host_ref"),
            ("image_id", "image_id"),
            ("witness_sha256", "capture_witness_sha256"),
            ("capture_digest", "capture_digest"),
            ("request_sha256", "request_sha256"),
            ("model_revision", "model_revision"),
        )
    )


def _expiry(payload: Mapping[str, object]) -> float:
    # The native signed record verifier has already authenticated the canonical timestamp.
    return datetime.fromisoformat(str(payload["not_after"])).timestamp()


def _membership(payload: dict[str, object], item: entry.Prepared, host: Host, origin: Any) -> bool:
    spec = item.spend["reservation"]
    scope = {field: spec[field] for field in _SCOPE}
    expected = {
        **scope,
        "profile_version": "1.0",
        "kind": MEMBERSHIP_KIND,
        "intake_revision": item.intake_revision,
        "authority_revision": item.authority_revision,
        "source_snapshot": spec["source_snapshot"],
        "scan_generation": spec["scan_generation"],
        "manifest_digest": host.details["benchmark_manifest_digest"],
        "heldout_content_digest": origin.heldout_content_digest,
        "protected_sha256": spec["protected_sha256"],
    }
    return bool(
        payload.keys() == expected.keys() | {"issued_at", "not_after"}
        and type(payload["scan_generation"]) is int
        and all(payload[key] == value for key, value in expected.items())
        and origin.manifest_digest == expected["manifest_digest"]
        and origin.protected_sha256 == expected["protected_sha256"]
    )


def _json(data: bytes) -> Any:
    # The native request/capture format also uses finite benchmark metrics.
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        value = dict(pairs)
        _need(len(value) == len(pairs), "eve_proof_json_duplicate")
        return value

    return json.loads(data, object_pairs_hook=unique)


def _read_proofs(files: Mapping[Path, int]) -> dict[Path, bytes]:
    try:
        return {path: _read(path, limit) for path, limit in files.items()}
    except (OSError, ValueError):
        raise entry.ReservationHeld("eve_current_operator_proofs_missing") from None


def _artifact_paths(directory: Path, scope: Mapping[str, Any]) -> tuple[Path, Path]:
    inputs = directory / "eve-host-inputs"
    return (
        inputs / f"{scope['development_sha256']}.json",
        inputs / f"{scope['protected_sha256']}.json",
    )


def _residual_arguments(
    proofs: Path,
    wires: Mapping[Path, bytes],
    artifacts: tuple[Path, Path],
    service: EveScanService,
    actor: str,
    intake_revision: str,
) -> tuple[Any, tuple[Any, ...]]:
    try:
        evidence = importlib.import_module("opentour_training.evaluation.eve_public_residual")
        benchmark = importlib.import_module("opentour_training.evaluation.eve_benchmark")
        custodian = importlib.import_module("opentour_training.evaluation.eve_capture_custodian")
    except ImportError:
        raise entry.ReservationHeld("eve_public_residual_runtime_missing") from None

    manifest = benchmark.manifest_from_json(_json(wires[proofs / "manifest.json"]))
    request = strict_json(wires[proofs / "request.json"], limit=_INPUT_LIMIT)
    if not isinstance(request, dict) or not isinstance(request.get("cases"), list):
        raise entry.ReservationHeld("eve_signed_capture_request_changed")
    expected_ids = {case["case_id"] for case in request["cases"]}
    judgments = custodian._judgments(
        _json(wires[proofs / "development-judgments.json"]), expected_ids
    )
    return evidence, (
        service,
        actor,
        intake_revision,
        manifest,
        judgments,
        request["max_new_tokens"],
        _json(wires[proofs / "capture.json"]),
        wires[proofs / REVIEW_FILE],
        wires[artifacts[0]],
        wires[artifacts[1]],
    )


def project_evaluation_revision(
    service: EveScanService, proofs: Path, actor: str, draft: Mapping[str, Any]
) -> str:
    """Read the signed review and freeze, without live host-spend or budget authority."""
    artifacts = _artifact_paths(service.directory, draft)
    wires = _read_proofs(
        {
            **{proofs / name: limit for name, limit in _PREFIT_LIMITS.items()},
            **dict.fromkeys(artifacts, _INPUT_LIMIT),
        }
    )
    evidence, args = _residual_arguments(
        proofs, wires, artifacts, service, actor, draft["intake_revision"]
    )
    revision: object = evidence.prepare_evaluation_revision(*args)
    if not isinstance(revision, str) or not _HASH.fullmatch(revision):
        raise entry.ReservationHeld("eve_evaluation_revision_invalid")

    # The resolver authenticated these exact review bytes, including the regenerated request.
    envelope = strict_json(wires[proofs / REVIEW_FILE], limit=sr.MAX_CONFIG_BYTES)
    if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
        raise entry.ReservationHeld("eve_operator_review_invalid")
    review = envelope["payload"]
    _need(
        review["host_ref"] == draft["host_ref"] and review["image_id"] == draft["image_id"],
        "eve_operator_review_host_changed",
    )
    _need(
        all(review[field] == draft[field] for field in ("development_sha256", "protected_sha256")),
        "eve_operator_review_inputs_changed",
    )
    _need(
        hashlib.sha256(wires[proofs / "request.json"]).hexdigest() == review["request_sha256"],
        "eve_signed_capture_request_changed",
    )
    _need(draft["deadline"] <= _expiry(review), "eve_operator_proof_window_too_short")
    return revision


def compose(directory: Path, proofs: Path, item: entry.Prepared) -> entry.Admission:
    """Bind real signed proof inputs to the native metadata-only reservation port."""
    spec = item.spend["reservation"]
    artifacts = _artifact_paths(directory, spec)
    limits = {
        **{proofs / name: limit for name, limit in _PROOF_LIMITS.items()},
        directory / ea.REGISTRY_FILE: sr.MAX_CONFIG_BYTES,
        directory / f"source-development-{item.intake_revision}.json": _INPUT_LIMIT,
        **dict.fromkeys(artifacts, _INPUT_LIMIT),
    }
    wires = _read_proofs(limits)
    verifier = sr.PilotVerifier(wires[directory / ea.REGISTRY_FILE])

    def signed(name: str) -> dict[str, object]:
        return verifier.verify(wires[proofs / name], sr.GRANT_PURPOSE)

    host = _host_from_payload(signed(HOST_FILE), item, time.time())
    review, membership = signed(REVIEW_FILE), signed(MEMBERSHIP_FILE)
    _need(
        spec["deadline"] <= min(_expiry(review), _expiry(membership)),
        "eve_operator_proof_window_too_short",
    )
    request_wire = wires[proofs / "request.json"]
    _need(
        hashlib.sha256(request_wire).hexdigest() == host.details["request_sha256"],
        "eve_signed_capture_request_changed",
    )
    service = EveScanService(
        directory, spec["tenant"], spec["workspace"], spec["channel"], existing_only=True
    )
    service.check_proposal(spec, claim=False)
    evidence, args = _residual_arguments(
        proofs, wires, artifacts, service, spec["reviewer"], item.intake_revision
    )
    residual = evidence.verify_public_residual(
        *args,
        verify_capture_origin=lambda origin: _host_origin(host, origin),
        verify_protected_membership=lambda origin: _membership(membership, item, host, origin),
    )
    _need(
        isinstance(residual, evidence.PublicResidual)
        and residual.evidence_tier == "operator_observed"
        and residual.residual_rows > 0
        and residual.manifest_digest == host.details["benchmark_manifest_digest"],
        "eve_live_residual_required",
    )
    binding = entry.ResidualBinding(
        residual.intake_revision,
        residual.authority_revision,
        residual.source_revision,
        residual.generation,
        residual.evaluation_revision,
        residual.development_sha256,
        residual.protected_sha256,
        residual.origin.host_ref,
        residual.origin.image_id,
    )
    # The authoritative deep residual verifier acquires its own native writers. Reserve's
    # transaction instead rechecks the authenticated input bytes, time, and read-only scope.
    hashes = {path: hashlib.sha256(wire).digest() for path, wire in wires.items()}

    def current() -> bool:
        try:
            if time.time() >= host.valid_until:
                return False
            service.check_proposal(spec, claim=False)
            source = ea.check_public_training_intake(
                directory,
                spec["tenant"],
                spec["mandate_id"],
                item.intake_revision,
                deadline=spec["deadline"],
            )
            return bool(
                source["workflow"] == spec["workflow"]
                and source["dataset_id"] == spec["dataset"]
                and all(
                    hashlib.sha256(_read(path, limits[path])).digest() == checksum
                    for path, checksum in hashes.items()
                )
            )
        except (OSError, ValueError, LookupError, sqlite3.Error):
            return False

    snapshot = rr.AdmittedSnapshot(
        spec["tenant"],
        spec["workflow"],
        item.dispatch.run_id,
        spec["source_snapshot"],
        residual.evaluation_revision,
        residual.authority_revision,
        host.details["observed_at"],
    )
    routing = CurrentEvidence(item, snapshot, current)
    connector = HostMetadata(item, host, current)
    mandates = LearningMandates(directory, spec["tenant"], entry.ENGAGEMENT)

    def no_development(_record: Mapping[str, object]) -> Never:
        raise fd.DispatchError("eve_slack_launch_required")

    return entry.Admission(
        fd.FitDispatcher(
            ledger=MandateFitLedger(mandates),
            preflight=mc.Preflight(connector, connector.grant),
            mandates=mandates,
            routing=routing,
            evidence=routing.admitted,
            development=no_development,
            worker_id="public-eve-reservation",
        ),
        binding,
        current,
    )
