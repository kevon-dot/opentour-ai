"""An off-Pod cutoff for one preauthorized, immediate-admission Runpod rental."""

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

Request = Callable[[str, str], tuple[int, Any]]
MARGIN = 180
MARKER = "OPENTOUR_RENTAL_REF"
SCHEMA = """CREATE TABLE IF NOT EXISTS rental (
    slot INTEGER PRIMARY KEY CHECK(slot = 1), marker TEXT NOT NULL, deadline INTEGER NOT NULL,
    seen INTEGER NOT NULL, heartbeat INTEGER, identity TEXT, pod TEXT, claimed INTEGER DEFAULT 0,
    gone INTEGER DEFAULT 0, cap INTEGER NOT NULL, hourly INTEGER NOT NULL,
    overhead INTEGER NOT NULL, gpu TEXT NOT NULL, image TEXT NOT NULL, disk INTEGER NOT NULL
)"""


def connect(directory: Path) -> sqlite3.Connection:
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if directory.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("state directory must be private and owned by the service account")
    db = sqlite3.connect(directory / "rental.sqlite", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(SCHEMA)
    return db


def arm(
    db: sqlite3.Connection,
    now: int,
    cents: int,
    hourly: int,
    seconds: int,
    *,
    overhead: int,
    gpu: str,
    image: str,
    disk: int,
) -> None:
    if min(cents, hourly, seconds, disk) <= 0 or not 0 <= overhead < hourly:
        raise ValueError("invalid cap, duration, disk or quoted non-compute overhead")
    if not gpu.strip() or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("exact GPU and digest-pinned image required")
    window = min(seconds, cents * 3600 // hourly)
    if window <= MARGIN:
        raise ValueError("budget does not cover the cutoff margin")
    db.execute(
        """INSERT INTO rental
           (slot,marker,deadline,seen,cap,hourly,overhead,gpu,image,disk)
           VALUES (1,?,?,?,?,?,?,?,?,?)""",
        (
            secrets.token_hex(16),
            now + window - MARGIN,
            now,
            cents,
            hourly,
            overhead,
            gpu,
            image,
            disk,
        ),
    )


def within_quote(pod: dict[str, Any], row: sqlite3.Row) -> bool:
    # The provider quotes compute in USD/hour. The approved overhead covers all other charges
    # on exactly the quoted local disk. An external volume would outlive deletion.
    try:
        cost = Decimal(str(pod.get("cost")))
        if not cost.is_finite() or cost < 0 or cost * 100 + row["overhead"] > row["hourly"]:
            return False
    except InvalidOperation:
        return False
    gpu, mounts = pod.get("gpu"), pod.get("mounts")
    return (
        pod.get("cloud") == "SECURE"
        and pod.get("locked") is False
        and pod.get("image") == row["image"]
        and type(pod.get("disk")) is int
        and pod["disk"] == row["disk"]
        and isinstance(gpu, dict)
        and gpu.get("id") == row["gpu"]
        and type(gpu.get("count")) is int
        and gpu["count"] == 1
        and isinstance(mounts, dict)
        and set(mounts) <= {"network", "global"}
        and mounts.get("network", []) == []
        and mounts.get("global", []) == []
    )


def metadata(pod: Any, marker: str) -> bool:
    return (
        pod.get("name") == "eve-" + marker
        and isinstance(pod.get("env"), dict)
        and pod["env"].get(MARKER) == marker
    )


def discover(request: Request, marker: str, *, bound: str | None = None) -> str | None:
    ids: set[str] = set()
    cursors: set[str] = set()
    params = {"limit": "100"}
    while True:
        status, response = request("GET", "/v2/pods?" + urlencode(params))
        if status != 200:
            raise RuntimeError(f"inventory HTTP {status}")
        if not isinstance(response["pods"], list):
            raise ValueError("invalid inventory")
        for pod in response["pods"]:
            if pod.get("id") == bound and bound is not None or metadata(pod, marker):
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pod["id"]):
                    raise ValueError("invalid Pod id")
                ids.add(pod["id"])
        page = response["pagination"]
        cursor = page["nextCursor"]
        if page["hasNextPage"] is False and cursor is None:
            break
        if page["hasNextPage"] is not True or not isinstance(cursor, str) or not cursor:
            raise ValueError("invalid pagination")
        if cursor in cursors:
            raise ValueError("inventory cursor repeated")
        cursors.add(cursor)
        params["cursor"] = cursor
    if len(ids) > 1:
        raise RuntimeError("ambiguous rental identity; operator intervention required")
    return next(iter(ids), None)


def tick(db: sqlite3.Connection, now: int, identity: str, request: Request) -> str:
    row = db.execute("SELECT * FROM rental").fetchone()
    if not row:
        return "idle"
    if row["identity"] not in (None, identity):
        raise RuntimeError("controller credential changed")
    # A wall-clock regression triggers an early cutoff, including after a restart.
    deadline = min(now, row["deadline"]) if now < row["seen"] else row["deadline"]
    db.execute("UPDATE rental SET seen=?,deadline=?,heartbeat=NULL", (now, deadline))
    pod = row["pod"]
    if pod is None:
        pod = discover(request, row["marker"])
        db.execute("UPDATE rental SET identity=?,pod=?,heartbeat=?", (identity, pod, now))
        if pod is None:
            return "waiting for admission" if now < deadline else "expired; watching late admission"
    path = "/v2/pods/" + pod
    status, body = request("GET", path)
    if status == 404:
        if discover(request, row["marker"], bound=pod) is not None:
            raise RuntimeError("provider lookup and inventory disagree")
        db.execute("UPDATE rental SET gone=1")
        return "termination confirmed; continuing to watch the bound id"
    if status != 200 or body.get("id") != pod:
        raise RuntimeError(f"unverified bound Pod (HTTP {status})")
    if not within_quote(body, row):
        deadline = min(now, deadline)
        db.execute("UPDATE rental SET deadline=?", (deadline,))
    if now < deadline and not row["gone"]:
        return "monitoring bound Pod"
    status, _ = request("DELETE", path)
    if status not in (204, 404):
        raise RuntimeError(f"termination HTTP {status}")
    # Inventory removal is verified by a separate read, also after a lost response.
    return "termination requested; awaiting readback"


def binding(db: sqlite3.Connection, now: int) -> dict[str, Any]:
    row = db.execute("SELECT * FROM rental").fetchone()
    if (
        not row
        or row["gone"]
        or row["pod"]
        or row["claimed"]
        or row["heartbeat"] is None
        or not 0 <= now - row["heartbeat"] <= 30
        or now >= row["deadline"]
    ):
        raise RuntimeError("cutoff unavailable for a new admission")
    # Persist the claim before emitting the binding. An uncertain create is never submitted twice.
    claimed = db.execute(
        """UPDATE rental SET claimed=1 WHERE slot=1 AND claimed=0 AND pod IS NULL
           AND gone=0 AND deadline>? AND heartbeat BETWEEN ? AND ?""",
        (now, now - 30, now),
    )
    if claimed.rowcount != 1:
        raise RuntimeError("rental already claimed or watcher unavailable")
    marker = row["marker"]
    return {
        "name": "eve-" + marker,
        "env": {MARKER: marker},
        "deadline": row["deadline"],
        "expected_image": row["image"],
        "expected_gpu": row["gpu"],
        "expected_disk": row["disk"],
    }


class Provider:
    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError("missing controller credential")
        self.token = token
        self.identity = hashlib.sha256(token.encode()).hexdigest()

    def request(self, method: str, path: str) -> tuple[int, Any]:
        connection = http.client.HTTPSConnection("api.runpod.io", timeout=8)
        try:
            connection.request(method, path, headers={"Authorization": "Bearer " + self.token})
            response = connection.getresponse()
            # Provider errors and unrelated Pod environments must never enter logs.
            data = json.load(response) if response.status == 200 else None
            return response.status, data
        finally:
            connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("arm")
    setup.add_argument("--cap-cents", type=int, required=True)
    setup.add_argument("--all-in-cents-per-hour", type=int, required=True)
    setup.add_argument("--max-seconds", type=int, required=True)
    setup.add_argument("--noncompute-cents-per-hour", type=int, required=True)
    setup.add_argument("--gpu", required=True)
    setup.add_argument("--image", required=True)
    setup.add_argument("--disk-gb", type=int, required=True)
    commands.add_parser("binding")
    commands.add_parser("watch")
    args = parser.parse_args()
    with contextlib.closing(connect(args.state)) as db:
        now = int(time.time())
        if args.command == "arm":
            arm(
                db,
                now,
                args.cap_cents,
                args.all_in_cents_per_hour,
                args.max_seconds,
                overhead=args.noncompute_cents_per_hour,
                gpu=args.gpu,
                image=args.image,
                disk=args.disk_gb,
            )
            print("Window recorded. Waiting for the independent watcher's provider preflight.")
        elif args.command == "binding":
            print(json.dumps(binding(db, now)))
        else:
            token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "runpod-authorization").read_text()
            api = Provider(token.strip())
            while True:
                # On failure systemd restarts the process. The persisted deadline never moves out.
                outcome = tick(db, int(time.time()), api.identity, api.request)
                print(outcome, flush=True)
                time.sleep(10)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, sqlite3.Error, KeyError, http.client.HTTPException):
        # Avoid accidentally logging credential or provider payloads on a malformed response.
        sys.exit("Cutoff operation failed. Inspect controller health and the bound rental.")
