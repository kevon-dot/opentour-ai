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

from opentour_training.evaluation.eve_capture_contract import (
    BASELINE,
    REPAIR,
    _need,
    check_receipt,
    check_request,
    messages,
)
from opentour_training.evaluation.eve_capture_contract import OUTPUT_RULE as OUTPUT_RULE
from opentour_training.evaluation.eve_capture_contract import VERSION as VERSION
from opentour_training.evaluation.eve_capture_contract import arm_change as arm_change
from opentour_training.evaluation.eve_capture_contract import parse_output as parse_output
from opentour_training.training import eve_sft as eve
from opentour_training.training.eve_capture_grammar import compile_constrained_generator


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
    constrained = (
        compile_constrained_generator(model, tokenizer) if request["version"] == VERSION else None
    )
    device = model.get_input_embeddings().weight.device
    events = []
    with torch.inference_mode():
        for case in request["cases"]:
            for arm in (BASELINE, REPAIR):
                prompt = messages(case, arm, version=request["version"])
                encoded = eve.encode(tokenizer, prompt, generation=True)
                maximum = request["max_new_tokens"]
                _need(
                    encoded and len(encoded) + maximum <= eve.MAX_TOKENS, "capture_context_too_long"
                )
                ids = torch.tensor([encoded], dtype=torch.long, device=device)
                raw = (
                    constrained(ids, maximum)
                    if constrained is not None
                    else eve.generate(model, tokenizer, ids, maximum)
                )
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
        "version": request["version"],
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
