"""Exercise the development capture entry points with generated authority and inference."""

from __future__ import annotations

import hashlib
import json
import sys
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest
from opentour_training.evaluation import eve_benchmark as eb
from opentour_training.evaluation import eve_capture_contract as contract
from opentour_training.evaluation import eve_scan_capture as assess
from opentour_training.training import eve_dev_capture as capture
from opentour_training.training import eve_model_pin as pin
from opentour_training.training import eve_sft as eve

SOURCE = "a" * 64
INTAKE = "b" * 64
MAXIMUM = 32


@pytest.fixture
def site(tmp_path, monkeypatch):
    current = {
        "tenant": "org",
        "engagement_id": "epoch",
        "workflow": "eo",
        "mandate_id": "mandate",
        "discovery_revision": "c" * 64,
        "authority_revision": "d" * 64,
        "binding": "generated-watch-binding",
    }
    watch = dict(
        state="watching",
        problem=None,
        source=SOURCE,
        generation=1,
        source_scope=current["discovery_revision"],
    )
    grant = dict(
        organization="org",
        engagement="epoch",
        workflow="eo",
        delegation={},
        permitted_features=["question", "evidence", "passage_id"],
    )
    rows = [
        dict(
            case_id=f"dev-{i}",
            group_id=f"family-{i}",
            features=dict(
                question=f"Question {i}?", evidence=f"Passage number {i}", passage_id=f"p{i}"
            ),
            reference="private-development-reference",
            customer_id="private-metadata",
        )
        for i in range(3)
    ]

    def auth(actor, *, write):
        if actor != "owner" or write:
            raise ValueError("unauthorized")
        return nullcontext(current)

    service = SimpleNamespace(
        directory=tmp_path,
        current=auth,
        read_db=lambda: nullcontext("scan-db"),
        existing_row=lambda db, binding: watch,
    )
    store = object()

    def marker(s, revision):
        assert store is s
        if revision != INTAKE:
            raise ValueError("unverified_marker")
        return {}, grant

    def delegated(mandate, run, *, actor):
        assert (mandate, run, actor) == ("mandate", "run", "delegate")
        return nullcontext({"source_revision": SOURCE})

    lr = SimpleNamespace(LocalLearningRunGrant=lambda _: SimpleNamespace(store=store))
    intake = SimpleNamespace(
        _verified_marker=marker,
        _delegated_run=lambda *_: (
            SimpleNamespace(guard_evaluation_source=delegated),
            {"run_id": "run", "delegate": "delegate"},
        ),
        development_rows=lambda s, revision: rows,
    )
    for name, module in (("learning_runs", lr), ("source_intake", intake)):
        monkeypatch.setitem(sys.modules, "opentour_cell.pilot." + name, module)
    typed = [
        eb.EveCase(
            r["case_id"], r["group_id"], r["features"]["question"], (r["features"]["passage_id"],)
        )
        for r in rows
    ]
    key = [eb.ReferenceJudgment(c.case_id, False, "yes", c.context_ids) for c in typed]
    arms = [
        eb.ArmConfig(a, capture.arm_change(a, MAXIMUM), eve.BASE_REVISION, SOURCE, "fixed")
        for a in (capture.BASELINE, capture.REPAIR)
    ]
    held = eb.EveCase("reserved", "reserved-family", "unseen-sentinel", ("reserved-passage",))
    manifest = eb.freeze_manifest(
        benchmark_id="generated-capture",
        evidence_tier="generated",
        development_cases=typed,
        development_key=key,
        heldout_cases=[held],
        heldout_key=[eb.ReferenceJudgment(held.case_id, False, "hidden-answer", held.context_ids)],
        heldout_exclusions=[],
        arms=arms,
        rubric_text="Generated citation rubric",
        rubric_version="r1",
        alpha=0.1,
        materiality_min_errors=2,
        min_recurring_families=2,
        adjudicator_kind="generated_fixture",
    )
    return SimpleNamespace(
        service=service,
        watch=watch,
        grant=grant,
        rows=rows,
        intake=intake,
        current=current,
        manifest=manifest,
        key=key,
    )


def request(site):
    return assess.prepare_current_scan(site.service, "owner", INTAKE, site.manifest, MAXIMUM)


def grade(site, receipt):
    return assess.assess_current_scan(
        site.service, "owner", INTAKE, site.manifest, site.key, MAXIMUM, receipt
    )


@pytest.fixture
def inference(monkeypatch):
    calls = []

    class Tensor:
        def __init__(self, values):
            self.values = values
            self.shape = (1, len(values))

        def new_ones(self, shape):
            return [1] * shape[1]

        def __getitem__(self, key):
            return self.values[key[1]]

    class Model:
        def eval(self):
            pass

        def get_input_embeddings(self):
            return SimpleNamespace(weight=SimpleNamespace(device="generated"))

        def generate(self, ids, **options):
            assert options == dict(
                attention_mask=[1] * len(ids.values),
                do_sample=False,
                max_new_tokens=MAXIMUM,
                pad_token_id=0,
            )
            messages = json.loads(bytes(ids.values))
            calls.append(messages)
            repair = eve.GROUNDING_REPAIR in messages[0]["content"]
            number = int(messages[1]["content"][-2])
            # One correction on arm two; two unsupported citations remain observable.
            cited = f"p{number}" if repair and number == 0 else "unknown"
            output = json.dumps(dict(answer="yes", abstained=False, citations=[cited])).encode()
            return Tensor(ids.values + list(output))

    tokenizer = SimpleNamespace(
        eos_token_id=0,
        apply_chat_template=lambda prompt, **kwargs: json.dumps(prompt),
        encode=lambda text, **kwargs: list(text.encode()),
        decode=lambda values, **kwargs: bytes(values).decode(),
    )
    runtime = SimpleNamespace(
        inference_mode=nullcontext, long=int, tensor=lambda values, **kwargs: Tensor(values[0])
    )
    # Use generated pins and a simulated read-only mount; real file hashing and generation calls.
    monkeypatch.setattr(capture, "_read_only", lambda _: True)
    model_sha = hashlib.sha256(_model_bytes("model.safetensors")).hexdigest()
    companion_hashes = {
        name: hashlib.sha256(_model_bytes(name)).hexdigest() for name in pin.COMPANION_SHA256
    }
    for module in (eve, pin):
        monkeypatch.setattr(module, "BASE_SHA256", model_sha)
        monkeypatch.setattr(module, "COMPANION_SHA256", companion_hashes)
    monkeypatch.setattr(eve, "runtime", lambda: runtime)
    monkeypatch.setattr(eve, "load_model", lambda *_: (Model(), tokenizer))
    monkeypatch.setattr(
        capture,
        "compile_constrained_generator",
        lambda model, tok: partial(eve.generate, model, tok),
    )
    return calls


def _model_bytes(name):
    if name == "config.json":
        return b'{"architectures":["MistralForCausalLM"]}'
    return ("generated test file " + name).encode()


def inputs(tmp_path, site):
    private = tmp_path.resolve() / "capture"
    private.mkdir(mode=0o700)
    source, output = private / "request", private / "outputs"
    data = assess.request_bytes(request(site))
    source.write_bytes(data)
    weights = private / "weights"
    weights.mkdir()
    for name in eve.MODEL_FILES:
        (weights / name).write_bytes(_model_bytes(name))
    return source, hashlib.sha256(data).hexdigest(), weights, output


def test_paired_cli_handoff_replay_and_private_scoring(
    tmp_path, site, inference, monkeypatch, capsys
):
    compile_generator = capture.compile_constrained_generator
    compiled = []

    def track_compile(model, tokenizer):
        compiled.append(True)
        return compile_generator(model, tokenizer)

    monkeypatch.setattr(capture, "compile_constrained_generator", track_compile)
    source, digest, weights, output = inputs(tmp_path, site)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "capture",
            "--request",
            str(source),
            "--request-sha256",
            digest,
            "--model-dir",
            str(weights),
            "--output",
            str(output),
        ],
    )
    assert capture.main() == 0
    progress = json.loads(capsys.readouterr().out)
    receipt = json.loads(output.read_bytes())
    assert progress == dict(state="captured", capture_digest=receipt["capture_digest"])
    assert output.stat().st_mode & 0o777 == 0o600
    assert len(inference) == 6
    assert compiled == [True]
    assert request(site)["version"] == receipt["version"] == contract.VERSION
    for base, repair in zip(inference[::2], inference[1::2], strict=True):
        assert base[1] == repair[1]
        assert (
            "Return bare JSON without Markdown, code fences, or surrounding prose."
            in base[0]["content"]
        )
        assert "as a quoted JSON string, even if it is a number" in base[0]["content"]
        assert repair[0]["content"] == base[0]["content"] + "\n" + eve.GROUNDING_REPAIR
    assert capture.main() == 0 and json.loads(capsys.readouterr().out) == progress
    assert len(inference) == 6
    assert compiled == [True]
    for token in (
        "private-development-reference",
        "private-metadata",
        "unseen-sentinel",
        "hidden-answer",
        "reserved-family",
    ):
        assert token not in source.read_text() + json.dumps(inference) + output.read_text()
    result = grade(site, receipt)
    assert result["evidence_tier"] == "generated" and result["material_recurring_residual"] is True
    assert [
        result[k]
        for k in (
            "verified",
            "baseline_serious",
            "repair_serious",
            "fixes",
            "regressions",
            "residual_family_count",
        )
    ] == [3, 3, 2, 1, 0, 2]
    assert "dev-0" not in json.dumps(result) and "Passage number" not in json.dumps(result)


@pytest.mark.parametrize(
    ("version", "baseline", "repair"),
    [
        (
            contract.LEGACY_VERSION,
            "f2334519f3acd10cca3336d5087ad084e354396cfe754facf51e5f11afcfda32",
            "9ce29b5dc1c2005fcc568861e17e9411423060c18830a0b3c3486625207cae90",
        ),
        (
            contract.PROMPT_VERSION,
            "1750c93074f1e29bf17ba722c2e849dbd9d0ca038edcc762a8c6d7444cf39cec",
            "06d7decea0b610a6a4667feedfc8d0aae33a14860cd00c07c5ab59f771c0aefc",
        ),
    ],
)
def test_legacy_manifest_request_and_capture_keep_historical_commitments(
    tmp_path, site, inference, monkeypatch, version, baseline, repair
):
    assert contract.arm_change(capture.BASELINE, 128, version=version) == "eve-greedy:" + baseline
    assert contract.arm_change(capture.REPAIR, 128, version=version) == "eve-greedy:" + repair

    def reject_constrained_replay(*_args):
        pytest.fail("A historical capture must use its original decoder")

    monkeypatch.setattr(capture, "compile_constrained_generator", reject_constrained_replay)
    body = deepcopy(dict(site.manifest.body))
    for arm in (capture.BASELINE, capture.REPAIR):
        body["arms"][arm]["change"] = contract.arm_change(arm, MAXIMUM, version=version)
    site.manifest = eb.FrozenManifest(body, eb.digest(body))
    req = request(site)
    assert req["version"] == version
    assert req["arm_config_digests"] == {
        arm: eb.digest(config) for arm, config in body["arms"].items()
    }
    args = inputs(tmp_path, site)
    capture.capture(*args)
    receipt = json.loads(args[-1].read_bytes())
    assert receipt["version"] == version
    assert len(inference) == 6
    assert all(
        ("Return bare JSON" in messages[0]["content"]) == (version == contract.PROMPT_VERSION)
        for messages in inference
    )
    assert grade(site, receipt)["verified"] == 3


@pytest.mark.parametrize("prior_version", [contract.LEGACY_VERSION, contract.PROMPT_VERSION])
def test_mixed_arm_versions_hold_in_manifest_and_current_request(site, prior_version):
    body = deepcopy(dict(site.manifest.body))
    body["arms"][capture.REPAIR]["change"] = contract.arm_change(
        capture.REPAIR, MAXIMUM, version=prior_version
    )
    mixed = request(site)
    mixed["arm_config_digests"][capture.REPAIR] = eb.digest(body["arms"][capture.REPAIR])
    with pytest.raises(ValueError, match="capture_arm_scope_mismatch"):
        contract.check_request(mixed)
    site.manifest = eb.FrozenManifest(body, eb.digest(body))
    with pytest.raises(eb.BenchmarkError, match="capture_arm_scope_mismatch"):
        request(site)


@pytest.mark.parametrize(
    "change",
    [
        "actor",
        "intake",
        "scope",
        "parked",
        "failed_read",
        "observed",
        "fields",
        "drift",
        "withdrawn",
    ],
)
def test_native_source_validation_runs_before_projection(site, change):
    actor, revision = "owner", INTAKE
    if change == "actor":
        actor = "foreign"
    elif change == "intake":
        revision = "1" * 64
    elif change == "scope":
        site.grant["workflow"] = "other"
    elif change == "parked":
        site.watch["state"] = "parked"
    elif change == "failed_read":
        site.watch["problem"] = "source_unavailable"
    elif change == "observed":
        site.watch["source"] = "f" * 64
    elif change == "fields":
        site.grant["permitted_features"].remove("question")
    elif change == "drift":

        def read(*_):
            site.watch["generation"] += 1
            return site.rows

        site.intake.development_rows = read
    else:
        site.watch["source_scope"] = "f" * 64
    with pytest.raises((ValueError, eb.BenchmarkError)):
        assess.prepare_current_scan(site.service, actor, revision, site.manifest, MAXIMUM)


@pytest.mark.parametrize(
    "change",
    [
        "limit",
        "model",
        "source",
        "content",
        "family",
        "judgment",
        "generation",
        "authority",
        "passage",
        "arm-order",
        "prompt",
        "legacy-prompt",
        "receipt-version",
        "token-digest",
        "unparseable",
        "markdown",
        "numeric-answer",
        "incomplete",
        "base-files",
        "tier",
    ],
)
def test_changed_or_unobserved_comparisons_hold(tmp_path, site, inference, change):
    args = inputs(tmp_path, site)
    capture.capture(*args)
    receipt = json.loads(args[-1].read_bytes())
    if change == "limit":
        with pytest.raises(eb.BenchmarkError):
            assess.prepare_current_scan(site.service, "owner", INTAKE, site.manifest, MAXIMUM + 1)
        return
    if change in ("model", "source", "tier"):
        body = deepcopy(dict(site.manifest.body))
        if change == "tier":
            body["evidence_tier"] = "live"
        else:
            body["arms"]["baseline"][
                "served_revision" if change == "model" else "source_snapshot_id"
            ] = "wrong"
        site.manifest = eb.FrozenManifest(body, eb.digest(body))
    elif change == "content":
        site.rows[0]["features"]["question"] = "wrong"
    elif change == "family":
        site.rows[0]["group_id"] = "reserved-family"
    elif change == "judgment":
        site.key[0] = replace(site.key[0], answer="changed")
    elif change == "generation":
        site.watch["generation"] += 1
    elif change == "authority":
        site.current["authority_revision"] = "f" * 64
    elif change == "passage":
        site.rows[0]["features"]["evidence"] = "other text"
    else:
        events = receipt["events"]
        if change == "arm-order":
            events.reverse()
        elif change == "prompt":
            events[1]["prompt_digest"] = events[0]["prompt_digest"]
        elif change == "legacy-prompt":
            events[0]["prompt_digest"] = eve.digest(
                capture.messages(
                    request(site)["cases"][0], capture.BASELINE, version=contract.LEGACY_VERSION
                )
            )
        elif change == "receipt-version":
            receipt["version"] = contract.LEGACY_VERSION
        elif change == "token-digest":
            events[0]["token_ids_digest"] = "missing"
        elif change == "unparseable":
            events[0]["raw_response"] = "plain output cannot be silently graded"
        elif change == "markdown":
            events[0]["raw_response"] = "```json\n" + events[0]["raw_response"] + "\n```"
        elif change == "numeric-answer":
            events[0]["raw_response"] = '{"answer":7,"citations":["p0"],"abstained":false}'
        elif change == "incomplete":
            events.pop()
        else:
            receipt["base_files"]["model.safetensors"] = "unverified"
        del receipt["capture_digest"]
        receipt["capture_digest"] = eve.digest(receipt)
    with pytest.raises((ValueError, eb.BenchmarkError)):
        grade(site, receipt)


def test_no_weights_no_capture_and_uncertain_attempt_never_reruns(tmp_path, site, monkeypatch):
    args = inputs(tmp_path, site)
    # This is a genuinely writable filesystem; enforce the mount at the entry point.
    with pytest.raises(ValueError, match="read_only_model_required"):
        capture.capture(*args)
    monkeypatch.setattr(capture, "_read_only", lambda _: True)
    with pytest.raises((OSError, ValueError)):
        capture.capture(*args)
    assert not args[-1].exists()
    monkeypatch.setattr(
        eve, "verify_base", lambda _: {"model.safetensors": eve.BASE_SHA256, **eve.COMPANION_SHA256}
    )
    monkeypatch.setattr(eve, "runtime", object)

    def lost(*_):
        raise RuntimeError("generated device lost")

    monkeypatch.setattr(eve, "load_model", lost)
    with pytest.raises(RuntimeError):
        capture.capture(*args)
    monkeypatch.setattr(eve, "load_model", lambda *_: pytest.fail("duplicate compute"))
    with pytest.raises(ValueError, match="unconfirmed"):
        capture.capture(*args)


def test_private_retry_requires_original_protected_file(tmp_path, site, inference):
    args = inputs(tmp_path, site)
    capture.capture(*args)
    args[-1].chmod(0o644)
    with pytest.raises(ValueError, match="private_file"):
        capture.capture(*args)
    assert len(inference) == 6


def test_abstentions_and_unknown_citations_are_observations():
    result = capture.parse_output('{"answer":null,"citations":[],"abstained":true}')
    assert result["abstained"] and result["answer"] is None
    assert capture.parse_output('{"answer":"x","citations":["absent"],"abstained":false}')[
        "citations"
    ] == ["absent"]
    assert (
        capture.parse_output('{"answer":"7","citations":["p0"],"abstained":false}')["answer"] == "7"
    )
    for raw in (
        "{}",
        '{"answer":"x","citations":[],"abstained":true}',
        '{"answer":null,"citations":[],"abstained":true,"abstained":false}',
    ):
        with pytest.raises(ValueError):
            capture.parse_output(raw)


def test_unregistered_loader_files_hold_before_model_deserialization(tmp_path, site, inference):
    args = inputs(tmp_path, site)
    (args[2] / "adapter_config.json").write_text("{}")
    with pytest.raises(ValueError, match="model_inventory"):
        capture.capture(*args)
    assert not args[-1].exists() and not inference


@pytest.mark.parametrize("change", ["weights", "tokenizer", "adapter", "writable_submount"])
def test_model_drift_during_load_has_no_terminal_receipt(
    tmp_path, site, inference, monkeypatch, change
):
    args = inputs(tmp_path, site)
    original_load = eve.load_model

    def load(*pos):
        if change == "writable_submount":
            monkeypatch.setattr(capture, "_read_only", lambda p: p.name != "tokenizer.json")
        else:
            name = {
                "weights": "model.safetensors",
                "tokenizer": "tokenizer.json",
                "adapter": "adapter_config.json",
            }[change]
            (args[2] / name).write_bytes(b"changed-at-load")
        return original_load(*pos)

    monkeypatch.setattr(eve, "load_model", load)
    with pytest.raises(ValueError):
        capture.capture(*args)
    assert not args[-1].exists() and args[-1].with_name("outputs.attempt").is_file()
    with pytest.raises(ValueError, match="unconfirmed"):
        capture.capture(*args)


def test_individually_writable_file_mount_holds_before_load(tmp_path, site, inference, monkeypatch):
    args = inputs(tmp_path, site)
    monkeypatch.setattr(capture, "_read_only", lambda p: p.name != "chat_template.jinja")
    with pytest.raises(ValueError, match="read_only_model_required"):
        capture.capture(*args)
    assert not inference and not args[-1].exists()
