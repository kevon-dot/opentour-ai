from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from opentour_training.training import eve_capture_grammar as grammar

WIRE = '{"answer":"generated","citations":["unknown-1"],"abstained":false}'


class Tensor:
    def __init__(self, values):
        self.values = values
        self.shape = (1, len(values))

    def new_ones(self, shape):
        assert shape == self.shape
        return Tensor([1] * shape[1])

    def __getitem__(self, key):
        row, span = key
        assert row == 0
        return SimpleNamespace(tolist=lambda: self.values[span])


class Tokenizer:
    eos_token_id = 2
    all_special_ids = [2, 9]

    def __len__(self):
        return 131072

    def decode(self, tokens, **flags):
        assert tokens == [10, 11]
        assert flags == {"skip_special_tokens": False, "clean_up_tokenization_spaces": False}
        return self.raw

    raw = WIRE


class Model:
    def __init__(self):
        self.config = SimpleNamespace(vocab_size=131072, eos_token_id=2)
        self.generation_config = SimpleNamespace(eos_token_id=2)
        self.head = SimpleNamespace(weight=SimpleNamespace(shape=(131072, 1)))
        self.generation = []
        self.out = [10, 11, 2]

    def get_output_embeddings(self):
        return self.head

    def generate(self, ids, **flags):
        self.generation.append(flags)
        return Tensor(ids.values + self.out)


@pytest.fixture
def runtime(monkeypatch):
    compiled = object()
    processors = []
    compiles = []
    matched = []

    def tokenizer_info(tokenizer, *, vocab_size, stop_token_ids):
        assert isinstance(tokenizer, Tokenizer)
        assert (vocab_size, stop_token_ids) == (131072, [2])
        return tokenizer

    def compile_grammar(text):
        assert text.startswith("root ::=")
        compiles.append(text)
        return compiled

    def processor(grammar_argument):
        assert grammar_argument is compiled
        processors.append(result := object())
        return result

    class Matcher:
        def __init__(self, grammar_argument):
            assert grammar_argument is compiled
            self.seen = []
            matched.append(self.seen)

        def accept_token(self, token):
            self.seen.append(token)
            return token != 19

        def is_terminated(self):
            return self.seen == [10, 11, 2]

    monkeypatch.setitem(
        sys.modules,
        "xgrammar",
        SimpleNamespace(
            TokenizerInfo=SimpleNamespace(from_huggingface=tokenizer_info),
            GrammarCompiler=lambda info: SimpleNamespace(compile_grammar=compile_grammar),
            GrammarMatcher=Matcher,
        ),
    )
    monkeypatch.setitem(
        sys.modules, "xgrammar.contrib.hf", SimpleNamespace(LogitsProcessor=processor)
    )
    monkeypatch.setattr(grammar, "version", lambda name: "0.2.9")
    return SimpleNamespace(compiles=compiles, processors=processors, matched=matched)


def test_compiles_once_and_uses_fresh_greedy_matchers(runtime):
    model = Model()
    generate = grammar.compile_constrained_generator(model, Tokenizer())
    for _ in range(2):
        assert generate(Tensor([5, 6]), 128) == WIRE
    assert len(runtime.compiles) == 1
    assert len(set(runtime.processors)) == 2
    assert runtime.matched == [[10, 11, 2], [10, 11, 2]]
    for flags in model.generation:
        assert flags["do_sample"] is False
        assert flags["max_new_tokens"] == 128
        assert flags["eos_token_id"] == flags["pad_token_id"] == 2
        assert flags["forced_eos_token_id"] is None


def test_grammar_mask_uses_cpu_and_returns_scores_to_the_model_device(runtime, monkeypatch):
    class ScoreRow:
        def __init__(self, values, device):
            self.values = values
            self.device = device

        def cpu(self):
            return self.to("cpu")

        def to(self, device):
            return ScoreRow(self.values, device)

    def make_processor(compiled):
        def mask(token_ids, scores):
            assert token_ids.device == scores.device == "cpu"
            return ScoreRow([scores.values[0], float("-inf")], "cpu")

        return mask

    monkeypatch.setattr(sys.modules["xgrammar.contrib.hf"], "LogitsProcessor", make_processor)
    model = Model()
    generate = grammar.compile_constrained_generator(model, Tokenizer())
    assert generate(Tensor([5, 6]), 128) == WIRE

    (mask,) = model.generation[0]["logits_processor"]
    scores = ScoreRow([0.5, 1.0], "cuda:0")
    masked = mask(ScoreRow([5, 6], "cuda:0"), scores)
    assert masked.device == scores.device
    assert masked.values == [0.5, float("-inf")]
    assert scores.values == [0.5, 1.0]


@pytest.mark.parametrize(
    "output,limit", [([10, 11], 2), ([10, 9, 2], 128), ([2, 10, 11, 2], 128), ([10, 11, 2], 2)]
)
def test_refuses_missing_eos_special_tokens_or_over_budget(runtime, output, limit):
    model = Model()
    model.out = output
    generate = grammar.compile_constrained_generator(model, Tokenizer())
    with pytest.raises(ValueError, match="capture_grammar_eos_required"):
        generate(Tensor([5, 6]), limit)
    assert not runtime.matched


@pytest.mark.parametrize("output", [[19, 11, 2], [10, 2]])
def test_refuses_illegal_or_unfinished_match(runtime, output):
    model = Model()
    model.out = output
    generate = grammar.compile_constrained_generator(model, Tokenizer())
    with pytest.raises(ValueError, match="capture_grammar_match_failed"):
        generate(Tensor([5, 6]), 128)


def test_requires_native_raw_parse_even_after_ended_match(runtime):
    tokenizer = Tokenizer()
    tokenizer.raw = "not a JSON answer"
    generate = grammar.compile_constrained_generator(Model(), tokenizer)
    with pytest.raises(ValueError, match="capture_output_malformed"):
        generate(Tensor([5, 6]), 128)


@pytest.mark.parametrize("source", ["model", "head", "tokenizer", "generation"])
def test_refuses_changed_vocabulary_or_stop_token(runtime, source):
    model, tokenizer = Model(), Tokenizer()
    if source == "model":
        model.config.vocab_size = 131071
    elif source == "head":
        model.head.weight.shape = (131071, 1)
    elif source == "tokenizer":
        tokenizer.eos_token_id = 99
    else:
        model.generation_config.eos_token_id = [2, 9]
    with pytest.raises(ValueError, match="capture_grammar_tokenizer_or_head_changed"):
        grammar.compile_constrained_generator(model, tokenizer)
    assert not runtime.compiles


def test_refuses_changed_grammar_or_decoder(runtime, monkeypatch):
    actual = grammar.CAPTURE_GRAMMAR_SHA256
    monkeypatch.setattr(grammar, "CAPTURE_GRAMMAR_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="capture_grammar_digest_changed"):
        grammar.compile_constrained_generator(Model(), Tokenizer())
    monkeypatch.setattr(grammar, "CAPTURE_GRAMMAR_SHA256", actual)
    monkeypatch.setattr(grammar, "version", lambda name: "different")
    with pytest.raises(ValueError, match="capture_decoder_version_changed"):
        grammar.compile_constrained_generator(Model(), Tokenizer())
    assert not runtime.compiles
