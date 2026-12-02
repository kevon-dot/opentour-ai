"""Generated launcher scope and GPU evidence checks. These fixtures use no provider."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from infrastructure import eve_runpod_launcher as launcher


GPU_ID = "GPU-ff5ee680-bdad-4439-af7e-957ca3047f73"
ATTEMPT = "40abfa2b-37cd-4a31-8fb0-838044438580"
EXECUTION = "c413aa0a-1b46-4247-80bd-ad00c6c58107"
NVML = f"{GPU_ID}, 0, NVIDIA A100-SXM4-80GB, 595.71.05"


class LauncherTests(unittest.TestCase):
    def test_exact_nvml_and_single_providers_assigned_gpu_devices(self):
        gpu = launcher.identify_gpu(NVML)
        self.assertEqual(gpu.uuid, GPU_ID.lower())
        self.assertEqual(gpu.minor, 0)
        generated_stats = [
            SimpleNamespace(st_mode=stat.S_IFCHR | 0o666, st_uid=0, st_rdev=os.makedev(major, minor))
            for major, minor in ((195, 0), (195, 255), (240, 0))
        ]
        with (
            patch.object(Path, "iterdir", return_value=iter([Path("/dev/nvidia0")])),
            patch.object(Path, "lstat", side_effect=generated_stats),
            patch.object(Path, "read_text", return_value="Character devices:\n240 nvidia-uvm\nBlock devices:"),
        ):
            self.assertEqual(launcher.checked_nodes(gpu), gpu.nodes)

    def test_extra_or_unmatched_gpu_devices_hold(self):
        gpu = launcher.identify_gpu(NVML)
        for devices in ([], [Path("/dev/nvidia1")], [Path("/dev/nvidia0"), Path("/dev/nvidia1")]):
            with self.subTest(devices=devices), patch.object(Path, "iterdir", return_value=iter(devices)):
                with self.assertRaisesRegex(RuntimeError, "one provider GPU"):
                    launcher.checked_nodes(gpu)

    def test_mismatched_driver_region_sku_or_multiple_nvml_devices_hold(self):
        for output in (
            NVML + "\n" + NVML,
            NVML.replace("A100-SXM4-80GB", "A100-80GB-PCIe"),
            NVML.replace("595.71.05", "580.65.05"),
            NVML.replace(", 0,", ", -1,"),
            NVML.replace(GPU_ID, "all"),
        ):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                launcher.identify_gpu(output)

    def test_distinct_generated_private_paths(self):
        with tempfile.TemporaryDirectory() as path, patch.object(os, "chown") as chown:
            base = Path(path)
            launcher.prepare_paths(base)
            self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o711)
            for literal in ("work", "exchange"):
                path = base / literal
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
                chown.assert_any_call(path, 10001, 10001)
            self.assertNotEqual((base / "work").stat().st_ino, (base / "exchange").stat().st_ino)
            for literal in ("model", "inputs"):
                path = base / literal / "generated-sentinel"
                self.assertEqual(path.read_bytes(), launcher.SENTINEL)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual((base / "exchange/generated-escape").resolve(),
                             (base / "outer-generated-credential").resolve())

    def test_only_exact_bounded_start_goes_to_gpu_inspection(self):
        with patch.object(launcher, "inspect_gpu") as inspect:
            now = int(time.time())
            for attempt, execution, deadline in (
                ("generated", EXECUTION, now + 30),
                (ATTEMPT, "generated", now + 30),
                (ATTEMPT, EXECUTION, now - 1),
                (ATTEMPT, EXECUTION, now + 331),
                (ATTEMPT, EXECUTION, True),
            ):
                self.assertIsNone(launcher.launch_generated(attempt, execution, deadline))
            inspect.assert_not_called()

    def test_namespace_filter_preserves_thread_clone_and_denies_namespace_or_metadata(self):
        policy = list(launcher.metadata_and_namespace_filter())

        def emulate(syscall, flags=0):
            pc, accumulator = 0, 0
            while True:
                operation = policy[pc]
                if operation.code == 0x06:
                    return operation.k
                if operation.code == 0x20:
                    accumulator = {0: syscall, 16: flags}[operation.k]
                    pc += 1
                else:
                    assert operation.code in (0x15, 0x45)
                    matches = accumulator == operation.k if operation.code == 0x15 else (
                        accumulator & operation.k
                    )
                    pc += 1 + (operation.jt if matches else operation.jf)

        self.assertEqual(emulate(56, 0x10000), 0x7FFF0000)  # CLONE_THREAD
        self.assertEqual(emulate(56, 0x40000000), 0x00050000 | launcher.errno.EACCES)
        self.assertEqual(emulate(435), 0x00050000 | launcher.errno.ENOSYS)
        self.assertEqual(emulate(90), 0x00050000 | launcher.errno.EACCES)
        self.assertEqual(emulate(16), 0x7FFF0000)  # ioctl is file-scoped by Landlock

    def test_generated_proof_and_outer_launch_are_exact_and_bounded(self):
        actual_lstat = Path.lstat
        gpu = launcher.identify_gpu(NVML)

        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp) / "runs"

            def root_stat(mounted):
                if mounted == run:
                    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o711, st_uid=0)
                return actual_lstat(mounted)

            result = launcher.proof(gpu, 7, 3)
            with (
                patch.object(launcher, "RUN_ROOT", run),
                patch.object(Path, "lstat", root_stat),
                patch.object(launcher, "prepare_paths"),
                patch.object(launcher, "inspect_gpu", return_value=gpu),
                patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(result).encode()))
                as child,
            ):
                deadline = int(time.time()) + 30
                self.assertEqual(
                    launcher.launch_generated(ATTEMPT, EXECUTION, deadline),
                    result | {"attempt_id": ATTEMPT, "execution_id": EXECUTION},
                )
                call = child.call_args
                self.assertEqual(call.args[0][1:3], ["-I", "-B"])
                self.assertEqual(call.args[0][4], "_setup")
                self.assertEqual(call.kwargs["env"], {
                    **launcher.ENVIRONMENT, launcher.ENVIRONMENT_TEST: "generated-only",
                })
                self.assertLessEqual(call.kwargs["timeout"], 30)
                child.return_value.stdout = json.dumps(result | {"gpu_nodes": ["nvidia9"]}).encode()
                self.assertIsNone(launcher.launch_generated(ATTEMPT, EXECUTION, deadline))
                child.side_effect = subprocess.TimeoutExpired(["generated"], 30)
                self.assertIsNone(launcher.launch_generated(ATTEMPT, EXECUTION, deadline))
            self.assertEqual(list(run.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
