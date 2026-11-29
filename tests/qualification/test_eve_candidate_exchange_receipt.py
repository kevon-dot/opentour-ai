"""Exercise the fixed runner command against actual native journal and candidate formats."""

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from opentour_cell.pilot.eve_exchange import digest, run_ref
from opentour_training.training.eve_run import ADAPTER_FILES, Run, file_hashes
from opentour_training.training.eve_sft import BASE_REVISION

REPO = Path(__file__).resolve().parents[2]
COMMAND = REPO / "training/profiles/prepare_eve_candidate_receipt.py"


class CandidateReadback(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.reservation = "fitexec-" + "a" * 40
        spec = {"reservation_ref": self.reservation, "steps": 8, "deadline": 1_800_000_000}
        self.digest = digest(spec)
        self.root = self.work / run_ref(self.reservation, spec)
        self.root.mkdir(mode=0o700)
        self.candidate = self.root / "candidate"
        trainer = self.root / "trainer"
        trainer.mkdir(mode=0o700)
        self.run = Run(trainer)
        with self.run.worker() as acquired:
            self.assertTrue(acquired)
            self.assertTrue(
                self.run.start(
                    {
                        "output": str(self.candidate),
                        "steps": 8,
                        "deadline": spec["deadline"],
                        "worker_permit": {
                            "reservation_ref": self.reservation,
                            "spec_digest": self.digest,
                            "database": str(self.root / "unavailable-on-receipt-side"),
                        },
                    }
                )
            )
            with self.run.edit() as state:
                self.trainer = state["run_id"]
                state.update(status="completed", completed_steps=8)
        self.candidate.mkdir(mode=0o700)
        for name in ADAPTER_FILES:
            (self.candidate / name).write_bytes(("generated " + name).encode())
        self.manifest = self.candidate / "manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "schema": "opentour.training.eve-rehearsal.v1",
                    "base_revision": BASE_REVISION,
                    "reservation_ref": self.reservation,
                    "reservation_digest": self.digest,
                    "run_id": self.trainer,
                    "steps": 8,
                    "adapter_files": file_hashes(self.candidate, ADAPTER_FILES),
                }
            )
        )
        self.argv = [
            sys.executable,
            "-B",
            str(COMMAND),
            "--work",
            str(self.work),
            "--reservation-ref",
            self.reservation,
            "--spec-digest",
            self.digest,
            "--trainer-id",
            self.trainer,
            "--steps",
            "8",
            "--deadline",
            str(spec["deadline"]),
        ]

    def read(self, verb="candidate-receipt", change=None, *, simulate_readonly=True):
        args = self.argv.copy()
        if change:
            flag, value = change
            args[args.index(flag) + 1] = value
        if simulate_readonly:
            # Portable generated tests simulate the mount flag, preserving all native
            # open/ownership/hash/lock behavior. The Linux test below mounts the real files.
            wrapper = """
import os, runpy, sys
from types import SimpleNamespace
from unittest.mock import patch
sys.argv = sys.argv[1:]
with patch("os.statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)), \
     patch("os.fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
    runpy.run_path(sys.argv[0], run_name="__main__")
"""
            args = [*args[:2], "-c", wrapper, *args[2:]]
        return subprocess.run(
            args,
            env={
                "SSH_ORIGINAL_COMMAND": verb,
                "PATH": os.defpath,
                "PYTHONPATH": str(REPO / "training/src")
                + os.pathsep
                + str(REPO / "services/cell-runtime/src"),
            },
            input=b"",
            capture_output=True,
            timeout=5,
        )

    def assert_held(self, *args, **kwargs):
        actual = self.read(*args, **kwargs)
        self.assertEqual(actual.returncode, 1, actual.stderr)
        self.assertEqual(actual.stdout, b"")
        self.assertEqual(actual.stderr, b"")

    def test_duplicate_reads_only_emit_native_digest_and_leave_files_unmodified(self):
        def snapshot():
            return {
                path.relative_to(self.work): (
                    stat.S_IMODE(path.stat().st_mode),
                    path.stat().st_mtime_ns,
                    hashlib.sha256(path.read_bytes()).digest(),
                )
                for path in self.work.rglob("*")
                if path.is_file()
            }

        initial = snapshot()
        expected = {
            "candidate_manifest_sha256": hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        }
        for _ in range(2):
            result = self.read()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(snapshot(), initial)

    def test_binding_cannot_be_changed_by_peer(self):
        for verb in ("", "fit", "candidate-receipt extra"):
            self.assert_held(verb)
        for change in (
            ("--reservation-ref", "another"),
            ("--spec-digest", "0" * 64),
            ("--trainer-id", "0" * 32),
            ("--steps", "9"),
            ("--deadline", "1"),
        ):
            self.assert_held(change=change)
        with self.run.edit() as state:
            state["settings"]["worker_permit"]["spec_digest"] = "0" * 64
        self.assert_held()

    def test_incomplete_busy_or_missing_state_never_publishes(self):
        for name in ("worker.lock", "state.lock"):
            with (self.run.directory / name).open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assert_held()
        with self.run.edit() as state:
            state["status"] = "paused"
        self.assert_held()
        (self.run.directory / "worker.lock").unlink()
        self.assert_held()
        self.assertFalse((self.run.directory / "worker.lock").exists())

    def test_changed_candidate_and_filesystem_aliases_are_refused(self):
        adapter = self.candidate / ADAPTER_FILES[1]
        original = adapter.read_bytes()
        adapter.write_bytes(b"changed")
        self.assert_held()
        adapter.write_bytes(original)
        alias = self.work / "other-file"
        os.link(adapter, alias)
        self.assert_held()
        alias.unlink()
        adapter.rename(alias)
        adapter.symlink_to(alias)
        self.assert_held()

    def test_unqualified_writable_mount_is_refused(self):
        self.assertFalse(os.statvfs(self.work).f_flag & os.ST_RDONLY)
        self.assert_held(simulate_readonly=False)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux bind mount namespaces")
    def test_real_readonly_mount_and_nested_writable_file(self):
        sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
        alias = tempfile.TemporaryDirectory()
        self.addCleanup(alias.cleanup)
        # A separate writable source file emulates a per-file mount nested below
        # an otherwise read-only private work tree. Its bytes match the real adapter.
        source = Path(alias.name) / "adapter"
        target = self.candidate / ADAPTER_FILES[1]
        source.write_bytes(target.read_bytes())
        env = {
            "PATH": "/usr/sbin:/usr/bin:/bin",
            "SSH_ORIGINAL_COMMAND": "candidate-receipt",
            "PYTHONPATH": str(REPO / "training/src")
            + os.pathsep
            + str(REPO / "services/cell-runtime/src"),
        }
        setup = """
import json, os, subprocess, sys
work, source, target, uid, gid, env, *command = sys.argv[1:]
def mount(*args):
    subprocess.run(["mount", *args], check=True)
def read():
    child = subprocess.run(["setpriv", "--reuid", uid, "--regid", gid, "--clear-groups",
                            "--no-new-privs", "--bounding-set=-all", *command],
                           capture_output=True, env=json.loads(env), timeout=6)
    return [child.returncode, child.stdout.decode()]
mount("--bind", work, work)
mount("-o", "remount,bind,ro", work)
first = read()
mount("--bind", source, target)
second = read()
print(json.dumps([first, second]))
"""
        actual = subprocess.run(
            [
                *sudo,
                "unshare",
                "--mount",
                "--propagation",
                "private",
                "--",
                sys.executable,
                "-I",
                "-B",
                "-c",
                setup,
                str(self.work),
                str(source),
                str(target),
                str(os.getuid()),
                str(os.getgid()),
                json.dumps(env),
                *self.argv,
            ],
            capture_output=True,
            text=True,
            timeout=12,
        )
        self.assertEqual(actual.returncode, 0, actual.stderr)
        accepted, rejected = json.loads(actual.stdout)
        self.assertEqual(accepted[0], 0)
        self.assertEqual(
            json.loads(accepted[1]),
            {"candidate_manifest_sha256": hashlib.sha256(self.manifest.read_bytes()).hexdigest()},
        )
        self.assertEqual(rejected, [1, ""])

    def test_wrong_manifest_lineage_is_refused(self):
        document = json.loads(self.manifest.read_bytes())
        for key in ("base_revision", "reservation_ref", "run_id", "reservation_digest", "steps"):
            self.manifest.write_text(json.dumps({**document, key: "changed"}))
            self.assert_held()
