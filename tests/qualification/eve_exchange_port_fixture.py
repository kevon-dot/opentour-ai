"""Generated loopback qualification. This port is not installed or exposed by the product."""

from __future__ import annotations

import hmac
import json
import time
from contextlib import closing
from multiprocessing.connection import Listener
from typing import Any

from opentour_cell.pilot.eve_exchange import Exchange

# Public synthetic challenge for this loopback fixture. Production transport needs
# an enrolled peer, authenticated encryption and a host-scoped credential.
FIXTURE_AUTH = b"public-generated-loopback-qualification"
MAX_FRAME = 2048
TRANSITIONS = {
    "queued": "running",
    "running": "running",
    "pausing": "paused",
    "resuming": "running",
    "stopping": "stopped",
}


class FixturePort:
    """One prebound runner can poll and acknowledge its own existing reservation."""

    def __init__(self, exchange: Exchange, reservation: str, trainer: str):
        self.exchange = exchange
        self.reservation = reservation
        self.trainer = trainer

    def request(self, message: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(message, dict):
            raise ValueError("invalid_frame")
        row = self.exchange.get(self.reservation)
        if row is None or message.get("run") != row["run_ref"]:
            raise ValueError("wrong_binding")
        if row["trainer_id"] not in {None, self.trainer}:
            raise ValueError("wrong_trainer")
        if message.get("spec") != row["spec_digest"]:
            raise ValueError("wrong_binding")
        # The runner cannot extend its own lease; only the installed authority can.
        if time.time() >= min(row["permit_until"], row["deadline"]):
            raise ValueError("lease_closed")
        common = {"op", "run", "spec"}
        if message["op"] == "poll" and set(message) == common:
            if row["state"] in {"queued", "resuming"}:
                self.exchange.begin_launch(row)
                # A false claim can mean a repeat poll, a concurrent Stop, or
                # expiry. Only redeliver the same still-live claimed generation.
                current = self.exchange.get(self.reservation)
                if (
                    current is None
                    or current["revision"] != row["revision"]
                    or current["state"] != row["state"]
                    or current["launched"] != current["version"]
                    or time.time() >= min(current["permit_until"], current["deadline"])
                ):
                    raise ValueError("launch_no_longer_current")
                row = current
            return {
                "state": row["state"],
                "revision": row["revision"],
                "until": row["permit_until"],
                "step": row["completed_steps"],
                "checkpoint": row["checkpoint_step"],
            }
        if message["op"] != "receipt" or set(message) != common | {
            "revision", "state", "step", "checkpoint",
        }:
            raise ValueError("unsupported_operation")
        if not isinstance(message["revision"], str) or not hmac.compare_digest(
            message["revision"], row["revision"]
        ):
            raise ValueError("stale_receipt")
        if row["state"] in {"queued", "resuming"} and row["launched"] != row["version"]:
            raise ValueError("unclaimed_generation")
        state, step, checkpoint = message["state"], message["step"], message["checkpoint"]
        if TRANSITIONS.get(row["state"]) != state or type(step) is not int:
            raise ValueError("unexpected_receipt")
        if not (row["completed_steps"] or 0) <= step <= row["total_steps"]:
            raise ValueError("invalid_progress")
        if state == "paused":
            if type(checkpoint) is not int or checkpoint != step:
                raise ValueError("checkpoint_required")
        elif checkpoint is not None:
            raise ValueError("unexpected_checkpoint")
        self.exchange.observe(row, state, step=step, checkpoint=checkpoint, trainer_id=self.trainer)
        # A controller control can win the optimistic update. Never acknowledge a
        # dropped observation as applied.
        current = self.exchange.get(self.reservation)
        if current is None or current["state"] != state or current["completed_steps"] != step:
            raise ValueError("stale_receipt")
        return {"state": state, "revision": current["revision"]}

    def serve_one(self, listener: Listener) -> None:
        with closing(listener.accept()) as connection:
            wire = connection.recv_bytes(MAX_FRAME)
            try:
                result = self.request(json.loads(wire))
            except (ValueError, TypeError, KeyError):
                result = {"refused": True}
            connection.send_bytes(json.dumps(result).encode())
