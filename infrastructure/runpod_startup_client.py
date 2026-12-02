"""Worker side of the exact, authenticated Runpod startup connection."""

from __future__ import annotations

import http.client
import json
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from urllib.parse import urlsplit

PROFILE = "opentour.eve.runpod.startup-ingress.v1"
MAX_WIRE_BYTES = 8192
REQUEST_SECONDS = 8
STARTUP_SECONDS = 330
JOB_TTL_SECONDS = 6600
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
CREDENTIAL = re.compile(r"[A-Za-z0-9_-]{43}")
HASH = re.compile(r"[a-f0-9]{64}")
UUID4 = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")


@dataclass(frozen=True)
class Identity:
    attempt_id: str
    job_id: str
    execution_id: str


@dataclass(frozen=True)
class Lease:
    identity: Identity
    endpoint_id: str
    worker_id: str
    request_sha256: str
    challenge: str
    submitted_at: int
    startup_deadline: int
    cutoff: int


@dataclass(frozen=True)
class Probe:
    attempt_id: str
    execution_id: str
    sentinel_sha256: str
    helper_sha256: str
    assertion_sha256: str
    observations: dict[str, object]


@dataclass(frozen=True)
class Receipt:
    lease: Lease
    probe: Probe
    proof_sha256: str
    accepted_at: int


@dataclass(frozen=True)
class Decision:
    identity: Identity
    proof_sha256: str
    action: str
    valid_until: int


def wire(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate startup field")
    return result


def _reject(_value: str) -> None:
    raise ValueError("invalid startup number")


def decode(data: bytes) -> object:
    if len(data) > MAX_WIRE_BYTES:
        raise ValueError("oversized startup response")
    return json.loads(
        data.decode("utf-8"), object_pairs_hook=_object, parse_float=_reject, parse_constant=_reject
    )


def parse(cls, value):
    """Validate every dataclass field and recursively decode nested wire records."""
    annotations = cls.__annotations__
    if not isinstance(value, dict) or value.keys() != annotations.keys():
        raise ValueError("invalid startup record")
    result = {}
    for field in fields(cls):
        expected = annotations[field.name]
        item = value[field.name]
        field_type = {"str": str, "int": int, "dict[str, object]": dict}.get(expected)
        if field_type is not None:
            if type(item) is not field_type:
                raise ValueError("invalid startup field type")
            result[field.name] = item
        else:
            result[field.name] = parse(
                {"Identity": Identity, "Lease": Lease, "Probe": Probe}[expected], item
            )
    return cls(**result)


class OracleClient:
    """Verify TLS before sending a new single-attempt credential, never retry a proof."""

    def __init__(
        self,
        *,
        origin: str,
        credential: str,
        endpoint_id: str,
        worker_id: str,
        cafile: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        url = urlsplit(origin)
        if (
            url.scheme != "https"
            or url.hostname is None
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or not CREDENTIAL.fullmatch(credential)
            or not TOKEN.fullmatch(worker_id)
            or not TOKEN.fullmatch(endpoint_id)
        ):
            raise ValueError("invalid installed Oracle startup endpoint")
        self.host, self.port = url.hostname, url.port or 443
        self._credential = credential
        self._endpoint_id = endpoint_id
        self._worker_id = worker_id
        self._clock = clock
        self.context = ssl.create_default_context(cafile=cafile)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2

    def _call(self, action: str, value: object, result_type, *, cutoff: int | None = None):
        timeout = (
            REQUEST_SECONDS if cutoff is None else min(REQUEST_SECONDS, cutoff - self._clock())
        )
        if timeout <= 0:
            return None
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=timeout, context=self.context
        )
        try:
            connection.request(
                "POST",
                f"/runpod/startup/v1/{action}",
                wire(
                    {
                        "profile": PROFILE,
                        "endpoint_id": self._endpoint_id,
                        "worker_id": self._worker_id,
                        "value": value,
                    }
                ),
                {
                    "Authorization": "Bearer " + self._credential,
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            if response.status != 200 or response.getheader("Content-Type") != "application/json":
                return None
            data = decode(response.read(MAX_WIRE_BYTES + 1))
            if cutoff is not None and self._clock() >= cutoff:
                return None
            return parse(result_type, data)
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            return None
        finally:
            connection.close()

    def enroll(self, identity: Identity) -> Lease | None:
        lease = self._call("enroll", asdict(identity), Lease)
        if (
            lease is None
            or lease.identity != identity
            or (lease.endpoint_id, lease.worker_id) != (self._endpoint_id, self._worker_id)
            or HASH.fullmatch(lease.request_sha256) is None
            or HASH.fullmatch(lease.challenge) is None
            or not 0 < lease.submitted_at <= self._clock() < lease.startup_deadline <= lease.cutoff
            or lease.startup_deadline - lease.submitted_at > STARTUP_SECONDS
            or lease.cutoff - lease.submitted_at > JOB_TTL_SECONDS
        ):
            return None
        return lease

    def submit_proof(self, lease: Lease, probe: Probe) -> Receipt | None:
        receipt = self._call(
            "proof",
            {"lease": asdict(lease), "probe": asdict(probe)},
            Receipt,
            cutoff=lease.startup_deadline,
        )
        if (
            receipt is None
            or receipt.lease != lease
            or receipt.probe != probe
            or HASH.fullmatch(receipt.proof_sha256) is None
            or not lease.submitted_at
            <= receipt.accepted_at
            <= self._clock()
            < lease.startup_deadline
        ):
            return None
        return receipt

    def heartbeat(self, receipt: Receipt) -> Decision | None:
        decision = self._call("heartbeat", asdict(receipt), Decision, cutoff=receipt.lease.cutoff)
        if (
            decision is None
            or decision.identity != receipt.lease.identity
            or decision.proof_sha256 != receipt.proof_sha256
            or decision.action not in {"wait", "stop", "evaluate"}
            or not self._clock() < decision.valid_until <= receipt.lease.cutoff
        ):
            return None
        return decision
