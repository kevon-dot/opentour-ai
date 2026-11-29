"""Pinned EVE base artifacts and deterministic wire hashing."""

from __future__ import annotations

import hashlib
import json
from typing import Any

BASE_REVISION = "b4965c4acbb27299078e4f97171530644fcc839f"
BASE_SHA256 = "150815d5b113536a83f24099528794686055675953cfcc14cdc6dbdadd86edfc"
# SHA-256 of the exact companion bytes at the same public Hugging Face revision.
COMPANION_SHA256 = {
    "config.json": "e9574c34dcf37fae40421e1ec28290c130edca69e71fb5445477a6bbe413450a",
    "tokenizer_config.json": "07a2f401f0bf58141834abe743dd370b833f675e507540097d88c262cb65576c",
    "tokenizer.json": "286acad9b0e27fce778ac429763536accf618ccb6ed72963b6f94685e531c5c7",
    "chat_template.jinja": "c7b796d8290d47053174a4de00a5c3091cb5584fdb9d681b10bdc30c2ea3110d",
    "generation_config.json": "08c2c8aeb78969016addd4f8e3205a1f0713cce2e29f23634e725c311b8c6348",
}


# The first workflow tests this fixed prompt-only repair before attributing a gain to tuning.
GROUNDING_REPAIR = (
    "Use only facts directly supported by the supplied evidence. "
    "If the requested information is unavailable, say so."
)


def digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()
