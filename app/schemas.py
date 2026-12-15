"""Request validation.

Strict on purpose: malformed input must get a 4xx and never reach the database.
- unknown fields are rejected (including a "company" field: scope comes from the token)
- revision must be a JSON integer >= 1 (no "1", no 1.0, no true)
- upsert needs supplier/visibility/excerpt; withdraw must omit them
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BUSINESS_FIELDS = ("supplier", "visibility", "excerpt")
PG_BIGINT_MAX = 2**63 - 1


def _no_nul(v: str | None) -> str | None:
    # Postgres text columns cannot store NUL; reject instead of failing later.
    if v is not None and "\x00" in v:
        raise ValueError("must not contain NUL characters")
    return v


class EventIn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    event_id: str = Field(min_length=1, max_length=256)
    document_id: str = Field(min_length=1, max_length=256)
    revision: int = Field(ge=1, le=PG_BIGINT_MAX)
    operation: Literal["upsert", "withdraw"]
    supplier: str | None = Field(default=None, max_length=512)
    visibility: Literal["operations", "finance"] | None = None
    excerpt: str | None = Field(default=None, max_length=32_000)

    _nul = field_validator("event_id", "document_id", "supplier", "excerpt")(_no_nul)

    @field_validator("event_id", "document_id")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @model_validator(mode="after")
    def _operation_fields(self) -> "EventIn":
        if self.operation == "upsert":
            missing = [f for f in BUSINESS_FIELDS if getattr(self, f) is None]
            if missing:
                raise ValueError(f"upsert requires {', '.join(missing)}")
            if not self.supplier.strip():
                raise ValueError("supplier must be a non-empty string")
            if self.excerpt == "":
                raise ValueError("excerpt must be a non-empty string")
        else:
            present = [f for f in BUSINESS_FIELDS if f in self.model_fields_set]
            if present:
                raise ValueError(f"withdraw must omit {', '.join(present)}")
        return self

    def canonical(self) -> dict:
        """The event exactly as sent (only fields present), for retry comparison.

        Stored as jsonb, so key order never matters.
        """
        return self.model_dump(exclude_unset=True)

    def business(self) -> dict:
        """Fields that define a revision's content."""
        return {
            "operation": self.operation,
            "supplier": self.supplier,
            "visibility": self.visibility,
            "excerpt": self.excerpt,
        }


class AnswerIn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    supplier: str = Field(min_length=1, max_length=512)
    question: str = Field(min_length=1, max_length=1000)

    _nul = field_validator("supplier", "question")(_no_nul)
