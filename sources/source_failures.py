"""Classify source failures without modifying the append-only ledger."""

from __future__ import annotations

import re

COOLDOWN_DAYS = {
    "access-denied": 14,
    "transport": 1,
    "extraction": 7,
    "insufficient-evidence": 7,
    "planning": 0,
}


def classify(reason: str, status: int | None = None, *, legacy: bool = False) -> str:
    """Trust a denial only from the broker or the old broker-generated prefix."""
    reason = reason.lower().strip()
    if re.search(r"mismatch|wrong (topic|source|paper)|does not match|not about", reason):
        return "planning"
    if status in (401, 403, 451) or (
        legacy and re.fullmatch(r"primary-fetch-failed: http (401|403|451)", reason)
    ):
        return "access-denied"
    if status in (202, 204) or re.search(
        r"stub|redirect|extraction|no text|empty|javascript|no content|no document|truncated", reason
    ):
        return "extraction"
    if status or re.search(r"fetch-failed|timeout|timed out|dns|connection|http [45]\d\d", reason):
        return "transport"
    return "insufficient-evidence"
