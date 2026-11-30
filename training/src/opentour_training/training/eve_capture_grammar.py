"""Offline grammar-constrained generation for the v3 EVE prefit capture."""

import hashlib
from collections.abc import Callable
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from typing import Any

from opentour_training.evaluation.eve_capture_contract import (
    CAPTURE_DECODER_VERSION,
    CAPTURE_GRAMMAR_SHA256,
    _need,
    parse_output,
)

VOCAB_SIZE = 131072
EOS = 2


def compile_constrained_generator(model: Any, tokenizer: Any) -> Callable[[Any, int], str]:
    """Compile once for the verified EVE tokenizer and the model's real output head."""
    head = model.get_output_embeddings()
    _need(
        head is not None
        and tokenizer.eos_token_id == EOS
        and model.config.eos_token_id in (EOS, [EOS])
        and model.generation_config.eos_token_id in (EOS, [EOS])
        and model.config.vocab_size == len(tokenizer) == head.weight.shape[0] == VOCAB_SIZE,
        "capture_grammar_tokenizer_or_head_changed",
    )

    grammar = Path(__file__).with_name("eve_capture.ebnf.txt").read_bytes()
    _need(
        hashlib.sha256(grammar).hexdigest() == CAPTURE_GRAMMAR_SHA256,
        "capture_grammar_digest_changed",
    )
    _need(version("xgrammar") == CAPTURE_DECODER_VERSION, "capture_decoder_version_changed")

    xgr = import_module("xgrammar")
    logits_processor = import_module("xgrammar.contrib.hf").LogitsProcessor

    info = xgr.TokenizerInfo.from_huggingface(
        tokenizer, vocab_size=VOCAB_SIZE, stop_token_ids=[EOS]
    )
    compiled = xgr.GrammarCompiler(info).compile_grammar(grammar.decode("ascii"))
    special = set(tokenizer.all_special_ids)

    def generate(input_ids: Any, max_new_tokens: int) -> str:
        _need(input_ids.shape[0] == 1, "capture_grammar_single_sequence_required")
        processor = logits_processor(compiled)

        def mask_on_cpu(token_ids: Any, scores: Any) -> Any:
            # The pinned XGrammar CUDA backend JITs with Triton. The isolated trainer
            # has no host compiler. Keep its grammar mask on CPU and return the logits
            # to the model's device without changing dtype or unmasked scores.
            return processor(token_ids.cpu(), scores.cpu()).to(scores.device)

        output = model.generate(
            input_ids,
            attention_mask=input_ids.new_ones(input_ids.shape),
            do_sample=False,
            num_beams=1,
            num_return_sequences=1,
            max_new_tokens=max_new_tokens,
            eos_token_id=EOS,
            pad_token_id=EOS,
            forced_eos_token_id=None,
            return_dict_in_generate=False,
            logits_processor=[mask_on_cpu],
        )
        _need(output.shape[0] == 1, "capture_grammar_single_sequence_required")
        continuation = output[0, input_ids.shape[1] :].tolist()
        _need(
            0 < len(continuation) <= max_new_tokens
            and continuation[-1] == EOS
            and special.isdisjoint(continuation[:-1])
            and EOS not in continuation[:-1],
            "capture_grammar_eos_required",
        )
        # HF's processor does not see the final EOS. Verify the actual token sequence
        # from scratch, including the sampled EOS, before trusting the decoded text.
        matcher = xgr.GrammarMatcher(compiled)
        _need(
            all(matcher.accept_token(token) for token in continuation) and matcher.is_terminated(),
            "capture_grammar_match_failed",
        )
        raw = tokenizer.decode(
            continuation[:-1], skip_special_tokens=False, clean_up_tokenization_spaces=False
        )
        if not isinstance(raw, str):
            raise ValueError("expected_decoded_text")
        parse_output(raw)
        return raw

    return generate
