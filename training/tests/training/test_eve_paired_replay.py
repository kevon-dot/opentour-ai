"""Generated adapter bytes and an instrumented model verify the installed replay boundary."""

import argparse
import json
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from opentour_training.training import eve_sft
from opentour_training.training.eve_host import candidate_receipt
from opentour_training.training.eve_run import ADAPTER_FILES, file_hashes


class PairedReplayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.adapter = self.root / "candidate"
        self.adapter.mkdir()
        for name in ADAPTER_FILES:
            (self.adapter / name).write_bytes(b"generated adapter")
        self.base_hashes = {"model.safetensors": "b" * 64}
        self.spec_digest = "a" * 64
        self.rows = [
            {"case_ref": text, "messages": [{"role": "user", "content": "Evidence for " + text}]}
            for text in ("case-a", "case-b")
        ]
        self.membership = {
            "case_refs": [r["case_ref"] for r in self.rows],
            "prompt_digests": [eve_sft.digest(r["messages"]) for r in self.rows],
            "family_refs": ["family-a", "family-b"],
        }
        self.manifest = {
            "schema": "opentour.training.eve-rehearsal.v1",
            "base_revision": eve_sft.BASE_REVISION,
            "base_files": self.base_hashes,
            "adapter_files": file_hashes(self.adapter, ADAPTER_FILES),
            "reservation_ref": "generated-reservation",
            "reservation_digest": self.spec_digest,
            "run_id": "generated-fit",
            "steps": 8,
            "protected_membership_digest": eve_sft.digest(self.membership),
        }
        (self.adapter / "manifest.json").write_text(json.dumps(self.manifest))
        self.job = {
            "reservation_ref": "generated-reservation",
            "spec_digest": self.spec_digest,
            "spec": {"model_revision": eve_sft.BASE_REVISION},
            "total_steps": 8,
        }
        self.state = {"run_id": "generated-fit", "completed_steps": 8}
        self.receipt = candidate_receipt(self.adapter, self.job, self.state)
        self.args = argparse.Namespace(
            adapter=self.adapter,
            inputs=self.root / "inputs",
            output=self.root / "private-output",
            protected_membership=self.root / "membership",
            candidate_manifest_sha256=self.receipt,
            model_dir=self.root / "model",
            max_new_tokens=4,
        )
        self.args.inputs.write_text(json.dumps(self.rows))
        self.args.protected_membership.write_text(json.dumps(self.membership))

    def test_all_arms_use_same_questions_and_repair_with_pinned_candidate(self):
        with ExitStack() as mocks:

            def mock(name, **kw):
                return mocks.enter_context(patch.object(eve_sft, name, **kw))

            mock("verify_base", return_value=self.base_hashes)
            torch = MagicMock()
            torch.inference_mode.side_effect = nullcontext
            torch.tensor.side_effect = lambda value, **_kw: value
            mock("runtime", return_value=torch)
            stub = MagicMock()
            active = [True]

            class Disable:
                def __enter__(self):
                    active[0] = False

                def __exit__(self, *args):
                    active[0] = True

            stub.disable_adapter.side_effect = Disable
            peft = SimpleNamespace(PeftModel=MagicMock())
            peft.PeftModel.from_pretrained.return_value = stub
            mocks.enter_context(patch.object(eve_sft.importlib, "import_module", return_value=peft))
            mock("load_model", return_value=(object(), object()))
            mock("encode", side_effect=lambda _t, rows, **_kw: [r["content"] for r in rows])
            calls = []

            def generation(_model, _tokenizer, ids, length):
                calls.append((active[0], ids[0], length))
                return "generated text"

            mock("generate", side_effect=generation)
            eve_sft.replay(self.args)
        packet = json.loads(self.args.output.read_text())
        self.assertEqual(self.receipt, packet["candidate_manifest_sha256"])
        self.assertEqual(packet["reservation_digest"], self.spec_digest)
        for i, row in enumerate(self.rows):
            baseline, simple, tuned = calls[3 * i : 3 * i + 3]
            self.assertEqual([baseline[0], simple[0], tuned[0]], [False, False, True])
            self.assertEqual(baseline[1][-1], row["messages"][-1]["content"])
            self.assertEqual(simple[1], [eve_sft.GROUNDING_REPAIR, baseline[1][-1]])
            self.assertEqual(simple[1:], tuned[1:])
            self.assertEqual(
                set(packet["predictions"][i]),
                {"case_ref", "baseline", "simple_repair", "candidate"},
            )
        self.assertEqual(self.args.output.stat().st_mode & 0o077, 0)

    def test_refuses_wrong_job_manifest_adapter_and_protected_prompts_before_model_load(self):
        with self.assertRaisesRegex(ValueError, "lineage_mismatch"):
            candidate_receipt(self.adapter, self.job | {"spec_digest": "f" * 64}, self.state)
        victim = self.adapter / ADAPTER_FILES[-1]
        victim.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "lineage_mismatch"):
            candidate_receipt(self.adapter, self.job, self.state)
        with patch.object(eve_sft, "verify_base", return_value=self.base_hashes):
            with self.assertRaisesRegex(ValueError, "adapter_digest"):
                eve_sft.replay(self.args)
        victim.write_bytes(b"generated adapter")
        self.args.candidate_manifest_sha256 = "0" * 64
        with self.assertRaisesRegex(ValueError, "digest_mismatch"):
            eve_sft.replay(self.args)
        self.args.candidate_manifest_sha256 = self.receipt
        self.args.protected_membership.write_text(json.dumps(self.membership | {"family_refs": []}))
        with self.assertRaisesRegex(ValueError, "wrong_eve_protected_membership"):
            eve_sft.replay(self.args)
        self.args.protected_membership.write_text(json.dumps(self.membership))
        self.args.inputs.write_text(json.dumps(self.rows[:1]))
        with self.assertRaisesRegex(ValueError, "wrong_eve_protected_prompts"):
            eve_sft.replay(self.args)
        self.rows[0]["messages"], self.rows[1]["messages"] = (
            self.rows[1]["messages"],
            self.rows[0]["messages"],
        )
        self.args.inputs.write_text(json.dumps(self.rows))
        with self.assertRaisesRegex(ValueError, "wrong_eve_protected_prompts"):
            eve_sft.replay(self.args)
        self.rows[0]["reference_answer"] = "protected"
        self.args.inputs.write_text(json.dumps(self.rows))
        with self.assertRaisesRegex(ValueError, "expected_unlabeled"):
            eve_sft.replay(self.args)
        self.assertFalse(self.args.output.exists())
