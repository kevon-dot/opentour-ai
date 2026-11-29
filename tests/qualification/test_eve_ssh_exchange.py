"""Qualification only: pinned loopback SSH and a one-record permit for the offline trainer."""

import errno
import json
import os
import shlex
import pwd
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root / "training/src"), str(root / "services/cell-runtime/src"),
                    str(Path(__file__).resolve().parent)]

from eve_exchange_projection_fixture import FIELDS, install, project
from opentour_cell.pilot.eve_exchange import Exchange
from opentour_training.training.eve_run import Run


def frame(row):
    return {name: row[name] for name in FIELDS}


def boundary(directory, binding):
    state = {
        "settings": {"deadline": binding["deadline"], "worker_permit": {
            "database": str(directory / "permit.db"),
            "reservation_ref": binding["reservation_ref"], "spec_digest": binding["spec_digest"],
        }},
        "completed_steps": 1, "status": "running", "peak_gpu_bytes": 0,
    }
    Run(directory).boundary(state, 2, lambda: 1, 0, lambda: {"generated": True})
    return state["status"]


class PeerQualification(unittest.TestCase):
    def setUp(self):
        # sshd StrictModes checks the real user's home and parent directories.
        scratch = tempfile.TemporaryDirectory(prefix=".generated-eve-peer-", dir=Path.home())
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.host = self.root / "host"
        self.host.mkdir(mode=0o700)
        self.exchange = Exchange(self.root / "controller")
        self.ref = "generated-ssh-reservation"

    def admit(self, *, backdate=0):
        now = time.time()
        spec = {"reviewer": "generated-reviewer", "reservation_ref": self.ref,
                "starts_at": int(now) - 60, "deadline": int(now) + 180, "steps": 8}
        with patch("time.time", return_value=now - backdate):
            row = self.exchange.admit(self.ref, spec, actor=spec["reviewer"], decision_key="click")
        self.exchange.observe(row, "running", step=1, trainer_id="generated")
        row = self.exchange.get(self.ref)
        install(self.host, row)
        return row

    def test_native_boundary_fences_expired_projection_after_disconnect(self):
        row = self.admit(backdate=28)
        live = frame(row)
        self.assertEqual(project(self.host, live)["state"], "running")
        self.assertEqual(boundary(self.host, row), "running")
        time.sleep(max(0, row["permit_until"] - time.time()) + 0.03)
        self.assertEqual(boundary(self.host, row), "stopped")
        with self.assertRaisesRegex(ValueError, "expired_projection"):
            project(self.host, dict(live, permit_until=time.time() + 15))
        with sqlite3.connect((self.host / "permit.db").as_uri() + "?mode=ro", uri=True) as db:
            self.assertEqual(db.execute("SELECT name,type FROM sqlite_master ORDER BY name").fetchall(),
                             [("eve_jobs", "view"), ("permission", "table")])

    def start_ssh(self, *, force_argv=None, readonly=None):
        keys = self.root / "keys"
        keys.mkdir(mode=0o700)
        for name in ("host", "controller", "other"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", keys / name],
                           check=True, timeout=5)
        (keys / "authorized").write_text("restrict " + (keys / "controller.pub").read_text())
        (keys / "authorized").chmod(0o600)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        for name in ("host", "other"):
            (keys / (name + ".known")).write_text(
                f"[127.0.0.1]:{port} " + (keys / (name + ".pub")).read_text()
            )
        user = pwd.getpwuid(os.getuid()).pw_name
        receiver = Path(__file__).with_name("eve_exchange_projection_fixture.py").resolve()
        force = shlex.join(force_argv or [sys.executable, "-I", "-B", str(receiver), str(self.host)])
        config = keys / "sshd.config"
        config.write_text("\n".join([
            "ListenAddress 127.0.0.1", f"Port {port}", f"HostKey {keys}/host",
            f"PidFile {keys}/sshd.pid", f"AuthorizedKeysFile {keys}/authorized", f"AllowUsers {user}",
            "UsePAM yes", "AuthenticationMethods publickey", "PasswordAuthentication no",
            "KbdInteractiveAuthentication no", "DisableForwarding yes", "PermitTTY no",
            "PermitUserEnvironment no", "StrictModes yes", f"ForceCommand {force}", "",
        ]))
        sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
        subprocess.run([*sudo, "mkdir", "-p", "/run/sshd"], check=True, timeout=5)
        daemon_argv = ["/usr/sbin/sshd", "-D", "-e", "-f", str(config)]
        if readonly is not None:
            # The generated server and its unprivileged authenticated sessions inherit
            # the private read-only mount while the test process retains its own view.
            mount_then_serve = """
import os, subprocess, sys
directory, *daemon = sys.argv[1:]
subprocess.run(["mount", "--bind", directory, directory], check=True)
subprocess.run(["mount", "-o", "remount,bind,ro", directory], check=True)
os.execv(daemon[0], daemon)
"""
            daemon_argv = ["unshare", "--mount", "--propagation", "private", "--", sys.executable,
                           "-I", "-B", "-c", mount_then_serve, str(readonly), *daemon_argv]
        daemon = subprocess.Popen([*sudo, *daemon_argv],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop():
            pidfile = keys / "sshd.pid"
            if pidfile.exists():
                pid = int(pidfile.read_text())
                subprocess.run([*sudo, "kill", "-TERM", str(pid)], check=False, timeout=5)
            daemon.wait(timeout=5)

        self.addCleanup(stop)
        for _ in range(100):
            if daemon.poll() is not None:
                self.fail("isolated sshd exited before readiness")
            if (keys / "sshd.pid").exists():
                break
            time.sleep(0.02)
        self.assertTrue((keys / "sshd.pid").exists())

        def send(message, identity="controller", pinned="host", command="project-lease"):
            return subprocess.run([
                "ssh", "-F", "/dev/null", "-T", "-p", str(port), "-l", user,
                "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oIdentityAgent=none",
                "-oClearAllForwardings=yes", "-oGlobalKnownHostsFile=/dev/null",
                "-oStrictHostKeyChecking=yes", "-oConnectTimeout=3",
                "-oUserKnownHostsFile=" + str(keys / (pinned + ".known")),
                "-i", keys / identity, "127.0.0.1", command,
            ], input=json.dumps(message), capture_output=True, text=True, timeout=6)

        return send

    @unittest.skipUnless(sys.platform == "linux", "requires disposable Linux SSH and namespaces")
    def test_authenticated_projection_reconnect_and_optimizer_control(self):
        send = self.start_ssh()
        row = self.admit()
        live = frame(row)
        for options in ({"pinned": "other"}, {"identity": "other"}, {"command": "other"}):
            self.assertNotEqual(send(live, **options).returncode, 0)
        self.assertEqual(boundary(self.host, row), "stopped")
        for change in ({"spec_digest": "other"}, {"run_ref": "other"}, {"deadline": 1},
                       {"permit_until": time.time() + 90}, {"version": True}):
            self.assertNotEqual(send(dict(live, **change)).returncode, 0)
        for _ in range(2):
            result = send(live)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"state": "running", "version": row["version"]})

        # The child receives only locally read-only permission. The key directory and
        # controller journal are concealed by private mounts and the child has no NIC.
        self.assertEqual(self.offline_boundary(row), "running")
        pause = self.exchange.control(self.ref, "pause", row["revision"], "pause")
        self.assertEqual(send(frame(pause)).returncode, 0)
        self.assertEqual(self.offline_boundary(row), "paused")
        self.assertNotEqual(send(live).returncode, 0)
        self.exchange.observe(pause, "paused", step=2, checkpoint=2)
        paused = self.exchange.get(self.ref)
        resume = self.exchange.control(self.ref, "resume", paused["revision"], "resume")
        self.assertEqual(send(frame(resume)).returncode, 0)
        self.assertEqual(self.offline_boundary(row), "running")
        stop = self.exchange.control(self.ref, "stop", resume["revision"], "stop")
        self.assertEqual(send(frame(stop)).returncode, 0)
        self.assertEqual(self.offline_boundary(row), "stopped")
        self.assertNotEqual(send(frame(resume)).returncode, 0)
        self.assertNotEqual(send(dict(live, version=stop["version"] + 1)).returncode, 0)

    @unittest.skipUnless(sys.platform == "linux", "requires disposable Linux SSH and mounts")
    def test_production_candidate_readback_over_pinned_ssh(self):
        from test_eve_candidate_exchange_receipt import CandidateReadback, REPO

        candidate = CandidateReadback()
        self.addCleanup(candidate.doCleanups)
        candidate.setUp()
        # The selected installed trainer packages are supplied by this exact
        # source checkout in CI. Nothing in the requested SSH command controls argv.
        invoke = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
                  "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')")
        argv = [sys.executable, "-I", "-B", "-c", invoke, str(REPO / "training/src"),
                *candidate.argv[2:]]
        send = self.start_ssh(force_argv=argv, readonly=candidate.work)
        request = {"work": "/ignored", "trainer_id": "ignored"}
        expected = candidate.read()
        self.assertEqual(expected.returncode, 0, expected.stderr)
        for _ in range(2):
            result = send(request, command="candidate-receipt")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), json.loads(expected.stdout))
        self.assertNotEqual(send(request, command="candidate-receipt extra").returncode, 0)
        self.assertNotEqual(send(request, identity="other", command="candidate-receipt").returncode, 0)
        self.assertNotEqual(send(request, pinned="other", command="candidate-receipt").returncode, 0)
        candidate.manifest.write_text("{}")
        result = send(request, command="candidate-receipt")
        self.assertEqual((result.returncode, result.stdout), (1, ""))

    def offline_boundary(self, row):
        sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
        # These directories exist only inside the generated qualification scratch area.
        setup = """
import os, subprocess, sys
root, uid, gid, test, settings = sys.argv[1:]
for name in ("keys", "controller"):
    subprocess.run(["mount", "-t", "tmpfs", "-o", "ro", "tmpfs", root+"/"+name], check=True)
host=root+"/host"
subprocess.run(["mount", "--bind", host, host], check=True)
subprocess.run(["mount", "-o", "remount,bind,ro", host], check=True)
os.execv("/usr/bin/setpriv", ["setpriv", "--reuid", uid, "--regid", gid,
         "--clear-groups", "--no-new-privs", "--bounding-set=-all", sys.executable,
         "-I", "-B", test, root, settings])
"""
        run = subprocess.run(
            [*sudo, "unshare", "--mount", "--net", "--propagation", "private", "--",
             sys.executable, "-I", "-B", "-c", setup, str(self.root), str(os.getuid()),
             str(os.getgid()), str(Path(__file__).resolve()), json.dumps(frame(row))],
            capture_output=True, text=True, timeout=6, check=True,
        )
        return run.stdout.strip()


if __name__ == "__main__":
    root, settings = Path(sys.argv[1]), json.loads(sys.argv[2])
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    assert not any((root / "keys").iterdir()) and not any((root / "controller").iterdir())
    try:
        with (root / "host" / "permit.db").open("r+b"):
            raise AssertionError("trainer could write its permit")
    except OSError as error:
        assert error.errno == errno.EROFS
    print(boundary(root / "host", settings))
