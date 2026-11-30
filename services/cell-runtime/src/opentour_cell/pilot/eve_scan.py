"""Park and resume one owner-authorized EVE source watcher without dispatching a fit."""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from opentour_cell.pilot import learning_runs as lr
from opentour_cell.pilot.eve_exchange import digest
from opentour_cell.pilot.learning_mandate import PUBLIC_EVE_MANDATE
from opentour_cell.pilot.readout import parse_manifest
from opentour_cell.pilot.repair_bundle import _private_directory, _read
from opentour_cell.pilot.training import PUBLIC_EVE_ENGAGEMENT

DISCOVERY_FILE = "eve-discovery-scope.json"
SELECTION = "eve-learning-selection.json"
_HEX = re.compile(r"[0-9a-f]{64}")
_ACTIONS = {
    "start_scan": {"ready", "parked"},
    "another_scan": {"watching", "scanning"},
    "done_for_now": {"watching", "scanning"},
}


def _need(value: object) -> None:
    if not value:
        raise ValueError("eve_scan_unavailable")


def read_discovery_scope(
    directory: Path, organization: str, workspace: str, channel: str
) -> dict[str, Any]:
    """Read the signed scope without creating watcher state."""
    from opentour_cell.pilot import signed_records as sr

    verifier = sr.PilotVerifier(
        _read(directory / "pilot-issuer-registry.json", sr.MAX_CONFIG_BYTES)
    )
    raw = verifier.verify(_read(directory / DISCOVERY_FILE, 32768), sr.GRANT_PURPOSE)
    _need(
        set(raw)
        == {
            "profile_version",
            "kind",
            "tenant",
            "engagement_id",
            "workspace",
            "channel",
            "reviewer",
            "workflow",
            "mandate_id",
            "connection_revision",
            "issued_at",
            "not_after",
        }
    )
    _need(
        raw["profile_version"] == "1.0"
        and raw["kind"] == "eve_source_discovery"
        and raw["tenant"] == organization
        and raw["workspace"] == workspace
        and raw["channel"] == channel
    )
    for key in (
        "tenant",
        "engagement_id",
        "workspace",
        "channel",
        "reviewer",
        "workflow",
        "mandate_id",
    ):
        _need(
            isinstance(raw[key], str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", str(raw[key]))
        )
    _need(
        isinstance(raw["connection_revision"], str)
        and _HEX.fullmatch(str(raw["connection_revision"]))
    )
    start, end = (datetime.fromisoformat(str(raw[k])) for k in ("issued_at", "not_after"))
    _need(
        start.utcoffset() is not None
        and end.utcoffset() is not None
        and start.timestamp() <= time.time() < end.timestamp()
    )
    return dict(raw)


class EveScanService:
    def __init__(
        self,
        directory: Path,
        organization: str,
        workspace: str,
        channel: str,
        *,
        existing_only: bool = False,
    ) -> None:
        _private_directory(directory)
        self.directory, self.organization = directory, organization
        self.workspace, self.channel = workspace, channel
        self.storage = directory / "eve-discovery"
        if not existing_only:
            self.storage.mkdir(mode=0o700, exist_ok=True)
        _private_directory(self.storage)

    @contextmanager
    def read_db(self) -> Iterator[sqlite3.Connection]:
        """Inspect an existing watcher without changing the database or its schema."""
        from opentour_cell.pilot.receipt_recovery import _open_db

        with _open_db(self.storage / "scan.sqlite3") as db:
            _need(db is not None)
            assert db is not None
            yield db

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        path = self.storage / "scan.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        try:
            st = os.fstat(fd)
            _need(
                stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
                and st.st_uid == os.getuid()
                and not st.st_mode & 0o077
            )
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS watch(
                binding TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'ready',
                generation INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
                pending INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0, source TEXT,
                last_scan REAL, problem TEXT, source_scope TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS decisions(
                binding TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(binding,key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS seen(
                binding TEXT NOT NULL, source TEXT NOT NULL, first_seen REAL NOT NULL,
                PRIMARY KEY(binding,source))""")
            db.execute("""CREATE TABLE IF NOT EXISTS proposals(
                binding TEXT NOT NULL, source TEXT NOT NULL, reservation TEXT NOT NULL,
                PRIMARY KEY(binding,source))""")
            yield db

    def signed(self) -> dict[str, Any]:
        return read_discovery_scope(self.directory, self.organization, self.workspace, self.channel)

    @contextmanager
    def current(self, actor: str, *, write: bool) -> Iterator[dict[str, Any]]:
        authority = lr.LocalLearningRunGrant(self.directory / SELECTION)
        principal = authority.principal
        _need(
            principal.role == "owner"
            and principal.channel == "slack"
            and principal.tenant == self.organization
            and principal.actor == actor
        )
        with authority.guard(principal, write=write) as scope:
            grant = self.signed()
            _need(
                actor == grant["reviewer"]
                and scope.engagement_epoch == grant["engagement_id"]
                and scope.workflow_ref == grant["workflow"]
                and scope.mandate_id == grant["mandate_id"]
                and "read" in scope.permissions
            )
            mandate = lr.LocalMandateSource(self.directory).current(scope, principal)
            _need(mandate.state == "active" and mandate.owner_id == actor)
            can = {"start", "cancel"} <= scope.permissions
            _need(not write or can)
            yield grant | {
                "can_control": can,
                "authority_revision": digest(
                    [grant, scope.grant_revision, mandate.mandate_revision]
                ),
                "binding": self.binding(grant),
                "discovery_revision": digest(grant),
            }

    @staticmethod
    def binding(grant: dict[str, Any]) -> str:
        return digest(
            [
                grant[k]
                for k in (
                    "tenant",
                    "engagement_id",
                    "workspace",
                    "channel",
                    "workflow",
                    "reviewer",
                    "mandate_id",
                    "connection_revision",
                )
            ]
        )

    def check_proposal(self, spec: dict[str, Any], *, claim: bool) -> None:
        """Called under the current native enrollment write guard, shared with Done for now."""
        grant = self.signed()
        _need(
            all(
                grant[k] == spec[k]
                for k in (
                    "tenant",
                    "engagement_id",
                    "workspace",
                    "channel",
                    "reviewer",
                    "workflow",
                    "mandate_id",
                )
            )
        )
        binding = self.binding(grant)
        with self.db() if claim else self.read_db() as db:
            row = self.existing_row(db, binding)
            source = spec.get("source_snapshot")
            _need(
                row["state"] == "watching"
                and row["source"] is not None
                and row["source"] == source
                and row["generation"] == spec.get("scan_generation")
                and row["problem"] is None
                and row["source_scope"] == digest(grant)
            )
            if claim:
                db.execute(
                    "INSERT OR IGNORE INTO proposals VALUES(?,?,?)",
                    (binding, source, spec["reservation_ref"]),
                )
            claimed = db.execute(
                "SELECT reservation FROM proposals WHERE binding=? AND source=?", (binding, source)
            ).fetchone()
            _need(claimed is None or claimed[0] == spec["reservation_ref"])

    def _public_freeze_scope(self, actor: str) -> tuple[dict[str, Any], int, str]:
        with self.current(actor, write=False) as scope, self.read_db() as db:
            row = self.existing_row(db, scope["binding"])
            generation, source_revision = row["generation"], row["source"]
            _need(
                scope["engagement_id"] == PUBLIC_EVE_ENGAGEMENT
                and scope["mandate_id"] == PUBLIC_EVE_MANDATE
                and scope["can_control"]
                and row["state"] == "watching"
                and type(generation) is int
                and generation > 0
                and isinstance(source_revision, str)
                and _HEX.fullmatch(source_revision)
                and row["source_scope"] == scope["discovery_revision"]
                and row["last_scan"] is not None
                and row["problem"] is None
            )
            return scope, generation, source_revision

    def freeze_public_intake(
        self, actor: str, generation: int | None = None, source_revision: str | None = None
    ) -> str:
        """Seal the exact admitted public source for an observed development evaluation."""
        from opentour_cell.pilot import source_intake
        from opentour_cell.pilot.intake_mcp import IntakePrincipal
        from opentour_cell.pilot.learning_mandate import LearningMandates
        from opentour_cell.pilot.live_authority import PrivateLiveAuthority

        pinned = self._public_freeze_scope(actor)
        scope, current_generation, current_source = pinned
        _need(
            (generation is None and source_revision is None)
            or (type(generation) is int and (generation, source_revision) == pinned[1:])
        )
        generation, source_revision = current_generation, current_source
        handoff = parse_manifest(_read(_handoff_path(self.directory, scope, source_revision), 4096))
        run_id = handoff["run_id"]
        _need(isinstance(run_id, str) and re.fullmatch(r"learning-[0-9a-f]{40}", run_id))
        workflow = scope["workflow"]
        store = lr.LocalLearningRunGrant(self.directory / SELECTION).store
        ledger = LearningMandates(self.directory, self.organization, PUBLIC_EVE_ENGAGEMENT)
        live = PrivateLiveAuthority(self.directory, self.organization, workflow)
        principal = IntakePrincipal(self.organization, actor, "slack")
        location = self.directory / "workplace-snapshots" / source_revision
        _private_directory(location)

        def check_current(data: dict[str, Any]) -> None:
            # The native freeze holds the same engagement write guard as the scan controls.
            _need(self._public_freeze_scope(actor) == pinned)
            delegation = data.get("delegation", {})
            _need(
                delegation.get("run_id") == run_id
                and data["workflow"] == workflow
                and data["training_allowed"] is True
                and type(data["training_expires_at"]) is int
                and time.time() < data["training_expires_at"]
                and data["development"]
                and data["protected"]
            )
            admitted = ledger.check_run(run_id, actor=delegation["delegate"])
            _need(
                admitted["mandate_id"] == scope["mandate_id"]
                and admitted["source_revision"] == source_revision
            )
            with live.guard(principal, workflow) as authorized:
                _need(
                    authorized.can_inspect
                    and authorized.engagement_epoch == PUBLIC_EVE_ENGAGEMENT
                    and authorized.dataset_ref == data["dataset_id"]
                )

        output = self.directory / (
            "eve-public-frozen-"
            + digest([scope["authority_revision"], generation, source_revision])
            + ".json"
        )
        data = source_intake.freeze_intake(
            store,
            self.directory / f"cycle-source-{run_id}.json",
            location / "trace.jsonl",
            location / "correction.jsonl",
            output,
            before_publish=check_current,
        )
        revision = data["intake_revision"]
        assert isinstance(revision, str)
        return revision

    @staticmethod
    def row(db: sqlite3.Connection, grant: dict[str, Any]) -> sqlite3.Row:
        db.execute("INSERT OR IGNORE INTO watch(binding) VALUES(?)", (grant["binding"],))
        return EveScanService.existing_row(db, grant["binding"])

    @staticmethod
    def existing_row(db: sqlite3.Connection, binding: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM watch WHERE binding=?", (binding,)).fetchone()
        _need(isinstance(row, sqlite3.Row))
        assert isinstance(row, sqlite3.Row)
        return row

    @staticmethod
    def project(row: sqlite3.Row, g: dict[str, Any]) -> dict[str, Any]:
        return {
            "state": row["state"],
            "revision": digest([g["authority_revision"], row["generation"], row["version"]]),
            "source_revision": row["source"],
            "can_control": g["can_control"],
            "generation": row["generation"],
            "last_scan": row["last_scan"],
            "reason": row["problem"],
        }

    def status(self, actor: str) -> dict[str, Any]:
        with self.current(actor, write=False) as grant, self.db() as db:
            return self.project(self.row(db, grant), grant)

    def act(self, actor: str, action: str, revision: str, key: str) -> dict[str, Any]:
        from opentour_cell.pilot.receipt_recovery import _JournalSnapshot, _open_db

        _need(action in _ACTIONS)
        with self.current(actor, write=True) as grant:
            path = self.directory / "slack-pilot.sqlite3"
            with _open_db(path) as journal_db:
                _need(journal_db is not None)
                assert journal_db is not None
                identity = journal_db.execute("SELECT binding FROM identity WHERE id=1").fetchone()
                _need(identity is not None)
                bound = json.loads(identity[0])
                _need(
                    isinstance(bound, list)
                    and len(bound) == 5
                    and bound[:2] == [self.organization, self.workspace]
                    and bound[3:] == [self.channel, str(self.directory)]
                )
                journal = _JournalSnapshot(journal_db, path, identity[0])
                journal.active(journal_db)
                expected = journal.opaque(
                    "eve_scan",
                    [self.organization, self.workspace, self.channel, actor, action, revision],
                )
                _need(hmac.compare_digest(expected, key))
            with self.db() as db:
                row = self.row(db, grant)
                if db.execute(
                    "SELECT 1 FROM decisions WHERE binding=? AND key=?", (grant["binding"], key)
                ).fetchone():
                    return self.project(row, grant)
                _need(
                    row["state"] in _ACTIONS[action]
                    and self.project(row, grant)["revision"] == revision
                )
                db.execute("INSERT INTO decisions VALUES(?,?)", (grant["binding"], key))
                if action == "another_scan":
                    if row["state"] == "watching" and not row["pending"]:
                        db.execute(
                            "UPDATE watch SET pending=1 WHERE binding=?", (grant["binding"],)
                        )
                else:
                    state = "parked" if action == "done_for_now" else "watching"
                    db.execute(
                        """UPDATE watch SET state=?,version=version+1,generation=generation+1,
                               pending=?,due=0,source=NULL,problem=NULL WHERE binding=?""",
                        (state, int(state == "watching"), grant["binding"]),
                    )
                return self.project(self.row(db, grant), grant)

    def tick(
        self,
        config: Path,
        interval: int,
        discover: Callable[[Path, str, Path, dict[str, Any]], str | None] | None = None,
    ) -> dict[str, Any]:
        # The OS releases this lock on worker death. An interrupted read may be repeated;
        # its immutable snapshot and the generation fence prevent duplicated proposals.
        grant = self.signed()
        actor = grant["reviewer"]
        lockfd = os.open(
            self.storage / "reader.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(lockfd, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return self.status(actor)
            with self.current(actor, write=True) as g, self.db() as db:
                row = self.row(db, g)
                if row["state"] in {"ready", "parked"} or (
                    row["state"] == "watching" and not row["pending"] and time.time() < row["due"]
                ):
                    return self.project(row, g)
                generation = row["generation"]
                auth_revision = g["authority_revision"]
                db.execute(
                    "UPDATE watch SET state='scanning',pending=0,version=version+1 WHERE binding=?",
                    (g["binding"],),
                )
            problem = None
            try:
                source = (discover or discover_sources)(
                    self.directory, self.organization, config, g
                )
                _need(source is None or isinstance(source, str) and _HEX.fullmatch(source))
            except (KeyError, ValueError, OSError, sqlite3.Error):
                source, problem = None, "source_unavailable"
            with self.current(actor, write=True) as g, self.db() as db:
                row = self.row(db, g)
                if (
                    row["generation"] != generation
                    or row["state"] != "scanning"
                    or g["authority_revision"] != auth_revision
                ):
                    return self.project(row, g)
                now = time.time()
                if source is not None:
                    db.execute(
                        "INSERT OR IGNORE INTO seen VALUES(?,?,?)", (g["binding"], source, now)
                    )
                db.execute(
                    """UPDATE watch SET state='watching',due=?,last_scan=?,problem=?,
                              source=?,source_scope=?,version=version+1 WHERE binding=?""",
                    (now + interval, now, problem, source, g["discovery_revision"], g["binding"]),
                )
                return self.project(self.row(db, g), g)


def _handoff_path(directory: Path, scope: dict[str, Any], source_revision: str) -> Path:
    return (
        directory
        / "eve-discovery"
        / ("public-source-" + digest([EveScanService.binding(scope), source_revision]) + ".json")
    )


def discover_sources(
    directory: Path, organization: str, config: Path, grant: dict[str, Any]
) -> str | None:
    from opentour_cell.pilot import autonomous_cycle, repair_workflow, workplace_context

    cfg = repair_workflow._private_json(config)
    store, ledger, scope, agreement, connection = autonomous_cycle._context(
        directory, organization, cfg
    )
    _need(
        scope["workflow"] == grant["workflow"]
        and cfg["engagement"] == grant["engagement_id"]
        and cfg["mandate_id"] == grant["mandate_id"]
        and agreement["connection_revision"] == grant["connection_revision"]
    )
    # Native intake pins both the bounded catalog and the correction provenance.
    # It performs source admission only. A fit is a separate, Slack-authorized operation.
    try:
        admission, acquired, grant_path = autonomous_cycle._admit(
            directory, cfg, store, ledger, scope, connection, workplace_context, agreement
        )
    except workplace_context.WorkplaceError as error:
        if str(error) == "workplace_resource_pair_missing":
            return None
        raise
    source_revision = str(acquired["snapshot_revision"])
    if grant["engagement_id"] == PUBLIC_EVE_ENGAGEMENT:
        from opentour_cell.pilot.live_authority import public_eve_source_guard

        run_id = admission["run_id"]
        location = directory / "workplace-snapshots" / source_revision
        _need(
            grant["mandate_id"] == PUBLIC_EVE_MANDATE
            and admission["source_revision"] == source_revision
            and _HEX.fullmatch(source_revision)
            and re.fullmatch(r"learning-[0-9a-f]{40}", run_id)
            and grant_path == directory / f"cycle-source-{run_id}.json"
            and acquired["trace_path"] == str(location / "trace.jsonl")
            and acquired["correction_path"] == str(location / "correction.jsonl")
        )
        with (
            store.engagement_guard(engagement_id=PUBLIC_EVE_ENGAGEMENT),
            public_eve_source_guard(
                directory,
                organization,
                grant["workflow"],
                connection_revision=grant["connection_revision"],
            ),
        ):
            repair_workflow._record(
                _handoff_path(directory, grant, source_revision), {"run_id": run_id}
            )
    return source_revision


def installed(directory: Path) -> bool:
    return os.path.lexists(directory / DISCOVERY_FILE) or os.path.lexists(
        directory / "eve-discovery" / "scan.sqlite3"
    )


def scan_tick(directory: Path, organization: str, config: Path, interval: int) -> dict[str, Any]:
    try:
        from opentour_cell.pilot.signed_records import (
            GRANT_PURPOSE,
            MAX_CONFIG_BYTES,
            PilotRecordRefused,
            PilotVerifier,
        )
    except ImportError:
        return {"state": "held", "reason": "check_eve_discovery_authority"}

    try:
        verifier = PilotVerifier(_read(directory / "pilot-issuer-registry.json", MAX_CONFIG_BYTES))
        selector = verifier.verify(_read(directory / DISCOVERY_FILE, 32768), GRANT_PURPOSE)
        _need(
            isinstance(selector.get("workspace"), str) and isinstance(selector.get("channel"), str)
        )
        service = EveScanService(
            directory, organization, str(selector["workspace"]), str(selector["channel"])
        )
        return service.tick(config, interval)
    except (OSError, KeyError, ValueError, sqlite3.Error, PilotRecordRefused):
        return {"state": "held", "reason": "check_eve_discovery_authority"}


def open_eve_scan_service(
    directory: Path, organization: str, workspace: str, channel: str
) -> EveScanService | None:
    if not os.path.lexists(directory / DISCOVERY_FILE):
        return None
    return EveScanService(directory, organization, workspace, channel)
