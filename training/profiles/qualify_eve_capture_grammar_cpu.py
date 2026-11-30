"""CPU-only grammar proof with generated logits and an optional pinned EVE tokenizer."""

from __future__ import annotations

import argparse
import hashlib
import json
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import torch
from opentour_training.evaluation.eve_capture_contract import BASELINE, messages, parse_output
from opentour_training.training import eve_capture_grammar, eve_sft
from opentour_training.training.eve_model_pin import BASE_REVISION, COMPANION_SHA256
from tokenizers import Tokenizer, decoders, models, pre_tokenizers
from transformers import AutoConfig, AutoTokenizer, GenerationConfig, PreTrainedTokenizerFast

VOCAB_SIZE = 131_072
EOS = 2
FENCE = 3


def fixture_tokenizer() -> PreTrainedTokenizerFast:
    tokens = ["<pad>", "<unk>", "</s>", "```", *sorted(pre_tokenizers.ByteLevel.alphabet())]
    tokens.extend(f"unused-fixture-token-{i}" for i in range(VOCAB_SIZE - len(tokens)))
    backend = Tokenizer(
        models.BPE({token: i for i, token in enumerate(tokens)}, [], unk_token="<unk>")
    )
    backend.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    backend.decoder = decoders.ByteLevel()
    return PreTrainedTokenizerFast(
        tokenizer_object=backend, pad_token="<pad>", unk_token="<unk>", eos_token="</s>"
    )


class FixtureModel:
    """Supply deterministic scores on CPU, using the runtime's actual logits processors."""

    config = SimpleNamespace(vocab_size=VOCAB_SIZE, eos_token_id=EOS)
    generation_config = SimpleNamespace(eos_token_id=EOS)

    def __init__(self, tokenizer: PreTrainedTokenizerFast, fence: int = FENCE) -> None:
        self.tokenizer = tokenizer
        self.fence = fence
        self.target = ""

    def get_output_embeddings(self) -> SimpleNamespace:
        return SimpleNamespace(weight=SimpleNamespace(shape=(VOCAB_SIZE, 1)))

    def generate(self, input_ids, *, max_new_tokens, logits_processor, **_):
        result = input_ids
        target = self.tokenizer.encode(self.target, add_special_tokens=False)
        for step, wanted in enumerate([*target, EOS][:max_new_tokens]):
            scores = torch.full((1, VOCAB_SIZE), -torch.inf, dtype=torch.float32)
            scores[0, wanted] = 1
            scores[0, EOS] = 2  # Every incomplete prefix must reject this premature EOS.
            if step == 0:
                scores[0, self.fence] = 3  # The highest-scored first token is an illegal fence.
            for processor in logits_processor:
                scores = processor(result, scores)
            if not torch.isfinite(scores[0, wanted]) or scores.argmax(dim=-1).item() != wanted:
                raise AssertionError("grammar did not force the expected legal fixture token")
            result = torch.cat((result, torch.tensor([[wanted]], dtype=torch.long)), dim=1)
            if wanted == EOS:
                break
        return result


def verify_observations(model: FixtureModel, prompt) -> int:
    generate = eve_capture_grammar.compile_constrained_generator(model, model.tokenizer)
    observations = (
        {"answer": None, "citations": [], "abstained": True},
        {"answer": "42 quoted metres", "citations": ["passage-A1"], "abstained": False},
    )
    for observation in observations:
        model.target = json.dumps(observation, separators=(",", ":"))
        raw = generate(prompt, 128)
        if raw != model.target or parse_output(raw) != observation:
            raise AssertionError("grammar capture changed the raw generated response")

    try:
        generate(prompt, 1)
    except ValueError as error:
        if str(error) != "capture_grammar_eos_required":
            raise
    else:
        raise AssertionError("grammar capture accepted an incomplete generation")

    return len(observations)


def verify_pinned_eve(directory: Path) -> dict:
    if {path.name for path in directory.iterdir()} != set(COMPANION_SHA256):
        raise ValueError("expected only the five EVE companion files")
    for name, expected in COMPANION_SHA256.items():
        with (directory / name).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"EVE companion digest mismatch: {name}")

    tokenizer = AutoTokenizer.from_pretrained(
        directory, local_files_only=True, trust_remote_code=False
    )
    fence = tokenizer.encode("```", add_special_tokens=False)[0]
    if fence in tokenizer.all_special_ids:
        raise AssertionError("expected an ordinary token for the fixture fence")
    model = FixtureModel(tokenizer, fence)
    model.config = AutoConfig.from_pretrained(
        directory, local_files_only=True, trust_remote_code=False
    )
    model.generation_config = GenerationConfig.from_pretrained(directory, local_files_only=True)
    case = {
        "question": "What is recorded?",
        "passages": [{"id": "passage-A1", "text": "Generated sample."}],
    }
    ids = eve_sft.encode(tokenizer, messages(case, BASELINE), generation=True)
    if not ids:
        raise AssertionError("pinned EVE chat template returned an empty prompt")
    observations = verify_observations(model, torch.tensor([ids], dtype=torch.long))
    return {
        "base_revision": BASE_REVISION,
        "companions": COMPANION_SHA256,
        "observations": observations,
    }


def verify(tokenizer_dir: Path | None = None) -> dict:
    torch.set_num_threads(1)
    synthetic_observations = verify_observations(
        FixtureModel(fixture_tokenizer()), torch.tensor([[0]], dtype=torch.long)
    )
    grammar = Path(eve_capture_grammar.__file__).with_name("eve_capture.ebnf.txt")
    receipt = {
        "kind": "generated_cpu_component",
        "state": "passed",
        "grammar_sha256": hashlib.sha256(grammar.read_bytes()).hexdigest(),
        "versions": {
            name: version(name) for name in ("xgrammar", "apache-tvm-ffi", "transformers")
        },
        "observations": synthetic_observations,
        "premature_eos_and_fence": "masked",
        "incomplete_generation": "held",
        "gpu_qualification": "NOT_RUN",
        "product_acceptance": "NOT_RUN",
    }
    if tokenizer_dir is not None:
        receipt["pinned_eve_tokenizer"] = verify_pinned_eve(tokenizer_dir)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--tokenizer-dir", type=Path)
    args = parser.parse_args()
    wire = json.dumps(verify(args.tokenizer_dir), indent=2) + "\n"
    with args.receipt.open("x", encoding="utf-8") as receipt:
        receipt.write(wire)
    print(wire, end="")


if __name__ == "__main__":
    main()
