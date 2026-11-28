"""Generated provider fixtures for the independently supervised rental window."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from infrastructure.runpod_cutoff import MARKER, arm, binding, connect, discover, tick

IMAGE = "example.invalid/eve@sha256:" + "a" * 64
GPU = "fixture-80gb"
SHAPE: dict[str, Any] = {"overhead": 10, "gpu": GPU, "image": IMAGE, "disk": 240}


class Inventory:
    def __init__(self) -> None:
        self.pages: list[list[dict[str, Any]]] = [[]]
        self.details: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []
        self.delete_status = 204
        self.lost_delete_reply = False
        self.remove_on_delete = True
        self.status = 200

    def request(self, method: str, path: str) -> tuple[int, Any]:
        if self.status != 200:
            return self.status, {}
        if path.startswith("/v2/pods?"):
            page = int(parse_qs(urlsplit(path).query).get("cursor", ["0"])[0])
            more = page + 1 < len(self.pages)
            return 200, {
                "pods": self.pages[page],
                "pagination": {"hasNextPage": more, "nextCursor": str(page + 1) if more else None},
            }
        pod_id = path.removeprefix("/v2/pods/")
        if method == "GET":
            return (200, self.details[pod_id]) if pod_id in self.details else (404, None)
        if method != "DELETE":
            raise AssertionError(method)
        self.deleted.append(pod_id)
        if self.delete_status == 204 and self.remove_on_delete:
            del self.details[pod_id]
            self.pages = [[p for p in page if p["id"] != pod_id] for page in self.pages]
        if self.lost_delete_reply:
            raise TimeoutError
        return self.delete_status, None


class CutoffTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.db = connect(self.directory)
        self.addCleanup(lambda: self.db.close())
        self.api = Inventory()
        arm(self.db, 1000, cents=60, hourly=360, seconds=9999, **SHAPE)

    def poll(self, now: int) -> str:
        return tick(self.db, now, "fixture-controller", self.api.request)

    def claim(self) -> dict[str, Any]:
        self.poll(1000)
        return binding(self.db, 1000)

    def admit(self, config: dict[str, Any]) -> None:
        pod = {
            "id": "fixture-pod",
            "name": config["name"],
            "env": config["env"],
            "cost": 3.50,
            "disk": 240,
            "gpu": {"id": GPU, "count": 1},
            "cloud": "SECURE",
            "image": IMAGE,
            "mounts": {},
            "locked": False,
        }
        self.api.pages.append([pod])
        self.api.details[pod["id"]] = dict(pod)

    def test_preflight_and_single_use_across_restart(self) -> None:
        with self.assertRaises(RuntimeError):
            binding(self.db, 1000)
        config = self.claim()
        self.assertEqual(config["deadline"], 1420)
        self.db.close()
        self.db = connect(self.directory)
        with self.assertRaises(RuntimeError):
            binding(self.db, 1001)
        with self.assertRaises(sqlite3.IntegrityError):
            arm(self.db, 1100, 500, 20, 3600, **SHAPE)
        self.admit(config)
        self.assertIn("monitoring", self.poll(1419))
        self.assertEqual(self.api.deleted, [])
        self.assertIn("requested", self.poll(1420))
        self.assertIn("confirmed", self.poll(1421))

    def test_stale_or_failed_controller_cannot_issue_binding(self) -> None:
        self.api.status = 403
        with self.assertRaises(RuntimeError):
            self.poll(1000)
        with self.assertRaises(RuntimeError):
            binding(self.db, 1001)
        self.api.status = 200
        self.poll(1000)
        for now in (999, 1031, 1420):
            with self.assertRaises(RuntimeError):
                binding(self.db, now)

    def test_late_admission_after_lost_create_and_lost_delete(self) -> None:
        config = self.claim()
        self.assertIn("late admission", self.poll(1450))
        self.admit(config)
        self.api.lost_delete_reply = True
        with self.assertRaises(TimeoutError):
            self.poll(1500)
        self.db.close()
        self.db = connect(self.directory)
        self.assertIn("confirmed", self.poll(1510))
        self.assertEqual(self.api.deleted, ["fixture-pod"])

    def test_refuses_name_only_marker_only_and_ambiguous(self) -> None:
        config = self.claim()
        self.api.pages = [
            [{"id": "a", "name": config["name"], "env": {}}],
            [{"id": "b", "name": "different", "env": config["env"]}],
        ]
        self.assertIn("late admission", self.poll(1420))
        self.admit(config)
        self.api.pages[0].append({"id": "copy", "name": config["name"], "env": config["env"]})
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.poll(1421)
        self.assertEqual(self.api.deleted, [])

    def test_credential_switch_and_missing_readback(self) -> None:
        self.admit(self.claim())
        self.poll(1100)
        with self.assertRaisesRegex(RuntimeError, "credential changed"):
            tick(self.db, 1420, "different-fixture-controller", self.api.request)
        self.api.remove_on_delete = False
        self.assertIn("requested", self.poll(1421))
        self.api.delete_status = 409
        with self.assertRaisesRegex(RuntimeError, "409"):
            self.poll(1422)
        del self.api.details["fixture-pod"]
        with self.assertRaisesRegex(RuntimeError, "disagree"):
            self.poll(1433)
        self.assertFalse(self.db.execute("SELECT gone FROM rental").fetchone()[0])

    def test_bound_id_survives_rename_and_clock_regression(self) -> None:
        self.admit(self.claim())
        self.poll(1100)
        self.api.details["fixture-pod"]["name"] = "renamed"
        self.assertIn("requested", self.poll(1090))
        self.assertEqual(self.api.deleted, ["fixture-pod"])

    def test_bad_pagination_and_bad_id_do_not_choose_a_target(self) -> None:
        def loop(method: str, path: str) -> tuple[int, Any]:
            return 200, {"pods": [], "pagination": {"hasNextPage": True, "nextCursor": "same"}}

        with self.assertRaisesRegex(ValueError, "repeated"):
            discover(loop, "marker")
        self.api.pages = [[{"id": "../wrong", "name": "eve-marker", "env": {MARKER: "marker"}}]]
        with self.assertRaisesRegex(ValueError, "invalid Pod id"):
            discover(self.api.request, "marker")

    def test_bound_id_present_without_markers_prevents_confirmation(self) -> None:
        self.admit(self.claim())
        self.poll(1000)
        self.api.pages = [[], [{"name": "renamed", "env": {}, "id": "fixture-pod"}]]
        del self.api.details["fixture-pod"]
        with self.assertRaisesRegex(RuntimeError, "disagree"):
            self.poll(1410)
        self.assertFalse(self.db.execute("SELECT gone FROM rental").fetchone()[0])

    def test_empty_mount_arrays_allow_approved_pod(self) -> None:
        self.admit(self.claim())
        empty_mounts: tuple[dict[str, list[object]], ...] = (
            {},
            {"network": []},
            {"global": []},
            {"global": [], "network": []},
        )
        for mounts in empty_mounts:
            with self.subTest(mounts=mounts):
                self.api.details["fixture-pod"]["mounts"] = mounts
                self.assertIn("monitoring", self.poll(1001))
        self.assertEqual(self.api.deleted, [])

    def test_rejects_excessive_compute_or_shape_changes_on_every_observation(self) -> None:
        self.admit(self.claim())
        self.assertIn("monitoring", self.poll(1001))
        self.api.remove_on_delete = False
        original = self.api.details["fixture-pod"]
        for update in (
            {"cost": 3.51},
            {"cost": float("nan")},
            {"cost": None},
            {"cost": -2},
            {"gpu": {"id": GPU, "count": 2}},
            {"image": "other"},
            {"disk": 500},
            {"mounts": {"network": [{"id": "other"}]}},
            {"mounts": {"global": [{"id": "other"}]}},
            {"mounts": {"persistent": {"size": 10}}},
            {"locked": True},
            {"cloud": "COMMUNITY"},
        ):
            with self.subTest(field=list(update)):
                self.db.execute("UPDATE rental SET deadline=1420")
                self.api.details["fixture-pod"] = {**original, **update}
                self.assertIn("requested", self.poll(1002))
                self.assertEqual(self.db.execute("SELECT deadline FROM rental").fetchone()[0], 1002)
        self.api.details["fixture-pod"] = original
        self.assertIn("requested", self.poll(1003))

    def test_time_limited_window_and_insufficient_funds(self) -> None:
        self.db.execute("DELETE FROM rental")
        with self.assertRaises(ValueError):
            arm(self.db, 1000, 1, 500, 50, **SHAPE)
        arm(self.db, 1000, 500, 25, 600, **SHAPE)
        self.assertEqual(self.claim()["deadline"], 1420)
