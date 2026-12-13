"""Shared pipeline state persistence and text hashing helpers."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import atomic_write_json
from cleaning_pipeline.core.checks import normalize_key

from generation_pipeline.core.config import PIPELINE_STATE_PATH

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_raw_text(text: str) -> str:
    """Normalize Arabic Yeh/Kaf to Persian and collapse redundant whitespace."""
    normalized = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9")
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def compute_raw_hash(text: str) -> str:
    """Return a deterministic SHA-256 hash using folded Persian comparison key."""
    return hashlib.sha256(normalize_key(text).encode("utf-8")).hexdigest()


def load_or_init_pipeline_state(state_path: Path = PIPELINE_STATE_PATH) -> dict[str, Any]:
    """Load pipeline_state.json or return an initialized structure."""
    if state_path.exists():
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("next_pool_number", 1)
            data.setdefault("next_batch_number", 1)
            data.setdefault("consumed_raw_hashes", [])
            data.setdefault("pools", {})
            data.setdefault("batches", {})
            data.setdefault("committed_batches", [])
            data.setdefault(
                "clean_source_state",
                {
                    "last_source_file": None,
                    "last_source_index": 0,
                    "consumed_clean_hashes": [],
                    "source_spans": {},
                },
            )
            return data
    return {
        "next_pool_number": 1,
        "next_batch_number": 1,
        "consumed_raw_hashes": [],
        "pools": {},
        "batches": {},
        "committed_batches": [],
        "clean_source_state": {
            "last_source_file": None,
            "last_source_index": 0,
            "consumed_clean_hashes": [],
            "source_spans": {},
        },
    }


def save_pipeline_state(state: dict[str, Any], state_path: Path = PIPELINE_STATE_PATH) -> None:
    """Atomically write pipeline_state.json with UTF-8 encoding."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(state_path, state)
