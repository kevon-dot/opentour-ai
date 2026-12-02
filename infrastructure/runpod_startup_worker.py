"""Runpod Queue entry point for the single generated EVE startup phase."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from infrastructure.runpod_startup_client import (
    Decision, Identity, Lease, OracleClient, Probe, Receipt,
)

PROFILE = "opentour.eve.runpod.generated-startup.v1"
SENTINEL = "opentour-generated-startup-check"
SENTINEL_SHA256 = hashlib.sha256(SENTINEL.encode("ascii")).hexdigest()
STARTUP_SECONDS = 330
TTL_MS = 6_600_000
EXECUTION_MS = 6_300_000
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
HASH = re.compile(r"[0-9a-f]{64}")
UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
ORACLE_CREDENTIAL = "OPENTOUR_RUNPOD_STARTUP_CREDENTIAL"
_READ_ATTEMPTS = 3
_READ_WINDOW_SECONDS = 12
_T = TypeVar("_T")


def startup_input(attempt_id: str) -> dict[str, str]:
    return {"attempt_id": attempt_id, "profile": PROFILE, "sentinel": SENTINEL}


def digest(value: object) -> str:
    wire = json.dumps(value,
        sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    )
    return hashlib.sha256(wire.encode("ascii")).hexdigest()


def startup_request_digest(attempt_id: str) -> str:
    return digest({
        "input": startup_input(attempt_id),
        "policy": {"ttl": TTL_MS, "executionTimeout": EXECUTION_MS},
    })


@dataclass(frozen=True)
class Binding:
    attempt_id: str
    endpoint_id: str
    worker_id: str
    request_sha256: str

    def __post_init__(self) -> None:
        if (
            UUID4.fullmatch(self.attempt_id) is None
            or TOKEN.fullmatch(self.endpoint_id) is None
            or TOKEN.fullmatch(self.worker_id) is None
            or self.request_sha256 != startup_request_digest(self.attempt_id)
        ):
            raise ValueError("invalid exact generated startup identity")


class Hold(Exception):
    """Only the fixed reason code may be reported as job output."""


class StartupWorker:
    def __init__(
        self,
        binding: Binding,
        oracle: OracleClient,
        launch: Callable[[str, str, int], dict[str, object] | None],
        launcher_sha256: str,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if HASH.fullmatch(launcher_sha256) is None or not callable(launch):
            raise ValueError("expected a reviewed generated launcher")
        self.binding = binding
        self.oracle = oracle
        self.launch = launch
        self.launcher_sha256 = launcher_sha256
        self.clock = clock
        self.sleep = sleep
        self._claim = threading.Lock()
        self._used = False

    def __call__(self, job: object) -> dict[str, str]:
        if (
            not isinstance(job, dict)
            or type(job.get("input")) is not dict
            or job["input"] != startup_input(self.binding.attempt_id)
            or not isinstance(job.get("id"), str)
            or TOKEN.fullmatch(job["id"]) is None
        ):
            return {"state": "held", "reason": "generated_startup_input_required"}
        with self._claim:
            if self._used:
                return {"state": "held", "reason": "startup_already_consumed"}
            self._used = True
        identity = Identity(self.binding.attempt_id, job["id"], str(uuid.uuid4()))
        try:
            self._run(identity)
        except Hold as error:
            return {"state": "held", "reason": str(error)}
        except Exception:
            # Provider logs and job returns must never include credential or input details.
            return {"state": "held", "reason": "startup_boundary_unavailable"}
        return {"state": "stopped", "reason": "cutoff_reached"}

    def _lease(self, identity: Identity) -> Lease:
        # Oracle reuses the same nonce for an authenticated retry of this exact
        # execution. Runpod submission and proof writes remain single-attempt.
        lease = self._retry_read(lambda: self.oracle.enroll(identity))
        now = self.clock()
        if (
            type(lease) is not Lease
            or lease.identity != identity
            or lease.endpoint_id != self.binding.endpoint_id
            or lease.worker_id != self.binding.worker_id
            or lease.request_sha256 != self.binding.request_sha256
            or HASH.fullmatch(lease.challenge) is None
            or any(type(value) is not int for value in
                   (lease.submitted_at, lease.startup_deadline, lease.cutoff))
            or not 0 < lease.submitted_at <= now < lease.startup_deadline <= lease.cutoff
            or lease.startup_deadline - lease.submitted_at > STARTUP_SECONDS
            or lease.cutoff - lease.submitted_at > TTL_MS // 1000
        ):
            raise Hold("startup_lease_unverified")
        return lease

    def _retry_read(self, action: Callable[[], _T | None], cutoff: float | None = None) -> _T | None:
        # Do not accept a response that arrives after this window. The client
        # also bounds socket operations, and the independent watchdog owns cutoff.
        deadline = self.clock() + _READ_WINDOW_SECONDS
        if cutoff is not None:
            deadline = min(deadline, cutoff)
        for attempt in range(_READ_ATTEMPTS):
            if self.clock() >= deadline:
                return None
            result = action()
            if result is not None:
                return result if self.clock() < deadline else None
            if attempt + 1 < _READ_ATTEMPTS:
                pause = min(0.5, deadline - self.clock())
                if pause > 0:
                    self.sleep(pause)
        return None

    def _run(self, identity: Identity) -> None:
        lease = self._lease(identity)
        observation = self.launch(identity.attempt_id, identity.execution_id, lease.startup_deadline)
        if type(observation) is not dict or not observation or self.clock() >= lease.startup_deadline:
            raise Hold("startup_probe_unverified")
        probe = Probe(
            identity.attempt_id, identity.execution_id, SENTINEL_SHA256,
            self.launcher_sha256, digest(observation), observation,
        )
        receipt = self.oracle.submit_proof(lease, probe)
        now = self.clock()
        if (
            type(receipt) is not Receipt
            or receipt.lease != lease
            or receipt.probe != probe
            or HASH.fullmatch(receipt.proof_sha256) is None
            or type(receipt.accepted_at) is not int
            or not lease.submitted_at <= receipt.accepted_at <= now < lease.startup_deadline
        ):
            raise Hold("startup_receipt_unverified")
        while self.clock() < lease.cutoff:
            decision = self._retry_read(lambda: self.oracle.heartbeat(receipt), lease.cutoff)
            now = self.clock()
            if (
                type(decision) is not Decision
                or decision.identity != identity
                or decision.proof_sha256 != receipt.proof_sha256
                or type(decision.valid_until) is not int
                or not now < decision.valid_until <= lease.cutoff
                or decision.action not in {"wait", "stop"}
            ):
                raise Hold("startup_heartbeat_unverified")
            if decision.action == "stop":
                raise Hold("oracle_stop")
            self.sleep(min(2.0, decision.valid_until - now))


def worker_from_environment(env: MutableMapping[str, str]) -> StartupWorker:
    from infrastructure import eve_runpod_launcher

    credential = env.pop(ORACLE_CREDENTIAL, "")
    binding = Binding(
        env["OPENTOUR_RUNPOD_ATTEMPT_ID"], env["RUNPOD_ENDPOINT_ID"],
        env["RUNPOD_POD_ID"], env["OPENTOUR_RUNPOD_REQUEST_SHA256"],
    )
    client = OracleClient(
        origin=env["OPENTOUR_RUNPOD_ORACLE_URL"], credential=credential,
        endpoint_id=binding.endpoint_id, worker_id=binding.worker_id,
        cafile=env.get("OPENTOUR_RUNPOD_ORACLE_CA_FILE"),
    )
    launcher_sha256 = hashlib.sha256(Path(eve_runpod_launcher.__file__).read_bytes()).hexdigest()
    return StartupWorker(binding, client, eve_runpod_launcher.launch_generated, launcher_sha256)


def main() -> None:
    try:
        handler = worker_from_environment(os.environ)
    except (KeyError, OSError, RuntimeError, ValueError):
        raise SystemExit("EVE generated Runpod startup configuration unavailable") from None
    # The SDK owns endpoint and worker registration. The child launcher builds its own env.
    from runpod import serverless

    serverless.start({"handler": handler})


if __name__ == "__main__":
    main()
