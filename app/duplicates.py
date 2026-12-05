"""Duplicate draft detection (approval policy rule 11).

A draft is a duplicate when an earlier draft has the same `rfq_id` and the same lines
(part, quantity, unit; order and descriptions ignored) and arrived within the window
(0 < created_at difference <= 24h). Reprocessing the same `draft_id` is idempotent: a
draft never matches itself.
"""
from __future__ import annotations

from collections import Counter
from typing import Iterable

from app.clock import hours_between, parse_timestamp


def line_signature(draft: dict) -> Counter:
    return Counter(
        (ln["part_number"].strip().upper(), int(ln["quantity"]), (ln.get("unit") or "").strip().upper())
        for ln in draft["lines"]
    )


def find_duplicate(draft: dict, earlier: Iterable[dict], window_hours: float) -> str | None:
    """Return the draft_id of the original this draft duplicates, or None."""
    created = parse_timestamp(draft["created_at"])
    signature = line_signature(draft)
    matches = []
    for other in earlier:
        if other["draft_id"] == draft["draft_id"] or other["rfq_id"] != draft["rfq_id"]:
            continue
        other_created = parse_timestamp(other["created_at"])
        if not 0 < hours_between(other_created, created) <= window_hours:
            continue
        if line_signature(other) == signature:
            matches.append((other_created, other["draft_id"]))
    return min(matches)[1] if matches else None
