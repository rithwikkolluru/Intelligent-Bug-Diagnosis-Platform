from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class DuplicateThresholds(BaseModel):
    """Configurable similarity thresholds used for duplicate classification."""

    duplicate: float = Field(..., ge=0.0, le=1.0)
    related: float = Field(..., ge=0.0, le=1.0)


class DuplicateMatch(BaseModel):
    """A ranked candidate duplicate or related defect from ChromaDB."""

    bug_id: str = Field(..., description="Matched historical or submitted bug identifier")
    similarity: float = Field(..., ge=0.0, le=1.0, description="Cosine similarity score [0-1]")
    summary: str = Field(..., description="Short summary/title of the matched bug")
    component: str = Field(default="Unknown", description="Component of the matched bug")
    error_info: str = Field(default="", description="Exception type / error pattern info")
    root_cause: str | None = Field(default=None, description="Known or inferred root cause where available")
    resolution: str | None = Field(default=None, description="Historical resolution summary where available")
    explanation: str = Field(..., description="Short explanation of why this bug is a possible duplicate or related")


class DuplicateDetectionResult(BaseModel):
    """Canonical output schema for the M3.2 Duplicate Detection Agent."""

    bug_id: str = Field(..., description="Submitted bug identifier")
    status: Literal["duplicate", "related", "new"] = Field(
        ...,
        description="Classification based on configurable duplicate/related thresholds",
    )
    matches: list[DuplicateMatch] = Field(
        default_factory=list,
        description="Top semantic matches ranked descending by similarity",
    )
    thresholds: DuplicateThresholds
    reasoning: str = Field(
        default="",
        description="Short agent reasoning explaining the classification",
    )


class DuplicateDetectionInput(BaseModel):
    """Normalized input for the Duplicate Detection Agent."""

    bug_id: str = Field(default="unknown")
    title: str = Field(default="")
    description: str = Field(default="")
    component: str | None = Field(default=None)
    exception_type: str | None = Field(default=None)
    error_message: str | None = Field(default=None)
    failure_point: str | None = Field(default=None)
    stack_trace: str | None = Field(default=None)

    @property
    def is_empty(self) -> bool:
        return not any([
            self.title.strip(),
            self.description.strip(),
            (self.exception_type or "").strip(),
            (self.error_message or "").strip(),
            (self.stack_trace or "").strip(),
        ])
