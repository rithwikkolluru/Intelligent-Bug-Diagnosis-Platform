from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class KBEvidence(BaseModel):
    """Historical defect evidence retrieved verbatim from the ChromaDB knowledge base."""

    bug_id: str = Field(..., description="Historical defect identifier from ChromaDB")
    summary: str = Field(..., description="Historical defect summary")
    component: str = Field(..., description="Affected component of historical defect")
    error_pattern: str = Field(..., description="Observed exception/error pattern")
    resolution: str = Field(..., description="How the historical defect was resolved")
    similarity: float = Field(..., ge=0.0, le=1.0, description="Semantic cosine similarity score [0-1]")


class RootCauseHypothesis(BaseModel):
    """A single ranked root cause hypothesis with strict separation of KB evidence and agent reasoning."""

    root_cause: str = Field(..., description="Clear technical statement of the hypothesized root cause")
    confidence: float = Field(..., ge=0.0, le=1.0, description="Hypothesis confidence score [0-1]")
    kb_evidence: list[KBEvidence] = Field(
        default_factory=list,
        description="Supporting historical defects retrieved from ChromaDB (never invented)",
    )
    agent_reasoning: str = Field(
        ...,
        description="Agent's own causal analysis explaining how signals and evidence support this hypothesis",
    )


class RootCauseResult(BaseModel):
    """Canonical validated output schema for the M3.1 Root Cause Agent."""

    bug_id: str = Field(..., description="Identifier of the analyzed bug")
    hypotheses: list[RootCauseHypothesis] = Field(
        default_factory=list,
        description="Ranked list of root cause hypotheses",
    )
    overall_confidence: float = Field(..., ge=0.0, le=1.0, description="Overall root cause analysis confidence [0-1]")
    status: Literal["ok", "insufficient_evidence", "error"] = Field(
        ...,
        description="ok | insufficient_evidence | error",
    )


class RootCauseInput(BaseModel):
    """Normalized downstream input passed to the Root Cause Agent after Triage & Log Analysis."""

    bug_id: str = Field(default="unknown", description="Bug identifier")
    bug_description: str = Field(default="", description="Bug description / summary")
    title: str = Field(default="", description="Optional bug title")
    severity: str | None = Field(default=None, description="Assigned severity from Triage Agent")
    affected_component: str | None = Field(default=None, description="Affected component from Triage Agent")
    exception_type: str | None = Field(default=None, description="Exception type from Log Analysis Agent")
    error_message: str | None = Field(default=None, description="Error message from Log Analysis Agent")
    failure_point: str | None = Field(default=None, description="Failure point ('file:line in method') from Log Analysis Agent")
    code_path: list[str] = Field(default_factory=list, description="Execution code path frames from Log Analysis Agent")
    stack_trace: str | None = Field(default=None, description="Optional raw stack trace")

    @property
    def is_empty(self) -> bool:
        return not any([
            self.bug_description.strip(),
            self.title.strip(),
            (self.exception_type or "").strip(),
            (self.error_message or "").strip(),
            (self.failure_point or "").strip(),
            bool(self.code_path),
            (self.stack_trace or "").strip(),
        ])


class _LLMHypothesisDraft(BaseModel):
    """Internal LLM generation schema referencing real KB bug IDs only (never raw fabricated evidence)."""

    root_cause: str = Field(..., min_length=5)
    confidence: float = Field(..., ge=0.0, le=1.0)
    cited_bug_ids: list[str] = Field(default_factory=list)
    agent_reasoning: str = Field(..., min_length=5)


class _LLMRootCauseDraft(BaseModel):
    """Internal structured output envelope requested from the LLM."""

    hypotheses: list[_LLMHypothesisDraft] = Field(default_factory=list, min_length=1, max_length=5)
    overall_confidence: float = Field(..., ge=0.0, le=1.0)
