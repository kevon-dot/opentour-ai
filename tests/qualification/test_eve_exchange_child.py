"""Exercise the published trainer lifecycle with OS children and a generated step function."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    # In isolated mode the fixture child imports only the exact checkout's packages.
    repo = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(repo / "services/cell-runtime/src"), str(repo / "training/src")]

from opentour_cell.pilot.eve_exchange import Exchange
from opentour_training.training import eve_sft
from opentour_training.training.eve_host import TrainerHost
from opentour_training.training.eve_run import Run


def generated_steps(_args, run, saved, elapsed):
    """Exercise native locking, boundary and recovery without a model or provider."""
    checkpoint_path = run.directory / "generated-checkpoint.json"
    start_step = saved["completed_steps"]
    if saved["status"] == "paused":
        data = checkpoint_path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == saved["checkpoint"]["sha256"]
        assert json.loads(data) == [saved["run_id"], start_step]
        with run.edit() as state:
            state.update(status="running", resumed_from_step=start_step)

    while True:
        with run.edit() as state:
            step = min(start_step + 2, state["completed_steps"] + 1)

            def checkpoint():
                data = json.dumps([state["run_id"], step]).encode()
                checkpoint_path.write_bytes(data)
                return {"sha256": hashlib.sha256(data).hexdigest()}

            if run.boundary(state, step, elapsed, 0, checkpoint):
                return
        time.sleep(0.015)


class NativeChildQualification(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.paths = [self.root / part for part in ("model", "inputs", "work")]
        for path in self.paths:
            path.mkdir(mode=0o700)
        self.exchange = Exchange(self.root / "controller-exchange")
        self.children = []
        self.arguments = []
        self.addCleanup(self.clean_children)
        self.image = "sha256:" + "0" * 64
        now = int(time.time())
        self.ref = "generated-native-process"
        spec = {
            "reservation_ref": self.ref, "reviewer": "generated-reviewer",
            "starts_at": now - 1, "deadline": now + 120, "steps": 8, "max_rows": 2,
            "model_revision": eve_sft.BASE_REVISION, "image_id": self.image,
        }
        for field in ("development_sha256", "protected_sha256"):
            # The published host verifies both input files before claiming a launch.
            data = json.dumps([field, "generated"]).encode()
            identity = hashlib.sha256(data).hexdigest()
            (self.paths[1] / (identity + ".json")).write_bytes(data)
            spec[field] = identity
        self.job = self.exchange.admit(
            self.ref, spec, actor=spec["reviewer"], decision_key="generated-native-click"
        )

    def clean_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stderr.close()

    def process(self, args):
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            env={"PATH": os.defpath}, close_fds=True, start_new_session=True,
        )
        self.children.append(child)
        return child

    def spawn(self, args):
        self.arguments.append(tuple(args))
        return self.process(args)

    def host(self, spawn=None):
        return TrainerHost(self.exchange, *self.paths, self.image, spawn=spawn or self.spawn)

    def wait_for(self, host, status, steps=None):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            host.tick()
            row = self.exchange.get(self.ref)
            if row["state"] == status and (steps is None or row["completed_steps"] == steps):
                return row
            time.sleep(0.015)
        self.fail(f"Expected {status}/{steps}; observed {row['state']}/{row['completed_steps']}")

    def test_concurrent_claim_duplicate_child_checkpoint_resume_and_process_death(self):
        # Each freshly constructed host has lost its in-memory child map.
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda host: host.tick(), (self.host(), self.host())))
        running = self.wait_for(self.host(), "running", 2)
        self.assertEqual([args[0] for args in self.arguments], ["fit"])
        fit = self.children[0]

        duplicate = self.process(self.arguments[0])
        self.assertEqual(duplicate.wait(timeout=5), 1)
        self.assertIn(b"trainer_already_active", duplicate.stderr.read())
        self.assertIsNone(fit.poll())

        self.exchange.control(self.ref, "pause", running["revision"], "generated-pause")
        paused = self.wait_for(self.host(), "paused", 2)
        self.assertEqual(fit.wait(timeout=5), 0)
        self.assertEqual(paused["checkpoint_step"], 2)
        recovered = self.host()
        self.assertEqual(self.wait_for(recovered, "paused")["trainer_id"], running["trainer_id"])

        self.exchange.control(self.ref, "resume", paused["revision"], "generated-resume")
        self.exchange.control(self.ref, "resume", paused["revision"], "generated-resume")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda host: host.tick(), (recovered, self.host())))
        resumed = self.wait_for(self.host(), "running", 4)
        self.assertEqual([args[0] for args in self.arguments], ["fit", "resume"])
        self.assertEqual(resumed["trainer_id"], running["trainer_id"])
        run = Run(self.paths[2] / self.job["run_ref"] / "trainer")
        self.assertEqual(run.control("status")["resumed_from_step"], 2)

        child = self.children[-1]
        child.kill()
        self.assertLess(child.wait(timeout=5), 0)
        held = self.wait_for(self.host(), "held", 4)
        self.assertEqual(held["trainer_id"], running["trainer_id"])
        with self.assertRaisesRegex(ValueError, "stale_eve_control"):
            self.exchange.control(self.ref, "resume", held["revision"], "retry-dead-fit")
        self.host().tick()
        self.assertEqual(len(self.arguments), 2)
        self.assertFalse((run.directory.parent / "candidate").exists())

    def test_child_stops_at_native_lease_expiry_without_supervisor_ticks(self):
        running = self.wait_for(self.host(), "running", 2)
        child = self.children[0]
        remaining = running["permit_until"] - time.time()
        self.assertGreater(remaining, 0)
        self.assertLess(running["permit_until"], running["deadline"])
        # Let the actual 30-second permit expire. No supervisor poll, database
        # mutation, clock replacement or signal can tell the child to stop here.
        self.assertEqual(child.wait(timeout=remaining + 6), 0)
        self.assertGreaterEqual(time.time(), running["permit_until"])
        self.assertLess(time.time(), running["deadline"])
        run = Run(self.paths[2] / self.job["run_ref"] / "trainer")
        self.assertEqual(run.control("status")["status"], "stopped")
        actual = self.wait_for(self.host(), "stopped", 2)
        self.assertEqual(actual["trainer_id"], running["trainer_id"])
        self.assertEqual(len(self.arguments), 1)
        self.assertFalse((run.directory.parent / "candidate").exists())

    def test_ambiguous_spawn_before_child_journal_preserves_one_claim(self):
        def lost_response(_args):
            raise OSError("generated ambiguous spawn")

        self.host(spawn=lost_response).tick()
        held = self.wait_for(self.host(), "held")
        self.assertGreaterEqual(held["launched"], 0)
        self.assertFalse((self.paths[2] / self.job["run_ref"] / "trainer/state.json").exists())
        self.assertEqual(self.arguments, [])


if __name__ == "__main__":
    with patch.object(eve_sft, "train", generated_steps):
        eve_sft.main()
