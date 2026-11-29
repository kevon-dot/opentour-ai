"""A generated SSH qualification fixture. No production endpoint or credential is used."""

import json
import math
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

BOUND = ("run_ref", "reservation_ref", "spec_digest", "deadline")
FIELDS = (*BOUND, "version", "state", "requested", "permit_until")
STOP = {"stopping", "stopped", "held", "expired", "failed", "completed"}
STATES = STOP | {"running", "pausing", "paused", "resuming"}


def install(directory, row):
    binding = {field: row[field] for field in BOUND}
    (directory / "binding.json").write_text(json.dumps(binding))
    # This is a single read-only-to-the-trainer permission. There is no authority
    # interface here for admitting jobs, generating renewals, or recording controls.
    with closing(sqlite3.connect(directory / "permit.db")) as db:
        db.executescript("""
            CREATE TABLE permission (
                slot INTEGER PRIMARY KEY CHECK(slot=1), reservation_ref TEXT NOT NULL,
                spec_digest TEXT NOT NULL, generation INTEGER NOT NULL, state TEXT NOT NULL,
                requested TEXT, permit_until REAL NOT NULL
            );
            CREATE VIEW eve_jobs AS
                SELECT reservation_ref,spec_digest,permit_until,requested,state FROM permission;
        """)


def project(directory, frame):
    binding = json.loads((directory / "binding.json").read_text())
    if not isinstance(frame, dict) or set(frame) != set(FIELDS):
        raise ValueError("unknown_frame")
    if any(frame[field] != binding[field] for field in BOUND):
        raise ValueError("wrong_job")
    version, state = frame["version"], frame["state"]
    until, requested = frame["permit_until"], frame["requested"]
    if type(version) is not int or version < 0 or state not in STATES:
        raise ValueError("invalid_generation")
    if requested not in {None, "resume", "pause", "stop"}:
        raise ValueError("invalid_control")
    if state == "pausing" and requested != "pause" or state == "stopping" and requested != "stop":
        raise ValueError("invalid_control")
    if state in {"running", "resuming"} and requested not in {None, "resume"}:
        raise ValueError("invalid_control")
    if type(until) not in {int, float} or not math.isfinite(until):
        raise ValueError("invalid_lease")
    with closing(sqlite3.connect(directory / "permit.db", isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute(
            "SELECT generation,state,requested,permit_until FROM permission WHERE slot=1"
        ).fetchone()
        now = time.time()
        if not now < until <= min(binding["deadline"], now + 30):
            raise ValueError("expired_or_overlong")
        if prior is not None:
            old_version, old_state, old_control, old_until = prior
            if version < old_version or (old_state in STOP and state not in STOP):
                raise ValueError("revoked_or_superseded")
            if version == old_version and (
                (state, requested) != (old_state, old_control) or until < old_until
            ):
                raise ValueError("stale_or_conflicting_renewal")
            if now >= old_until and state not in STOP:
                raise ValueError("expired_projection")
        db.execute(
            "INSERT OR REPLACE INTO permission VALUES(1,?,?,?,?,?,?)",
            (binding["reservation_ref"], binding["spec_digest"], version, state, requested, until),
        )
        db.commit()
    return {"version": version, "state": state}


def receive():
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "project-lease":
        return 1
    try:
        raw = sys.stdin.buffer.read(2049)
        if len(raw) > 2048:
            return 1
        receipt = project(Path(sys.argv[1]), json.loads(raw))
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        return 1
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    sys.exit(receive())
