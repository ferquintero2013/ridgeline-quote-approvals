"""Specialist review flags: things a person must look at before the quote moves on."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Flag:
    line: int | None  # the draft's own line number; None means the whole quote
    reason: str

    def to_dict(self) -> dict:
        return {"line": self.line, "reason": self.reason}


def sort_flags(flags: list[Flag]) -> list[Flag]:
    """Stable, readable order: whole-quote flags first, then by line, then by reason."""
    return sorted(set(flags), key=lambda f: (f.line is not None, f.line or 0, f.reason))
