from __future__ import annotations

import logging
import time
from typing import Any

from app.agents.base import AgentInput, AgentResult, BaseAgent
from app.agents.duplicate_detection.schemas import (
    DuplicateDetectionInput,
    DuplicateDetectionResult,
    DuplicateMatch,
    DuplicateThresholds,
)
from app.core.config import get_settings
from app.rag.retrieval import RetrievalService

logger = logging.getLogger(__name__)


def build_duplicate_detection_input(
    agent_input: AgentInput,
    triage_result: dict[str, Any] | Any | None = None,
    log_result: dict[str, Any] | Any | None = None,
) -> DuplicateDetectionInput:
    """Build normalized DuplicateDetectionInput from AgentInput and optional Triage/Log outputs."""
    component: str | None = None
    if triage_result is not None:
        if isinstance(triage_result, dict):
            comp = triage_result.get("component")
            component = comp.get("name") if isinstance(comp, dict) else (comp if isinstance(comp, str) else None)
        else:
            comp = getattr(triage_result, "component", None)
            component = getattr(comp, "name", None) if comp else None

    exception_type: str | None = None
    error_message: str | None = None
    failure_point: str | None = None
    if log_result is not None:
        if isinstance(log_result, dict):
            exc = log_result.get("exception_type") or {}
            if isinstance(exc, dict):
                exception_type = exc.get("simple_name") or exc.get("fully_qualified") or None
            error_message = log_result.get("error_message") or None
            fp = log_result.get("failure_point")
            if isinstance(fp, dict) and fp.get("file"):
                failure_point = f"{fp['file']}:{fp['line']}" if fp.get("line") else str(fp["file"])
        else:
            exc = getattr(log_result, "exception_type", None)
            if exc:
                exception_type = getattr(exc, "simple_name", None) or getattr(exc, "fully_qualified", None) or None
            error_message = getattr(log_result, "error_message", None) or None
            fp = getattr(log_result, "failure_point", None)
            if fp and getattr(fp, "file", None):
                failure_point = f"{fp.file}:{fp.line}" if getattr(fp, "line", None) else str(fp.file)

    return DuplicateDetectionInput(
        bug_id=str(agent_input.bug_id) if agent_input.bug_id is not None else "unknown",
        title=agent_input.title or "",
        description=agent_input.description or "",
        component=component,
        exception_type=exception_type,
        error_message=error_message,
        failure_point=failure_point,
        stack_trace=agent_input.stack_trace,
    )


class DuplicateDetectionAgent(BaseAgent[DuplicateDetectionResult]):
    """
    Milestone 3.2 Duplicate Detection Agent.
    Reuses the RAG embedding model (`all-MiniLM-L6-v2`) and ChromaDB collections
    (historical defects + previously submitted bugs) to classify bugs as
    'duplicate', 'related', or 'new' using configurable thresholds.
    """

    agent_name = "duplicate_detection"
    prompt_version = "v1"

    def __init__(
        self,
        retrieval_service: RetrievalService | None = None,
        duplicate_threshold: float | None = None,
        related_threshold: float | None = None,
        top_k: int | None = None,
    ) -> None:
        settings = get_settings()
        self._retrieval_service = retrieval_service
        self.duplicate_threshold = (
            float(duplicate_threshold)
            if duplicate_threshold is not None
            else float(settings.DUPLICATE_THRESHOLD)
        )
        self.related_threshold = (
            float(related_threshold)
            if related_threshold is not None
            else float(settings.RELATED_THRESHOLD)
        )
        self.top_k = max(1, int(top_k if top_k is not None else settings.DUPLICATE_TOP_K))

    def _get_retrieval_service(self) -> RetrievalService:
        if self._retrieval_service is None:
            self._retrieval_service = RetrievalService()
        return self._retrieval_service

    @staticmethod
    def build_query(dup_input: DuplicateDetectionInput) -> str:
        parts: list[str] = []
        if dup_input.title.strip():
            parts.append(dup_input.title.strip())
        if dup_input.exception_type:
            parts.append(dup_input.exception_type.strip())
        if dup_input.error_message:
            parts.append(dup_input.error_message.strip())
        if dup_input.description.strip():
            parts.append(dup_input.description.strip()[:600])
        if dup_input.stack_trace and dup_input.stack_trace.strip():
            parts.append("\n".join(dup_input.stack_trace.strip().splitlines()[:6]))
        return "\n".join(p for p in parts if p)

    @staticmethod
    def _build_match_explanation(
        dup_input: DuplicateDetectionInput,
        hit: dict[str, Any],
        sim: float,
        dup_thresh: float,
        rel_thresh: float,
    ) -> str:
        reasons: list[str] = []
        hit_comp = str(hit.get("component") or "")
        hit_err = str(hit.get("error_pattern") or "")
        if dup_input.exception_type and dup_input.exception_type.lower() in hit_err.lower():
            reasons.append(f"matching exception signature ({dup_input.exception_type})")
        if dup_input.component and hit_comp and dup_input.component.lower() == hit_comp.lower():
            reasons.append(f"same affected component ({hit_comp})")
        if sim >= dup_thresh:
            tier = "Exceeds duplicate threshold"
        elif sim >= rel_thresh:
            tier = "Exceeds related threshold"
        else:
            tier = "Weak partial overlap below related threshold"
        reason_detail = f" sharing {', '.join(reasons)}" if reasons else ""
        return f"{tier} ({sim:.2f}){reason_detail}."

    def analyze(self, dup_input: DuplicateDetectionInput) -> AgentResult[DuplicateDetectionResult]:
        start_t = time.perf_counter()
        thresholds = DuplicateThresholds(
            duplicate=round(self.duplicate_threshold, 4),
            related=round(self.related_threshold, 4),
        )

        if dup_input.is_empty:
            out = DuplicateDetectionResult(
                bug_id=dup_input.bug_id,
                status="new",
                matches=[],
                thresholds=thresholds,
                reasoning="Empty bug input provided; classified as 'new' with no similarity matches.",
            )
            return AgentResult(
                agent_name=self.agent_name,
                status="skipped",
                output=out,
                warnings=["EMPTY_INPUT"],
                error=None,
                duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
                provenance={"method": "embedding", "kb_count": 0},
            )

        svc = self._get_retrieval_service()
        warnings: list[str] = []

        # Check empty knowledge base
        try:
            total_count = svc.get_total_defect_chunks_count()
        except Exception as exc:
            logger.warning("DuplicateDetectionAgent failed checking KB count: %s", exc)
            total_count = 0

        if total_count == 0:
            out = DuplicateDetectionResult(
                bug_id=dup_input.bug_id,
                status="new",
                matches=[],
                thresholds=thresholds,
                reasoning="Knowledge base is currently empty; classified as 'new' with zero matches.",
            )
            return AgentResult(
                agent_name=self.agent_name,
                status="ok",
                output=out,
                warnings=["EMPTY_KNOWLEDGE_BASE"],
                error=None,
                duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
                provenance={"method": "embedding", "kb_count": 0},
            )

        query = self.build_query(dup_input)
        try:
            hits = svc.search_defects(
                query=query,
                top_k=self.top_k,
                exclude_bug_id=dup_input.bug_id,
                include_submitted=True,
            )
        except Exception as exc:
            logger.warning("Embedding / ChromaDB similarity search failed: %s", exc)
            warnings.append(f"EMBEDDING_SEARCH_FAILED: {type(exc).__name__}")
            out = DuplicateDetectionResult(
                bug_id=dup_input.bug_id,
                status="new",
                matches=[],
                thresholds=thresholds,
                reasoning=f"Semantic similarity search failed ({type(exc).__name__}); safely defaulted to 'new'.",
            )
            return AgentResult(
                agent_name=self.agent_name,
                status="partial",
                output=out,
                warnings=warnings,
                error=None,
                duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
                provenance={"method": "error_fallback", "kb_count": total_count},
            )

        if not hits:
            out = DuplicateDetectionResult(
                bug_id=dup_input.bug_id,
                status="new",
                matches=[],
                thresholds=thresholds,
                reasoning="No similar historical or previously submitted bugs were found in ChromaDB; classified as 'new'.",
            )
            return AgentResult(
                agent_name=self.agent_name,
                status="ok",
                output=out,
                warnings=warnings,
                error=None,
                duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
                provenance={"method": "embedding", "kb_count": total_count},
            )

        matches: list[DuplicateMatch] = []
        for hit in hits:
            hit_id = str(hit.get("bug_id") or hit.get("id") or "").strip()
            # Extra defense-in-depth self-exclusion check
            if not hit_id or hit_id in {dup_input.bug_id, f"submitted-{dup_input.bug_id}"}:
                continue
            sim = round(max(0.0, min(1.0, float(hit.get("similarity", 0.0)))), 4)
            matches.append(
                DuplicateMatch(
                    bug_id=hit_id,
                    similarity=sim,
                    summary=str(hit.get("summary") or "Untitled defect"),
                    component=str(hit.get("component") or "Unknown"),
                    error_info=str(hit.get("error_pattern") or ""),
                    root_cause=hit.get("root_cause") or None,
                    resolution=hit.get("resolution") or None,
                    explanation=self._build_match_explanation(
                        dup_input, hit, sim, self.duplicate_threshold, self.related_threshold
                    ),
                )
            )

        matches.sort(key=lambda m: m.similarity, reverse=True)
        top_sim = matches[0].similarity if matches else 0.0

        if top_sim >= self.duplicate_threshold:
            status = "duplicate"
            reasoning = (
                f"Classified as 'duplicate': top match {matches[0].bug_id} achieved similarity "
                f"{top_sim:.2f} (>= duplicate threshold {self.duplicate_threshold:.2f})."
            )
        elif top_sim >= self.related_threshold:
            status = "related"
            reasoning = (
                f"Classified as 'related': top match {matches[0].bug_id} achieved similarity "
                f"{top_sim:.2f} (between related {self.related_threshold:.2f} and duplicate {self.duplicate_threshold:.2f})."
            )
        else:
            status = "new"
            reasoning = (
                f"Classified as 'new': highest similarity {top_sim:.2f} is below related threshold "
                f"{self.related_threshold:.2f}."
            )

        out = DuplicateDetectionResult(
            bug_id=dup_input.bug_id,
            status=status,
            matches=matches,
            thresholds=thresholds,
            reasoning=reasoning,
        )
        return AgentResult(
            agent_name=self.agent_name,
            status="ok",
            output=out,
            warnings=warnings,
            error=None,
            duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
            provenance={"method": "embedding", "kb_count": total_count, "matches_found": len(matches)},
        )

    def run(
        self,
        input_data: AgentInput | DuplicateDetectionInput,
        triage_result: dict[str, Any] | Any | None = None,
        log_result: dict[str, Any] | Any | None = None,
    ) -> AgentResult[DuplicateDetectionResult]:
        if isinstance(input_data, DuplicateDetectionInput):
            return self.analyze(input_data)
        dup_input = build_duplicate_detection_input(
            input_data, triage_result=triage_result, log_result=log_result
        )
        return self.analyze(dup_input)

    def _execute(self, input_data: AgentInput, start_time: float) -> AgentResult[DuplicateDetectionResult]:
        return self.analyze(build_duplicate_detection_input(input_data))
