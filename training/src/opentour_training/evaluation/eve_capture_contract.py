"""Validate the exact paired development capture without loading the model."""

from __future__ import annotations

import json
import re
from typing import Any

from opentour_training.training import eve_model_pin as pin

LEGACY_VERSION = "opentour.eve.development-capture.v1"
PROMPT_VERSION = "opentour.eve.development-capture.v2"
VERSION = "opentour.eve.development-capture.v3"
CAPTURE_DECODER_VERSION = "0.2.9"
CAPTURE_GRAMMAR_SHA256 = "73db40989597e234c465963c140671d0f26f3f29d4e36c74f0fd8afe7e88abba"
BASELINE = "baseline"
REPAIR = "simple_repair"
_LEGACY_OUTPUT_RULE = (
    "Answer using only the supplied evidence. Return one JSON object with answer (text or null), "
    "citations (an array of supplied passage IDs), and abstained (true or false). "
    "When abstaining, set answer to null and citations to an empty array."
)
OUTPUT_RULE = (
    _LEGACY_OUTPUT_RULE + " Return bare JSON without Markdown, code fences, or surrounding prose. "
    "Write every non-null answer as a quoted JSON string, even if it is a number."
)
_OUTPUT_RULES = {
    LEGACY_VERSION: _LEGACY_OUTPUT_RULE,
    PROMPT_VERSION: OUTPUT_RULE,
    VERSION: OUTPUT_RULE,
}


def arm_change(arm: str, max_new_tokens: int, *, version: str = VERSION) -> str:
    """Identify the exact development inference condition for the pre-output freeze."""
    _need(arm in (BASELINE, REPAIR), "capture_arm_invalid")
    _need(version in _OUTPUT_RULES, "capture_version_invalid")
    configuration = [
        version,
        _OUTPUT_RULES[version],
        pin.GROUNDING_REPAIR if arm == REPAIR else "",
        max_new_tokens,
        "nf4-bfloat16",
        "system-user-evidence-json",
    ]
    if version == VERSION:
        configuration.extend(
            ["xgrammar", CAPTURE_DECODER_VERSION, CAPTURE_GRAMMAR_SHA256, "eos-required"]
        )
    return "eve-greedy:" + pin.digest(configuration)


def arm_version(baseline_change: str, repair_change: str, max_new_tokens: int) -> str | None:
    """Resolve both frozen arms to the same supported capture version."""
    for version in _OUTPUT_RULES:
        if baseline_change == arm_change(
            BASELINE, max_new_tokens, version=version
        ) and repair_change == arm_change(REPAIR, max_new_tokens, version=version):
            return version
    return None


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
        request["version"] in (LEGACY_VERSION, PROMPT_VERSION, VERSION)
        and request["base_revision"] == pin.BASE_REVISION,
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
    if request["version"] != LEGACY_VERSION:
        # All these fields are ASCII, so the pin's canonical digest matches the manifest's.
        expected = {
            arm: "sha256:"
            + pin.digest(
                {
                    "change": arm_change(
                        arm, request["max_new_tokens"], version=request["version"]
                    ),
                    "served_revision": request["base_revision"],
                    "source_snapshot_id": scan["source_revision"],
                    "retrieval_settings_id": request["retrieval_settings_id"],
                }
            )
            for arm in (BASELINE, REPAIR)
        }
        _need(configs == expected, "capture_arm_scope_mismatch")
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


def messages(case: dict[str, Any], arm: str, *, version: str = VERSION) -> list[dict[str, str]]:
    _need(arm in (BASELINE, REPAIR), "capture_arm_invalid")
    _need(version in _OUTPUT_RULES, "capture_version_invalid")
    context = json.dumps(
        case["passages"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    system = _OUTPUT_RULES[version]
    if arm == REPAIR:
        system += "\n" + pin.GROUNDING_REPAIR
    return [
        dict(role="system", content=system),
        dict(role="user", content=f"Evidence: {context}\nQuestion: {case['question']}"),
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
        and receipt["version"] == request["version"]
        and receipt["request_sha256"] == expected
        and receipt["base_files"] == {"model.safetensors": pin.BASE_SHA256, **pin.COMPANION_SHA256}
        and receipt["capture_digest"]
        == pin.digest({k: v for k, v in receipt.items() if k != "capture_digest"}),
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
            and event["prompt_digest"]
            == pin.digest(messages(case, arm, version=request["version"]))
            and isinstance(event["token_ids_digest"], str)
            and re.fullmatch(r"[0-9a-f]{64}", event["token_ids_digest"])
            and isinstance(event["raw_response"], str),
            "capture_prompt_mismatch",
        )
