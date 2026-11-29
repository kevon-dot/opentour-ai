"""Run with unittest discovery and services/cell-runtime/src on PYTHONPATH."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import AuthenticationError
from multiprocessing.connection import Listener
from pathlib import Path
from unittest.mock import patch

from eve_exchange_port_fixture import FIXTURE_AUTH, FixturePort
from opentour_cell.pilot.eve_exchange import Exchange


# A fresh subprocess for every request, with no reference to the controller's
# filesystem; the RPC reads bounded JSON bytes and never deserializes pickle.
PEER = """
import json, sys
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client
wire=json.load(sys.stdin)
try:
    with Client(('127.0.0.1', wire['port']), authkey=wire['challenge'].encode()) as peer:
        peer.send_bytes(json.dumps(wire['message']).encode())
        print(peer.recv_bytes(2048).decode())
except AuthenticationError:
    print('{"unauthenticated":true}')
"""


class RemoteExchangeQualification(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.runner = self.base / "runner"
        self.runner.mkdir()
        self.exchange = Exchange(self.base / "controller")
        self.now = int(time.time())
        self.spec = {
            "reviewer": "generated-reviewer", "reservation_ref": "generated-reservation",
            "starts_at": self.now - 1, "deadline": self.now + 240, "steps": 8,
        }
        self.ref = self.spec["reservation_ref"]
        self.row = self.admit()
        self.port = FixturePort(self.exchange, self.ref, "generated-runner")
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)

    def admit(self):
        return self.exchange.admit(
            self.ref, self.spec, actor=self.spec["reviewer"], decision_key="generated-click"
        )

    def call(self, op="poll", *, auth=FIXTURE_AUTH, **details):
        message = {"op": op, "run": self.row["run_ref"], "spec": self.row["spec_digest"], **details}
        with Listener(("127.0.0.1", 0), authkey=FIXTURE_AUTH) as listener:
            served = self.pool.submit(self.port.serve_one, listener)
            payload = {"port": listener.address[1], "challenge": auth.decode(), "message": message}
            client = subprocess.run(
                [sys.executable, "-I", "-B", "-c", PEER], cwd=self.runner,
                input=json.dumps(payload), capture_output=True, text=True,
                check=True, timeout=5, env={"PATH": os.defpath},
            )
            if auth != FIXTURE_AUTH:
                with self.assertRaises(AuthenticationError):
                    served.result(timeout=3)
            else:
                served.result(timeout=3)
        return json.loads(client.stdout)

    def report(self, command, state, step, checkpoint=None):
        return self.call(
            "receipt", revision=command["revision"], state=state, step=step, checkpoint=checkpoint
        )

    def test_one_admission_and_reconnected_controls(self):
        self.assertEqual(self.admit()["run_ref"], self.row["run_ref"])
        first = self.call()
        self.assertEqual(first["state"], "queued")
        claimed_at = self.exchange.get(self.ref)["launched_at"]
        self.assertIsNotNone(claimed_at)
        # A repeated poll proves one controller claim. An actual remote launcher
        # must still deduplicate the delivered generation across a crash.
        self.assertEqual(self.call(), first)
        self.assertEqual(self.exchange.get(self.ref)["launched_at"], claimed_at)
        self.assertEqual(self.report(first, "running", 1)["state"], "running")
        self.assertEqual(self.report(first, "running", 1), {"refused": True})
        running = self.call()
        self.assertEqual(self.report(running, "running", 3)["state"], "running")
        self.assertEqual(self.report(running, "running", 2), {"refused": True})

        paused = self.exchange.control(self.ref, "pause", running["revision"], "pause-key")
        self.assertEqual(
            self.exchange.control(self.ref, "pause", running["revision"], "pause-key")["revision"],
            paused["revision"],
        )
        self.assertEqual(self.report(running, "running", 4), {"refused": True})
        pending = self.call()
        self.assertEqual(pending["state"], "pausing")
        self.assertEqual(self.report(pending, "paused", 3), {"refused": True})
        self.assertEqual(self.report(pending, "paused", 3, 3)["state"], "paused")
        # Reopen the durable authoritative store while the runner is disconnected.
        self.exchange = Exchange(self.base / "controller")
        self.port = FixturePort(self.exchange, self.ref, "generated-runner")
        saved = self.call()
        self.assertEqual(saved["checkpoint"], 3)
        self.exchange.control(self.ref, "resume", saved["revision"], "resume-key")
        resume = self.call()
        self.assertEqual(resume["state"], "resuming")
        self.assertEqual(self.report(resume, "running", 4)["state"], "running")
        self.exchange.control(self.ref, "stop", self.call()["revision"], "stop-key")
        stop = self.call()
        self.assertEqual(stop["state"], "stopping")
        self.assertEqual(self.report(stop, "stopped", 4)["state"], "stopped")
        self.assertEqual(self.report(resume, "running", 5), {"refused": True})
        self.assertEqual(self.call()["state"], "stopped")
        self.assertEqual(list(self.base.rglob("*.sqlite3")), [self.exchange.path])
        self.assertEqual(list(self.runner.iterdir()), [])

    def test_concurrent_stop_wins_before_launch_claim(self):
        # Seed only a fresh generated host heartbeat so the native Stop is valid.
        self.exchange.observe(self.row, "queued")
        claim = self.exchange.begin_launch

        def stop_before_claim(row):
            self.exchange.control(self.ref, "stop", row["revision"], "stop-before-claim")
            return claim(row)

        with patch.object(self.exchange, "begin_launch", side_effect=stop_before_claim):
            self.assertEqual(self.call(), {"refused": True})
        self.assertEqual(self.call()["state"], "stopping")
        self.assertEqual(self.exchange.get(self.ref)["launched"], -1)

    def test_expiry_between_poll_and_launch_claim(self):
        claim = self.exchange.begin_launch
        with patch("time.time", return_value=self.now) as clock:
            def expire_before_claim(row):
                clock.return_value = row["permit_until"] + 1
                return claim(row)

            with patch.object(self.exchange, "begin_launch", side_effect=expire_before_claim):
                self.assertEqual(self.call(), {"refused": True})
        self.assertEqual(self.exchange.get(self.ref)["launched"], -1)

    def test_expiry_wins_after_successful_claim_before_reply(self):
        claim = self.exchange.begin_launch
        with patch("time.time", return_value=self.now) as clock:
            def expire_after_claim(row):
                acquired = claim(row)
                clock.return_value = row["permit_until"] + 1
                return acquired

            with patch.object(self.exchange, "begin_launch", side_effect=expire_after_claim):
                self.assertEqual(self.call(), {"refused": True})
        self.assertEqual(self.exchange.get(self.ref)["launched"], self.row["version"])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux network namespaces")
    def test_offline_child_returns_progress_through_supervisor(self):
        # Only this small, fixed fixture runs inside the second network namespace.
        # The supervisor retains the channel. Neither its challenge nor a journal
        # path crosses the trainer's input or environment boundary.
        with Listener(("127.0.0.1", 0), authkey=FIXTURE_AUTH) as coordinator:
            supervisor_namespace = os.stat("/proc/self/ns/net").st_ino
            child = """
import json, os, socket, sys
args = json.load(sys.stdin)
assert os.stat('/proc/self/ns/net').st_ino != args['supervisor_namespace']
assert {name for _, name in socket.if_nameindex()} == {'lo'}
with socket.socket() as sock:
    sock.settimeout(0.5)
    assert sock.connect_ex(('127.0.0.1', args['sentinel_port'])) != 0
print(json.dumps({'state': 'running', 'step': len(args['generated_batch'])}))
"""
            command = [
                "sudo", "-n", "unshare", "--net", "--", "setpriv",
                "--reuid", str(os.getuid()), "--regid", str(os.getgid()),
                "--clear-groups", "--no-new-privs", "--bounding-set=-all",
                sys.executable, "-I", "-B", "-c", child,
            ]
            if os.geteuid() == 0:
                command = command[2:]
            result = subprocess.run(
                command, input=json.dumps({
                    "supervisor_namespace": supervisor_namespace,
                    "sentinel_port": coordinator.address[1], "generated_batch": [0, 1],
                }), cwd=self.runner, env={"PATH": "/usr/sbin:/usr/bin:/bin"},
                capture_output=True, text=True, check=True, timeout=5,
            )
        observation = json.loads(result.stdout)
        command = self.call()
        self.assertEqual(self.report(command, **observation)["state"], "running")
        self.assertEqual(self.call()["step"], 2)
        self.assertEqual(list(self.runner.iterdir()), [])

    def test_peer_binding_and_lease_fail_closed(self):
        self.assertEqual(self.call(auth=b"public-wrong-fixture"), {"unauthenticated": True})
        for change in ({"run": "other"}, {"spec": "other"}, {"op": "renew"}, {"op": "admit"}):
            self.assertEqual(self.call(**change), {"refused": True})
        first = self.call()
        with patch("time.time", return_value=first["until"] - 1):
            self.exchange.renew(self.ref, self.row["spec_digest"])
            renewed = self.call()
        self.assertGreater(renewed["until"], first["until"])
        self.assertLessEqual(renewed["until"], self.spec["deadline"])
        with patch("time.time", return_value=renewed["until"] + 1):
            self.assertEqual(self.call(), {"refused": True})
            self.assertEqual(self.report(first, "running", 1), {"refused": True})
            self.exchange.renew(self.ref, self.row["spec_digest"])
            self.assertEqual(self.call(), {"refused": True})
        self.assertEqual(self.exchange.get(self.ref)["state"], "queued")
