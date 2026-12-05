"""Input validation for draft quotes coming from the extraction team."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DraftLine(BaseModel):
    model_config = ConfigDict(extra="allow")

    line: int = Field(ge=1)
    part_number: str = Field(min_length=1)
    description: str = ""
    quantity: int = Field(gt=0)
    unit: str = ""
    extraction_confidence: float | None = Field(default=None, ge=0, le=1)


class Draft(BaseModel):
    model_config = ConfigDict(extra="allow")

    draft_id: str = Field(min_length=1)
    rfq_id: str = Field(min_length=1)
    customer_id: str = Field(min_length=1)
    created_at: str
    prepared_by: str | None = None
    proposed_discount_pct: float = Field(default=0, ge=0, le=100)
    lines: list[DraftLine] = Field(min_length=1)

    @field_validator("created_at")
    @classmethod
    def _has_offset(cls, value: str) -> str:
        if datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("created_at must include a UTC offset")
        return value

    @field_validator("lines")
    @classmethod
    def _unique_line_numbers(cls, lines: list[DraftLine]) -> list[DraftLine]:
        numbers = [ln.line for ln in lines]
        if len(numbers) != len(set(numbers)):
            raise ValueError("line numbers must be unique")
        return lines


def validate_drafts(raw: list[dict]) -> list[dict]:
    """Validate and return plain dicts (the rest of the service works on dicts)."""
    return [Draft.model_validate(d).model_dump() for d in raw]
