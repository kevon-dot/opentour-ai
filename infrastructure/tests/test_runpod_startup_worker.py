"""Generated coverage of the exact queue entry point and fail-closed boot."""

import dataclasses
import unittest
from unittest.mock import Mock

from infrastructure.runpod_startup_client import Decision, Lease, Receipt
from infrastructure.runpod_startup_worker import (
    Binding, StartupWorker, startup_input, startup_request_digest,
)


class StartupWorkerTests(unittest.TestCase):
    def setUp(self):
        self.attempt = "c75ef364-81ae-4e79-b236-f24f66345f20"
        self.now = 100
        self.binding = Binding(
            self.attempt, "fixture-endpoint", "fixture-worker", startup_request_digest(self.attempt),
        )
        self.oracle = Mock()
        self.oracle.enroll.side_effect = lambda identity: Lease(
            identity, self.binding.endpoint_id, self.binding.worker_id,
            self.binding.request_sha256, "a" * 64, 95, 425, 6695,
        )
        self.oracle.submit_proof.side_effect = lambda lease, probe: Receipt(
            lease, probe, "b" * 64, self.now,
        )
        self.oracle.heartbeat.side_effect = lambda receipt: Decision(
            receipt.lease.identity, receipt.proof_sha256, "stop", self.now + 1,
        )
        self.launch = Mock(return_value={"generated_control": True})
        self.worker = StartupWorker(
            self.binding, self.oracle, self.launch, "c" * 64, clock=lambda: self.now,
            sleep=Mock(),
        )
        self.job = {"id": "fixture-job", "input": startup_input(self.attempt)}

    def test_observed_proof_is_bound_to_the_one_execution(self):
        self.assertEqual(self.worker(self.job), {"state": "held", "reason": "oracle_stop"})
        identity = self.oracle.enroll.call_args.args[0]
        self.launch.assert_called_once_with(self.attempt, identity.execution_id, 425)
        lease, probe = self.oracle.submit_proof.call_args.args
        self.assertEqual(lease.identity, identity)
        self.assertEqual(probe.execution_id, identity.execution_id)
        self.assertEqual(probe.helper_sha256, "c" * 64)
        self.assertEqual(probe.observations, {"generated_control": True})
        self.assertEqual(self.worker(self.job)["reason"], "startup_already_consumed")
        self.oracle.enroll.assert_called_once()

    def test_payload_must_match_exact_generated_input(self):
        job = {**self.job, "input": {**self.job["input"], "model": "substitution"}}
        self.assertEqual(self.worker(job)["reason"], "generated_startup_input_required")
        self.oracle.enroll.assert_not_called()
        self.launch.assert_not_called()

    def test_mismatched_worker_cannot_launch(self):
        lease = self.oracle.enroll.side_effect
        self.oracle.enroll.side_effect = lambda identity: dataclasses.replace(
            lease(identity), worker_id="foreign-worker",
        )
        self.assertEqual(self.worker(self.job)["reason"], "startup_lease_unverified")
        self.launch.assert_not_called()

    def test_late_startup_cannot_submit_proof(self):
        def launch(*_):
            self.now = 425
            return {"generated_control": True}

        self.launch.side_effect = launch
        self.assertEqual(self.worker(self.job)["reason"], "startup_probe_unverified")
        self.oracle.submit_proof.assert_not_called()

    def test_the_startup_channel_cannot_accept_unknown_commands(self):
        self.oracle.heartbeat.side_effect = lambda receipt: Decision(
            receipt.lease.identity, receipt.proof_sha256, "train", self.now + 1,
        )
        self.assertEqual(self.worker(self.job)["reason"], "startup_heartbeat_unverified")

    def test_failures_are_safe_to_report_to_the_provider(self):
        self.oracle.enroll.side_effect = RuntimeError("sensitive string must never appear")
        self.assertEqual(self.worker(self.job), {
            "state": "held", "reason": "startup_boundary_unavailable",
        })

    def test_retry_reuses_original_execution_and_only_reads(self):
        enroll = self.oracle.enroll.side_effect
        self.oracle.enroll.side_effect = lambda identity: (
            None if self.oracle.enroll.call_count == 1 else enroll(identity)
        )
        heartbeat = self.oracle.heartbeat.side_effect
        self.oracle.heartbeat.side_effect = lambda receipt: (
            None if self.oracle.heartbeat.call_count == 1 else heartbeat(receipt)
        )
        self.assertEqual(self.worker(self.job)["reason"], "oracle_stop")
        self.assertEqual(self.oracle.enroll.call_count, 2)
        self.assertEqual(self.oracle.enroll.call_args_list[0], self.oracle.enroll.call_args_list[1])
        self.assertEqual(self.oracle.heartbeat.call_count, 2)
        self.oracle.submit_proof.assert_called_once()
        self.launch.assert_called_once()

    def test_unavailable_proof_is_not_retried(self):
        self.oracle.submit_proof.side_effect = None
        self.oracle.submit_proof.return_value = None
        self.assertEqual(self.worker(self.job)["reason"], "startup_receipt_unverified")
        self.oracle.submit_proof.assert_called_once()
        self.oracle.heartbeat.assert_not_called()


if __name__ == "__main__":
    unittest.main()
