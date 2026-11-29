"""Collect paired development outputs with the offline pinned EVE base, before any fit.

The calling operator pins a question-only request from the source custodian. No optimizer,
adapter, judgment or protected case file is used by this process. Read the returned artifact on
the assessment side under its own authority. Never use this utility as rental authorization.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from opentour_training.training import eve_sft as eve

VERSION = "opentour.eve.development-capture.v1"
BASELINE = "baseline"
REPAIR = "simple_repair"
OUTPUT_RULE = (
    "Answer using only the supplied evidence. Return one JSON object with answer (text or null), "
    "citations (an array of supplied passage IDs), and abstained (true or false). "
    "When abstaining, set answer to null and citations to an empty array."
)


def arm_change(arm: str, max_new_tokens: int) -> str:
    """Identify the exact development inference condition for the pre-output freeze."""
    _need(arm in (BASELINE, REPAIR), "capture_arm_invalid")
    return "eve-greedy:" + eve.digest(
        [
            VERSION,
            OUTPUT_RULE,
            eve.GROUNDING_REPAIR if arm == REPAIR else "",
            max_new_tokens,
            "nf4-bfloat16",
            "system-user-evidence-json",
        ]
    )


def _need(ok: object, code: str) -> None:
    if not ok:
        raise ValueError(code)


def _object(value: Any, keys: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == keys


def _identifier(value: Any) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", value) is not None
    )


def check_request(request: Any) -> None:
    _need(
        _object(
            request,
            {
                "version",
                "scan",
                "manifest_digest",
                "base_revision",
                "rubric_digest",
                "arm_config_digests",
                "retrieval_settings_id",
                "max_new_tokens",
                "cases",
            },
        ),
        "capture_request_invalid",
    )
    _need(
        request["version"] == VERSION and request["base_revision"] == eve.BASE_REVISION,
        "capture_base_revision_mismatch",
    )
    scan = request["scan"]
    _need(
        _object(scan, {"source_revision", "intake_revision", "authority_revision", "generation"})
        and all(
            isinstance(scan[k], str) and re.fullmatch(r"[0-9a-f]{64}", scan[k])
            for k in ("source_revision", "intake_revision", "authority_revision")
        )
        and type(scan["generation"]) is int
        and scan["generation"] > 0,
        "capture_source_required",
    )
    configs = request["arm_config_digests"]
    _need(
        _object(configs, {BASELINE, REPAIR})
        and all(
            isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)
            for value in [request["manifest_digest"], request["rubric_digest"], *configs.values()]
        )
        and _identifier(request["retrieval_settings_id"]),
        "capture_scope_invalid",
    )
    _need(
        type(request["max_new_tokens"]) is int and 1 <= request["max_new_tokens"] <= 256,
        "capture_token_limit_invalid",
    )
    cases = request["cases"]
    _need(isinstance(cases, list) and 1 <= len(cases) <= 128, "capture_cases_invalid")
    seen = set()
    for case in cases:
        _need(
            _object(case, {"case_id", "question", "passages"})
            and _identifier(case["case_id"])
            and case["case_id"] not in seen,
            "capture_case_invalid",
        )
        seen.add(case["case_id"])
        _need(
            isinstance(case["question"], str) and 0 < len(case["question"].strip()) <= 4096,
            "capture_question_invalid",
        )
        passages = case["passages"]
        _need(isinstance(passages, list) and len(passages) <= 32, "capture_context_invalid")
        passage_ids = set()
        for item in passages:
            _need(
                _object(item, {"id", "text"})
                and _identifier(item["id"])
                and item["id"] not in passage_ids
                and isinstance(item["text"], str)
                and 0 < len(item["text"].strip()) <= 16384,
                "capture_passage_invalid",
            )
            passage_ids.add(item["id"])


def messages(case: dict[str, Any], arm: str) -> list[dict[str, str]]:
    _need(arm in (BASELINE, REPAIR), "capture_arm_invalid")
    context = json.dumps(
        case["passages"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    system = OUTPUT_RULE if arm == BASELINE else OUTPUT_RULE + "\n" + eve.GROUNDING_REPAIR
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Evidence: {context}\nQuestion: {case['question']}"},
    ]


def parse_output(raw: str) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        _need(len(result) == len(pairs), "capture_output_malformed")
        return result

    try:
        row = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError):
        raise ValueError("capture_output_malformed") from None
    _need(
        _object(row, {"answer", "citations", "abstained"})
        and type(row["abstained"]) is bool
        and isinstance(row["citations"], list)
        and all(_identifier(x) for x in row["citations"])
        and (
            row["answer"] is None and not row["citations"]
            if row["abstained"]
            else isinstance(row["answer"], str) and row["answer"].strip()
        ),
        "capture_output_malformed",
    )
    return dict(row)


def check_receipt(request: dict[str, Any], expected: str, receipt: Any) -> None:
    _need(
        _object(receipt, {"version", "request_sha256", "base_files", "events", "capture_digest"})
        and receipt["version"] == VERSION
        and receipt["request_sha256"] == expected
        and receipt["base_files"] == {"model.safetensors": eve.BASE_SHA256, **eve.COMPANION_SHA256}
        and receipt["capture_digest"]
        == eve.digest({k: v for k, v in receipt.items() if k != "capture_digest"}),
        "capture_receipt_mismatch",
    )
    events = receipt["events"]
    _need(
        isinstance(events, list) and len(events) == 2 * len(request["cases"]), "incomplete_capture"
    )
    for i, event in enumerate(events):
        case, arm = request["cases"][i // 2], (BASELINE, REPAIR)[i % 2]
        _need(
            _object(event, {"case_id", "arm", "prompt_digest", "token_ids_digest", "raw_response"})
            and event["case_id"] == case["case_id"]
            and event["arm"] == arm
            and event["prompt_digest"] == eve.digest(messages(case, arm))
            and isinstance(event["token_ids_digest"], str)
            and re.fullmatch(r"[0-9a-f]{64}", event["token_ids_digest"])
            and isinstance(event["raw_response"], str),
            "capture_prompt_mismatch",
        )


def _read_private(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        _need(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.geteuid()
            and st.st_nlink == 1
            and not st.st_mode & 0o077
            and st.st_size <= limit,
            "capture_private_file_required",
        )
        data = f.read(limit + 1)
        _need(len(data) <= limit, "capture_private_file_required")
        return data


def _publish(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".capture-", delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_only(path: Path) -> bool:
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def _model_files(directory: Path) -> dict[str, str]:
    # An enclosing read-only mount can contain writable file bind mounts. Test every
    # loader-visible path. The isolated process must have no mount administration privileges.
    _need(
        directory.is_absolute()
        and directory.resolve(strict=True) == directory
        and _read_only(directory),
        "capture_read_only_model_required",
    )
    entries = list(directory.iterdir())
    _need({p.name for p in entries} == set(eve.MODEL_FILES), "capture_model_inventory")
    _need(
        all(stat.S_ISREG(p.lstat().st_mode) and _read_only(p) for p in entries),
        "capture_read_only_model_required",
    )
    return eve.verify_base(directory)


def capture(request_path: Path, expected: str, model_dir: Path, output: Path) -> str:
    _need(re.fullmatch(r"[0-9a-f]{64}", expected), "capture_request_digest_required")
    request = eve.read_file(request_path, expected)
    check_request(request)
    parent = output.parent
    _need(
        parent.resolve(strict=True) == parent
        and stat.S_ISDIR(parent.stat().st_mode)
        and parent.stat().st_uid == os.geteuid()
        and not parent.stat().st_mode & 0o077,
        "capture_private_directory_required",
    )
    intent = json.dumps(
        {"request_sha256": expected, "base_revision": eve.BASE_REVISION}, sort_keys=True
    ).encode()
    marker = output.with_name(output.name + ".attempt")
    if os.path.lexists(marker):
        _need(_read_private(marker, 1024) == intent, "capture_attempt_conflict")
        _need(os.path.lexists(output), "capture_outcome_unconfirmed")
        prior = json.loads(_read_private(output, 8 * 1024 * 1024))
        check_receipt(request, expected, prior)
        return str(prior["capture_digest"])
    _need(not os.path.lexists(output), "capture_output_exists")
    hashes = _model_files(model_dir)
    torch = eve.runtime()
    _publish(marker, intent)
    model, tokenizer = eve.load_model(torch, model_dir)
    model.eval()
    device = model.get_input_embeddings().weight.device
    events = []
    with torch.inference_mode():
        for case in request["cases"]:
            for arm in (BASELINE, REPAIR):
                prompt = messages(case, arm)
                encoded = eve.encode(tokenizer, prompt, generation=True)
                maximum = request["max_new_tokens"]
                _need(
                    encoded and len(encoded) + maximum <= eve.MAX_TOKENS, "capture_context_too_long"
                )
                ids = torch.tensor([encoded], dtype=torch.long, device=device)
                raw = eve.generate(model, tokenizer, ids, maximum)
                events.append(
                    {
                        "case_id": case["case_id"],
                        "arm": arm,
                        "prompt_digest": eve.digest(prompt),
                        "token_ids_digest": eve.digest(encoded),
                        "raw_response": raw,
                    }
                )
    _need(_model_files(model_dir) == hashes, "capture_model_changed")
    receipt = {
        "version": VERSION,
        "request_sha256": expected,
        "base_files": hashes,
        "events": events,
    }
    commitment = eve.digest(receipt)
    receipt["capture_digest"] = commitment
    check_receipt(request, expected, receipt)
    data = json.dumps(receipt, ensure_ascii=False).encode()
    _need(len(data) <= 8 * 1024 * 1024, "capture_receipt_too_large")
    _publish(output, data)
    return commitment


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--request-sha256", required=True)
    parser.add_argument("--model-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        commitment = capture(args.request, args.request_sha256, args.model_dir, args.output)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, ImportError):
        print(json.dumps({"state": "held", "reason": "development_capture_unavailable"}))
        return 2
    print(json.dumps({"state": "captured", "capture_digest": commitment}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
