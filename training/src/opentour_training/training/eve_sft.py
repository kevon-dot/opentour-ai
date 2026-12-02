"""Owner-local EVE QLoRA rehearsal with separate fit and fresh replay entry points."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opentour_training.evaluation.eve_capture_contract import VERSION as STRUCTURED_DECODER
from opentour_training.training.eve_capture_grammar import compile_constrained_generator
from opentour_training.training.eve_model_pin import BASE_REVISION as BASE_REVISION
from opentour_training.training.eve_model_pin import BASE_SHA256 as BASE_SHA256
from opentour_training.training.eve_model_pin import COMPANION_SHA256 as COMPANION_SHA256
from opentour_training.training.eve_model_pin import GROUNDING_REPAIR as GROUNDING_REPAIR
from opentour_training.training.eve_model_pin import digest as digest
from opentour_training.training.eve_run import ADAPTER_FILES, Run, file_hashes, sync_directory

MODEL_FILES = (
    "model.safetensors",
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "chat_template.jinja",
    "generation_config.json",
)
TARGET_MODULES = ("q_proj", "k_proj", "v_proj", "o_proj")
MAX_TOKENS = 2048
LORA_RANK = 16
LORA_ALPHA = 32
LEARNING_RATE = 2e-4
SEED = 42


def read_file(path: Path, expected: str | None = None) -> Any:
    if expected is None:
        return json.loads(path.read_text(encoding="utf-8"))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("eve_input_digest_mismatch")
        data = handle.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("eve_input_digest_mismatch")
    return json.loads(data.decode("utf-8"))


def verify_base(directory: Path) -> dict[str, str]:
    hashes = file_hashes(directory, MODEL_FILES)
    if hashes["model.safetensors"] != BASE_SHA256:
        raise ValueError("eve_checkpoint_digest_mismatch")
    config = read_file(directory / "config.json")
    if config.get("architectures") != ["MistralForCausalLM"]:
        raise ValueError("unexpected_eve_architecture")
    if any(hashes[name] != expected for name, expected in COMPANION_SHA256.items()):
        raise ValueError("eve_companion_digest_mismatch")
    return hashes


def validate_messages(messages: Any) -> list[dict[str, str]]:
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        raise ValueError("invalid_prompt_messages")
    if [m.get("role") for m in messages] not in (["user"], ["system", "user"]):
        raise ValueError("expected_one_user_and_optional_system_message")
    for message in messages:
        if set(message) != {"role", "content"} or not isinstance(message["content"], str):
            raise ValueError("invalid_prompt_message")
        if not message["content"].strip():
            raise ValueError("empty_prompt_message")
    return messages


def encode(tokenizer: Any, messages: list[dict[str, str]], *, generation: bool) -> list[int]:
    rendered = tokenizer.apply_chat_template(
        messages, tokenize=False, add_generation_prompt=generation
    )
    tokens = tokenizer.encode(rendered, add_special_tokens=False, truncation=False)
    if not isinstance(tokens, list) or not all(type(token) is int for token in tokens):
        raise ValueError("expected_integer_token_ids")
    return tokens


def completion_example(
    tokenizer: Any, messages: list[dict[str, str]], answer: str
) -> dict[str, list[int]]:
    prefix = encode(tokenizer, messages, generation=True)
    full = encode(
        tokenizer, [*messages, {"role": "assistant", "content": answer}], generation=False
    )
    if not prefix or full[: len(prefix)] != prefix or len(full) <= len(prefix):
        raise ValueError("unverified_assistant_token_boundary")
    if len(full) > MAX_TOKENS:
        raise ValueError("training_example_exceeds_context")
    return {"input_ids": full, "labels": [-100] * len(prefix) + full[len(prefix) :]}


def fit_examples(tokenizer: Any, rows: Any, protected: Any) -> list[dict[str, list[int]]]:
    if not isinstance(rows, list) or not rows or len(rows) > 128:
        raise ValueError("invalid_development_dataset")
    if not isinstance(protected, dict) or set(protected) != {
        "case_refs",
        "family_refs",
        "prompt_digests",
    }:
        raise ValueError("protected_membership_required")
    if not all(
        isinstance(group, list)
        and group
        and all(isinstance(item, str) and item.strip() for item in group)
        for group in protected.values()
    ):
        raise ValueError("invalid_protected_membership")

    cases_seen = set(protected["case_refs"])
    prompts_seen = set(protected["prompt_digests"])
    protected_families = set(protected["family_refs"])
    examples = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "case_ref",
            "family_ref",
            "messages",
            "answer",
        }:
            raise ValueError("invalid_development_row")
        case, family, answer = (row[key] for key in ("case_ref", "family_ref", "answer"))
        if not all(isinstance(value, str) and value.strip() for value in (case, family, answer)):
            raise ValueError("missing_case_family_or_answer")
        messages = validate_messages(row["messages"])
        prompt_digest = digest(messages)
        if case in cases_seen or family in protected_families or prompt_digest in prompts_seen:
            raise ValueError("duplicate_or_protected_training_example")
        examples.append(completion_example(tokenizer, messages, answer))
        cases_seen.add(case)
        prompts_seen.add(prompt_digest)
    return examples


def load_model(torch: Any, model_dir: Path) -> tuple[Any, Any]:
    transformers = importlib.import_module("transformers")

    options = transformers.BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=torch.bfloat16
    )
    model = transformers.AutoModelForCausalLM.from_pretrained(
        model_dir,
        local_files_only=True,
        trust_remote_code=False,
        use_safetensors=True,
        quantization_config=options,
        device_map={"": 0},
        dtype=torch.bfloat16,
    )
    tokenizer = transformers.AutoTokenizer.from_pretrained(
        model_dir, local_files_only=True, trust_remote_code=False
    )
    return model, tokenizer


def runtime() -> Any:
    torch = importlib.import_module("torch")

    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise ValueError("compatible_cuda_gpu_required")
    return torch


def training_recipe() -> dict[str, Any]:
    return {
        "quantization": "nf4",
        "compute_dtype": "bfloat16",
        "rank": LORA_RANK,
        "alpha": LORA_ALPHA,
        "target_modules": TARGET_MODULES,
        "learning_rate": LEARNING_RATE,
        "max_tokens": MAX_TOKENS,
    }


def runtime_versions() -> dict[str, str]:
    return {
        name: importlib.metadata.version(name)
        for name in ("torch", "transformers", "peft", "bitsandbytes")
    }


def fit(args: argparse.Namespace) -> None:
    settings: dict[str, Any] | None = None
    if args.action == "fit":
        if not args.output.parent.is_dir():
            raise FileNotFoundError(args.output.parent)
        paths = ("model_dir", "development", "protected_membership", "output")
        settings = {name: str(getattr(args, name).resolve()) for name in paths}
        settings.update(steps=args.steps, deadline=args.deadline)
        permit = tuple(
            getattr(args, name, None)
            for name in (
                "worker_database",
                "reservation_ref",
                "reservation_digest",
                "development_sha256",
                "protected_sha256",
                "max_rows",
            )
        )
        if any(permit):
            if (
                not all(permit)
                or args.deadline is None
                or not 1 <= args.max_rows <= 5000
                or any(
                    not re.fullmatch(r"[0-9a-f]{64}", value)
                    for value in (
                        args.reservation_digest,
                        args.development_sha256,
                        args.protected_sha256,
                    )
                )
            ):
                raise ValueError("complete_worker_permit_required")
            settings["worker_permit"] = {
                "database": str(args.worker_database.resolve()),
                "reservation_ref": args.reservation_ref,
                "spec_digest": args.reservation_digest,
            }
            settings["development_sha256"] = args.development_sha256
            settings["protected_sha256"] = args.protected_sha256
            settings["max_rows"] = args.max_rows
        directory = args.run_dir or args.output.with_name(args.output.name + ".run")
        directory.mkdir(mode=0o700, exist_ok=True)
    else:
        directory = args.run_dir
    run = Run(directory)
    with run.worker() as acquired:
        if not acquired:
            raise ValueError("trainer_already_active")
        if settings is not None and not run.start(settings):
            print(json.dumps(run.control("status")))
            return
        with run.edit() as state:
            if not state:
                raise ValueError("unknown_run")
            if settings is None:
                run.reconcile_idle(state)
            run.expire(state)
            if settings is None and state["status"] not in {"paused", "expired"}:
                raise ValueError("resume_requires_confirmed_pause")
            if state["status"] == "stopping":
                state["status"] = "stopped"
            if state["status"] in {"stopped", "expired"}:
                print(json.dumps(run.summary(state)))
                return
            saved = state.copy()
            if settings is None:
                state.update(status="resuming", pause_at=None)
        options = saved["settings"]
        training = argparse.Namespace(
            **{
                k: Path(options[k])
                for k in ("model_dir", "development", "protected_membership", "output")
            },
            steps=options["steps"],
        )
        started = time.monotonic()

        def elapsed() -> float:
            return float(saved["active_seconds"]) + (time.monotonic() - started)

        try:
            train(training, run, saved, elapsed)
        except Exception:
            with run.edit() as state:
                if state["status"] == "resuming":
                    state["status"] = "paused"
                else:
                    run.reconcile_idle(state)
            raise
        finally:
            with run.edit() as state:
                state["active_seconds"] = elapsed()
        print(json.dumps(run.control("status")))


_RESTART_WITNESS_MARKER = Path(__file__).with_name("eve-restart-witness")
_RESTART_WITNESS_STEP = 1
_RESTART_WITNESS_WAIT_SECONDS = 90


def restart_witness_enabled(saved: dict[str, Any]) -> bool:
    try:
        with os.fdopen(
            os.open(_RESTART_WITNESS_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as marker:
            info = os.fstat(marker.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_nlink)
                != (0, 0, 0o444, 1)
                or not os.fstatvfs(marker.fileno()).f_flag & os.ST_RDONLY
                or marker.read(32) != b"eve-restart-witness-v1\n"
            ):
                raise ValueError("invalid_restart_witness_image")
    except FileNotFoundError:
        return False
    if not saved["settings"].get("worker_permit"):
        raise ValueError("restart_witness_requires_installed_worker")
    return saved.get("resumed_from_step") != _RESTART_WITNESS_STEP and not (
        saved["status"] == "paused" and saved["completed_steps"] == _RESTART_WITNESS_STEP
    )


def wait_for_restart_witness(run: Run, at_boundary: Callable[[dict[str, Any]], bool]) -> None:
    deadline = time.monotonic() + _RESTART_WITNESS_WAIT_SECONDS
    while True:
        with run.edit() as state:
            if at_boundary(state):
                return
            if time.monotonic() >= deadline:
                state["status"] = "held"
                return
        # Keep the trainer process lease, but allow the worker to update its control journal.
        time.sleep(0.25)


def train(
    args: argparse.Namespace, run: Run, saved: dict[str, Any], elapsed: Callable[[], float]
) -> None:
    restart_witness = restart_witness_enabled(saved)
    torch = runtime()
    peft = importlib.import_module("peft")

    base_hashes = verify_base(args.model_dir)
    rows = read_file(args.development, saved["settings"].get("development_sha256"))
    protected = read_file(args.protected_membership, saved["settings"].get("protected_sha256"))
    if "max_rows" in saved["settings"] and (
        not isinstance(rows, list) or len(rows) > saved["settings"]["max_rows"]
    ):
        raise ValueError("eve_row_bound_exceeded")
    torch.manual_seed(SEED)
    torch.cuda.reset_peak_memory_stats()
    model, tokenizer = load_model(torch, args.model_dir)
    examples = fit_examples(tokenizer, rows, protected)
    model = peft.prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    model.config.use_cache = False
    model = peft.get_peft_model(
        model,
        peft.LoraConfig(
            task_type="CAUSAL_LM",
            r=LORA_RANK,
            lora_alpha=LORA_ALPHA,
            target_modules=list(TARGET_MODULES),
        ),
    )
    trainable = {name: p for name, p in model.named_parameters() if p.requires_grad}
    if not trainable or any(".lora_" not in name for name in trainable):
        raise ValueError("unexpected_trainable_parameters")
    before = {name: parameter.detach().clone() for name, parameter in trainable.items()}
    optimizer = torch.optim.AdamW(trainable.values(), lr=LEARNING_RATE)
    device = model.get_input_embeddings().weight.device
    model.train()
    recipe = training_recipe()
    versions = runtime_versions()
    identity = digest(
        [
            saved["run_id"],
            saved["settings"],
            BASE_REVISION,
            base_hashes,
            digest(rows),
            digest(protected),
            recipe,
            SEED,
            versions,
        ]
    )
    losses: list[float] = []
    checkpoint_path = run.directory / "checkpoint.pt"
    if saved["status"] == "paused":
        with checkpoint_path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != saved["checkpoint"]["sha256"]:
                raise ValueError("checkpoint_digest_mismatch")
            handle.seek(0)
            checkpoint = torch.load(handle, map_location="cpu", weights_only=True)
        losses = checkpoint["losses"]
        if (
            checkpoint["identity"] != identity
            or len(losses) != saved["completed_steps"]
            or checkpoint["weights"].keys() != trainable.keys()
        ):
            raise ValueError("checkpoint_run_or_inputs_mismatch")
        with torch.no_grad():
            for name, parameter in trainable.items():
                parameter.copy_(checkpoint["weights"][name])
        optimizer.load_state_dict(checkpoint["optimizer"])
        torch.set_rng_state(checkpoint["cpu_rng"])
        if device.type == "cuda":
            torch.cuda.set_rng_state(checkpoint["device_rng"], device)
        del checkpoint
        with run.edit() as state:
            run.expire(state)
            if state["status"] == "stopping":
                state["status"] = "stopped"
            if state["status"] != "resuming":
                return
            state.update(
                status="running" if state["pause_at"] is None else "pausing",
                resumed_from_step=len(losses),
            )

    def save_checkpoint() -> dict[str, Any]:
        payload = {
            "identity": identity,
            "losses": losses,
            "weights": {name: p.detach().cpu() for name, p in trainable.items()},
            "optimizer": optimizer.state_dict(),
            "cpu_rng": torch.get_rng_state(),
            "device_rng": torch.cuda.get_rng_state(device) if device.type == "cuda" else None,
        }
        with tempfile.NamedTemporaryFile(dir=run.directory, mode="w+b", delete=False) as tmp:
            try:
                torch.save(payload, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.seek(0)
                checksum = hashlib.file_digest(tmp, "sha256").hexdigest()
                os.replace(tmp.name, checkpoint_path)
                sync_directory(run.directory)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        return {"sha256": checksum}

    def at_boundary(state: dict[str, Any]) -> bool:
        return run.boundary(
            state, len(losses), elapsed, torch.cuda.max_memory_allocated(), save_checkpoint
        )

    for step in range(len(losses), args.steps + 1):
        if restart_witness and step == _RESTART_WITNESS_STEP:
            wait_for_restart_witness(run, at_boundary)
            return
        with run.edit() as state:
            if at_boundary(state):
                return
        if step == args.steps:
            break
        batch = {
            key: torch.tensor([value], device=device, dtype=torch.long)
            for key, value in examples[step % len(examples)].items()
        }
        optimizer.zero_grad(set_to_none=True)
        loss = model(**batch).loss
        value = loss.item()
        if not math.isfinite(value):
            raise ValueError("nonfinite_training_loss")
        loss.backward()
        optimizer.step()
        losses.append(value)
    changed = sum(
        (parameter.detach() != before[name]).sum().item() for name, parameter in trainable.items()
    )
    if not changed or any(not torch.isfinite(p).all().item() for p in trainable.values()):
        raise ValueError("no_finite_adapter_update")
    if verify_base(args.model_dir) != base_hashes:
        raise ValueError("base_changed_during_fit")

    with tempfile.TemporaryDirectory(dir=args.output.parent, prefix=".eve-fit-") as stage:
        candidate = Path(stage) / "candidate"
        candidate.mkdir(mode=0o700)
        model.save_pretrained(candidate, safe_serialization=True)
        manifest = {
            "schema": "opentour.training.eve-rehearsal.v1",
            "base_revision": BASE_REVISION,
            "base_files": base_hashes,
            "adapter_files": file_hashes(candidate, ADAPTER_FILES),
            "development_digest": digest(rows),
            "protected_membership_digest": digest(protected),
            "steps": args.steps,
            "seed": SEED,
            "changed_parameters": changed,
            "loss": {"first": losses[0], "last": losses[-1]},
            "recipe": recipe,
            "trainable_parameters": sum(p.numel() for p in trainable.values()),
            "gpu": torch.cuda.get_device_name(),
            "peak_gpu_bytes": max(saved["peak_gpu_bytes"], torch.cuda.max_memory_allocated()),
            "elapsed_seconds": round(elapsed(), 3),
            "run_id": saved["run_id"],
            "runtime": versions,
        }
        permit = saved["settings"].get("worker_permit")
        if permit:
            manifest.update(
                reservation_ref=permit["reservation_ref"], reservation_digest=permit["spec_digest"]
            )
        (candidate / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        for name in (*ADAPTER_FILES, "manifest.json"):
            with (candidate / name).open("rb") as handle:
                os.fsync(handle.fileno())
        sync_directory(candidate)
        with run.edit() as state:
            if at_boundary(state):
                return
            publish_candidate(candidate, args.output)
            state["status"] = "completed"


def publish_candidate(candidate: Path, output: Path) -> None:
    output.mkdir(mode=0o700)
    try:
        os.replace(candidate, output)
    except OSError:
        output.rmdir()
        raise
    sync_directory(output.parent)


def replay_inputs(rows: Any) -> dict[str, list[dict[str, str]]]:
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError("invalid_replay_dataset")
    prompts = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"case_ref", "messages"}:
            raise ValueError("expected_unlabeled_replay_input")
        case = row["case_ref"]
        if not isinstance(case, str) or not case.strip() or case in prompts:
            raise ValueError("invalid_or_duplicate_replay_case")
        prompts[case] = validate_messages(row["messages"])
    return prompts


def replay(args: argparse.Namespace) -> None:
    membership_path = getattr(args, "protected_membership", None)
    expected_sha = getattr(args, "candidate_manifest_sha256", None)
    paired = membership_path is not None
    if paired != (expected_sha is not None):
        raise ValueError("paired_replay_requires_pinned_candidate")
    structured = getattr(args, "structured_output", False)
    inputs_sha256 = getattr(args, "inputs_sha256", None)
    if structured and (
        not paired
        or not isinstance(inputs_sha256, str)
        or not re.fullmatch(r"[a-f0-9]{64}", inputs_sha256)
    ):
        raise ValueError("structured_replay_requires_pinned_protected_inputs")
    if structured and args.max_new_tokens != 128:
        raise ValueError("structured_replay_requires_128_tokens")
    if not structured and inputs_sha256 is not None:
        raise ValueError("replay_input_pin_requires_structured_output")
    # Verify the frozen questions and candidate before allocating model memory.
    baseline_inputs = replay_inputs(read_file(args.inputs, inputs_sha256))
    manifest = read_file(args.adapter / "manifest.json", expected_sha)
    simple_inputs = {}
    if membership_path is not None:
        if not re.fullmatch(
            r"[a-f0-9]{64}", str(manifest.get("reservation_digest", ""))
        ) or not manifest.get("reservation_ref"):
            raise ValueError("installed_eve_candidate_receipt_required")
        membership = read_file(membership_path)
        if digest(membership) != manifest["protected_membership_digest"]:
            raise ValueError("wrong_eve_protected_membership")
        # The rehearsal's frozen exporter writes the case ids and prompt hashes in case order.
        if (
            len(membership["case_refs"]) != len(baseline_inputs)
            or len(set(membership["case_refs"])) != len(baseline_inputs)
            or dict(zip(membership["case_refs"], membership["prompt_digests"], strict=True))
            != {case: digest(messages) for case, messages in baseline_inputs.items()}
        ):
            raise ValueError("wrong_eve_protected_prompts")
        for case, messages in baseline_inputs.items():
            system = messages[0]["content"] + "\n" if messages[0]["role"] == "system" else ""
            simple_inputs[case] = [
                dict(role="system", content=system + GROUNDING_REPAIR),
                messages[-1],
            ]
    base_hashes = verify_base(args.model_dir)
    if manifest["base_revision"] != BASE_REVISION or manifest["base_files"] != base_hashes:
        raise ValueError("adapter_base_or_tokenizer_mismatch")
    if manifest["adapter_files"] != file_hashes(args.adapter, ADAPTER_FILES):
        raise ValueError("adapter_digest_mismatch")
    torch = runtime()
    peft = importlib.import_module("peft")
    model, tokenizer = load_model(torch, args.model_dir)
    model = peft.PeftModel.from_pretrained(model, args.adapter, is_trainable=False)
    model.eval()
    constrained = compile_constrained_generator(model, tokenizer) if structured else None
    device = model.get_input_embeddings().weight.device

    def inputs(messages: list[dict[str, str]]) -> Any:
        tokens = encode(tokenizer, messages, generation=True)
        if not tokens or len(tokens) + args.max_new_tokens > MAX_TOKENS:
            raise ValueError("replay_input_exceeds_context")
        return torch.tensor([tokens], dtype=torch.long, device=device)

    def predict(ids: Any) -> str:
        if constrained is not None:
            return constrained(ids, args.max_new_tokens)
        return generate(model, tokenizer, ids, args.max_new_tokens)

    results = []
    for case, messages in baseline_inputs.items():
        baseline_ids = inputs(messages)
        repair_ids = inputs(simple_inputs[case]) if paired else baseline_ids
        with torch.inference_mode():
            with model.disable_adapter():
                prediction = {"case_ref": case, "baseline": predict(baseline_ids)}
                if paired:
                    prediction["simple_repair"] = predict(repair_ids)
            prediction["candidate"] = predict(repair_ids)
        results.append(prediction)
    payload = {
        "base_revision": BASE_REVISION,
        "adapter_files": manifest["adapter_files"],
        "max_new_tokens": args.max_new_tokens,
        "predictions": results,
    }
    if paired:
        payload.update(
            candidate_manifest_sha256=expected_sha,
            reservation_ref=manifest["reservation_ref"],
            reservation_digest=manifest["reservation_digest"],
            trainer_id=manifest["run_id"],
            protected_membership_digest=manifest["protected_membership_digest"],
            prompt_repair_digest=digest(GROUNDING_REPAIR),
            baseline_inputs_digest=digest(baseline_inputs),
            simple_inputs_digest=digest(simple_inputs),
        )
    if structured:
        payload.update(decoder=STRUCTURED_DECODER, inputs_sha256=inputs_sha256)
    with open(args.output, "x", encoding="utf-8", opener=private_open) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def private_open(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def generate(model: Any, tokenizer: Any, input_ids: Any, max_new_tokens: int) -> str:
    output = model.generate(
        input_ids,
        attention_mask=input_ids.new_ones(input_ids.shape),
        do_sample=False,
        max_new_tokens=max_new_tokens,
        pad_token_id=tokenizer.eos_token_id,
    )
    text = tokenizer.decode(output[0, input_ids.shape[1] :], skip_special_tokens=True)
    if not isinstance(text, str):
        raise ValueError("expected_decoded_text")
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    server = commands.add_parser("serve", help="Supervise the installed worker's authorized run")
    for name in ("exchange", "model-dir", "inputs", "work"):
        server.add_argument(f"--{name}", required=True, type=Path)
    server.add_argument("--image-id", required=True)
    server.add_argument("--once", action="store_true")
    fit_cli = commands.add_parser("fit")
    for name in ("model-dir", "development", "protected-membership", "output"):
        fit_cli.add_argument(f"--{name}", required=True, type=Path)
    fit_cli.add_argument("--steps", type=int, choices=range(8, 17), default=8)
    fit_cli.add_argument(
        "--run-dir", type=Path, help="Private state directory (default: OUTPUT.run)"
    )
    fit_cli.add_argument("--deadline", type=int, help="Absolute Unix cutoff, including pauses")
    fit_cli.add_argument("--worker-database", type=Path, help="Installed worker exchange")
    fit_cli.add_argument("--reservation-ref")
    fit_cli.add_argument("--reservation-digest")
    fit_cli.add_argument("--development-sha256")
    fit_cli.add_argument("--protected-sha256")
    fit_cli.add_argument("--max-rows", type=int)
    fit_cli.set_defaults(run=fit)
    for name in ("pause", "resume", "stop", "status"):
        control_cli = commands.add_parser(name)
        control_cli.add_argument("--run-dir", type=Path, required=True)
        if name == "pause":
            control_cli.add_argument(
                "--after-step", type=int, help="Pause at this optimizer boundary"
            )
    replay_cli = commands.add_parser("replay")
    for name in ("model-dir", "adapter", "inputs", "output"):
        replay_cli.add_argument(f"--{name}", required=True, type=Path)
    replay_cli.add_argument(
        "--max-new-tokens", type=int, choices=range(1, 513), default=128, metavar="N"
    )
    replay_cli.add_argument(
        "--protected-membership",
        type=Path,
        help="Verify the frozen cases and run the fixed grounding repair and tuned comparison",
    )
    replay_cli.add_argument(
        "--candidate-manifest-sha256", help="Digest from the installed completed job receipt"
    )
    replay_cli.add_argument(
        "--structured-output",
        action="store_true",
        help="Use the pinned JSON grammar for all three protected replay arms",
    )
    replay_cli.add_argument("--inputs-sha256", help="Exact unlabeled protected replay input digest")
    replay_cli.set_defaults(run=replay)
    args = parser.parse_args()
    try:
        if args.action == "serve":
            from opentour_training.training.eve_host import serve

            serve(args)
        elif args.action == "resume":
            fit(args)
        elif args.action in {"pause", "stop", "status"}:
            print(
                json.dumps(
                    Run(args.run_dir).control(args.action, getattr(args, "after_step", None))
                )
            )
        else:
            args.run(args)
    except (ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        reason = (
            str(error)
            if isinstance(error, ValueError) and str(error).isidentifier()
            else type(error).__name__
        )
        parser.exit(1, f"EVE rehearsal held ({reason})\n")


if __name__ == "__main__":
    main()
