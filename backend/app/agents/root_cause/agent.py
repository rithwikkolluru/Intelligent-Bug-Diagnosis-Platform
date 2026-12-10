from __future__ import annotations

import logging
import time
from typing import Any

from app.agents.base import AgentInput, AgentResult, BaseAgent, sanitize_and_prepare_content
from app.agents.prompt_registry import get_prompt_registry
from app.agents.root_cause.schemas import (
    KBEvidence,
    RootCauseHypothesis,
    RootCauseInput,
    RootCauseResult,
    _LLMRootCauseDraft,
)
from app.core.config import settings
from app.llm.client import LLMClient, get_llm_client
from app.llm.exceptions import LLMUnavailableError
from app.rag.retrieval import RetrievalService

logger = logging.getLogger(__name__)

_UNSET: Any = object()

STRONG_SIMILARITY_THRESHOLD = 0.40
MIN_ATTACH_SIMILARITY = 0.15


def build_root_cause_input(
    agent_input: AgentInput,
    triage_result: dict[str, Any] | Any | None = None,
    log_result: dict[str, Any] | Any | None = None,
) -> RootCauseInput:
    """Construct a normalized RootCauseInput from AgentInput and upstream Triage + Log Analysis outputs."""
    severity: str | None = None
    affected_component: str | None = None

    if triage_result is not None:
        if isinstance(triage_result, dict):
            severity = triage_result.get("severity")
            comp = triage_result.get("component")
            if isinstance(comp, dict):
                affected_component = comp.get("name")
            elif isinstance(comp, str):
                affected_component = comp
        else:
            sev = getattr(triage_result, "severity", None)
            severity = sev.value if hasattr(sev, "value") else (str(sev) if sev else None)
            comp = getattr(triage_result, "component", None)
            affected_component = getattr(comp, "name", None) if comp else None

    exception_type: str | None = None
    error_message: str | None = None
    failure_point: str | None = None
    code_path: list[str] = []

    if log_result is not None:
        if isinstance(log_result, dict):
            exc = log_result.get("exception_type") or {}
            if isinstance(exc, dict):
                exception_type = exc.get("simple_name") or exc.get("fully_qualified") or None
            error_message = log_result.get("error_message") or None
            fp = log_result.get("failure_point")
            if isinstance(fp, dict):
                parts = []
                if fp.get("file"):
                    parts.append(f"{fp['file']}:{fp['line']}" if fp.get("line") else str(fp["file"]))
                if fp.get("method"):
                    parts.append(f"in {fp['method']}")
                failure_point = " ".join(parts) if parts else None
            for frame in log_result.get("code_path") or []:
                if isinstance(frame, dict):
                    f_file = frame.get("file") or "<unknown>"
                    f_line = f":{frame['line']}" if frame.get("line") else ""
                    f_method = f" in {frame['method']}" if frame.get("method") else ""
                    code_path.append(f"{f_file}{f_line}{f_method}")
                elif isinstance(frame, str):
                    code_path.append(frame)
        else:
            exc = getattr(log_result, "exception_type", None)
            if exc:
                exception_type = getattr(exc, "simple_name", None) or getattr(exc, "fully_qualified", None) or None
            error_message = getattr(log_result, "error_message", None) or None
            fp = getattr(log_result, "failure_point", None)
            if fp:
                parts = []
                if getattr(fp, "file", None):
                    parts.append(f"{fp.file}:{fp.line}" if getattr(fp, "line", None) else str(fp.file))
                if getattr(fp, "method", None):
                    parts.append(f"in {fp.method}")
                failure_point = " ".join(parts) if parts else None
            for frame in getattr(log_result, "code_path", None) or []:
                f_file = getattr(frame, "file", None) or "<unknown>"
                f_line = f":{getattr(frame, 'line', None)}" if getattr(frame, "line", None) else ""
                f_method = f" in {getattr(frame, 'method', None)}" if getattr(frame, "method", None) else ""
                code_path.append(f"{f_file}{f_line}{f_method}")

    bug_id_str = str(agent_input.bug_id) if agent_input.bug_id is not None else "unknown"
    desc = (agent_input.description or "").strip()
    if not desc and agent_input.title:
        desc = agent_input.title.strip()

    return RootCauseInput(
        bug_id=bug_id_str,
        bug_description=desc,
        title=agent_input.title or "",
        severity=severity,
        affected_component=affected_component,
        exception_type=exception_type,
        error_message=error_message,
        failure_point=failure_point,
        code_path=code_path,
        stack_trace=agent_input.stack_trace,
    )


def _clamp_conf(val: float) -> float:
    return round(max(0.0, min(1.0, float(val))), 4)


class RootCauseAgent(BaseAgent[RootCauseResult]):
    """
    Milestone 3.1 Root Cause Agent.
    Runs downstream of Triage and Log Analysis agents, retrieves similar historical defects
    from ChromaDB via semantic RAG, and produces evidence-grounded root cause hypotheses
    keeping KB evidence and agent reasoning strictly separated.
    """

    agent_name = "root_cause"
    prompt_version = "v1"

    def __init__(
        self,
        llm_client: Any = _UNSET,
        retrieval_service: RetrievalService | None = None,
        top_k: int = 5,
        fallback_on_llm_error: bool = True,
    ) -> None:
        self._llm_client = llm_client
        self._retrieval_service = retrieval_service
        self._top_k = max(1, top_k)
        self._fallback_on_llm_error = fallback_on_llm_error

    def _get_client(self) -> LLMClient | None:
        if self._llm_client is None:
            return None
        if self._llm_client is not _UNSET:
            return self._llm_client
        provider = getattr(settings, "LLM_PROVIDER", "none") or "none"
        if provider.lower().strip() in ("none", ""):
            return None
        try:
            return get_llm_client()
        except LLMUnavailableError:
            return None

    def _get_retrieval_service(self) -> RetrievalService:
        if self._retrieval_service is None:
            self._retrieval_service = RetrievalService()
        return self._retrieval_service

    @staticmethod
    def build_rag_query(rc_input: RootCauseInput) -> str:
        """Build a rich semantic search query from upstream bug, triage, and log signals."""
        parts: list[str] = []
        if rc_input.exception_type:
            parts.append(rc_input.exception_type)
        if rc_input.error_message:
            parts.append(rc_input.error_message)
        if rc_input.failure_point:
            parts.append(rc_input.failure_point)
        if rc_input.affected_component and rc_input.affected_component.lower() != "general:unknown":
            parts.append(rc_input.affected_component)
        if rc_input.title:
            parts.append(rc_input.title)
        if rc_input.bug_description:
            parts.append(rc_input.bug_description[:500])
        if rc_input.code_path:
            parts.append(" ".join(rc_input.code_path[:3]))
        elif rc_input.stack_trace:
            trace_head = " ".join(rc_input.stack_trace.splitlines()[:3])
            parts.append(trace_head)
        return " | ".join(p.strip() for p in parts if p and p.strip())

    def _retrieve_evidence(
        self,
        rc_input: RootCauseInput,
        warnings: list[str],
    ) -> tuple[list[KBEvidence], str]:
        """
        Query ChromaDB and classify retrieval quality: 'strong' | 'weak' | 'empty'.
        Never invents or alters retrieved evidence.
        """
        query = self.build_rag_query(rc_input)
        if not query:
            warnings.append("EMPTY_RAG_QUERY")
            return [], "empty"

        try:
            svc = self._get_retrieval_service()
            hits = svc.search_defects(
                query=query,
                top_k=self._top_k,
                exclude_bug_id=rc_input.bug_id,
            )
        except Exception as exc:
            logger.warning("RAG retrieval failed in RootCauseAgent: %s", exc)
            warnings.append(f"RAG_RETRIEVAL_FAILED: {type(exc).__name__}")
            return [], "empty"

        if not hits:
            warnings.append("RAG_EMPTY_RETRIEVAL: No historical defects found in ChromaDB.")
            return [], "empty"

        evidence_list: list[KBEvidence] = []
        for hit in hits:
            sim = _clamp_conf(hit.get("similarity", 0.0))
            if sim < MIN_ATTACH_SIMILARITY:
                continue
            evidence_list.append(
                KBEvidence(
                    bug_id=str(hit.get("bug_id") or hit.get("id") or "UNKNOWN"),
                    summary=str(hit.get("summary") or "").strip() or "No summary recorded",
                    component=str(hit.get("component") or "Unknown").strip() or "Unknown",
                    error_pattern=str(hit.get("error_pattern") or hit.get("summary") or "Unknown pattern").strip(),
                    resolution=str(hit.get("resolution") or "fixed").strip() or "fixed",
                    similarity=sim,
                )
            )

        if not evidence_list:
            warnings.append("RAG_WEAK_RETRIEVAL: All retrieved defects fell below similarity floor.")
            return [], "empty"

        max_sim = max(ev.similarity for ev in evidence_list)
        if max_sim < STRONG_SIMILARITY_THRESHOLD:
            warnings.append(
                f"RAG_WEAK_RETRIEVAL: Top historical match similarity ({max_sim:.2f}) is below threshold ({STRONG_SIMILARITY_THRESHOLD:.2f})."
            )
            return evidence_list, "weak"

        return evidence_list, "strong"

    def analyze(self, rc_input: RootCauseInput) -> AgentResult[RootCauseResult]:
        """Execute Root Cause analysis directly from a normalized RootCauseInput."""
        start_t = time.perf_counter()

        if rc_input.is_empty:
            empty_out = RootCauseResult(
                bug_id=rc_input.bug_id or "unknown",
                hypotheses=[],
                overall_confidence=0.0,
                status="error",
            )
            return AgentResult(
                agent_name=self.agent_name,
                status="failed",
                output=empty_out,
                warnings=["INVALID_INPUT"],
                error={"code": "INVALID_INPUT", "message": "Root cause analysis input contains no diagnostic content."},
                duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
                provenance={"method": "rule", "prompt_version": self.prompt_version},
            )

        try:
            return self._execute_root_cause(rc_input, start_t)
        except Exception as exc:
            logger.exception("RootCauseAgent failed unexpectedly: %s", exc)
            err_out = RootCauseResult(
                bug_id=rc_input.bug_id or "unknown",
                hypotheses=[],
                overall_confidence=0.0,
                status="error",
            )
            return AgentResult(
                agent_name=self.agent_name,
                status="failed",
                output=err_out,
                warnings=[],
                error={"code": exc.__class__.__name__, "message": str(exc)},
                duration_ms=round((time.perf_counter() - start_t) * 1000.0, 2),
                provenance={"method": "error", "prompt_version": self.prompt_version},
            )

    def run(
        self,
        input_data: AgentInput | RootCauseInput,
        triage_result: dict[str, Any] | Any | None = None,
        log_result: dict[str, Any] | Any | None = None,
    ) -> AgentResult[RootCauseResult]:
        """Accept either RootCauseInput or AgentInput + optional triage/log outputs."""
        if isinstance(input_data, RootCauseInput):
            return self.analyze(input_data)
        rc_input = build_root_cause_input(input_data, triage_result=triage_result, log_result=log_result)
        return self.analyze(rc_input)

    def _execute(self, input_data: AgentInput, start_time: float) -> AgentResult[RootCauseResult]:
        rc_input = build_root_cause_input(input_data)
        return self._execute_root_cause(rc_input, start_time)

    def _execute_root_cause(self, rc_input: RootCauseInput, start_t: float) -> AgentResult[RootCauseResult]:
        warnings: list[str] = []

        # Step 1: Retrieve top-k historical defects from ChromaDB
        kb_evidence_all, retrieval_quality = self._retrieve_evidence(rc_input, warnings)
        evidence_by_id = {ev.bug_id: ev for ev in kb_evidence_all}

        # Step 2: Check LLM client availability
        client = self._get_client()
        if client is None:
            result = self._build_deterministic_result(rc_input, kb_evidence_all, retrieval_quality)
            warnings.append("LLM client not configured; operating in deterministic RAG + heuristic root-cause mode.")
            elapsed_ms = round((time.perf_counter() - start_t) * 1000.0, 2)
            return AgentResult(
                agent_name=self.agent_name,
                status="ok" if result.status != "error" else "failed",
                output=result,
                warnings=warnings,
                error=None,
                duration_ms=elapsed_ms,
                provenance={
                    "method": "rule",
                    "provider": "none",
                    "model": "none",
                    "retrieval_quality": retrieval_quality,
                    "kb_hits": len(kb_evidence_all),
                    "prompt_version": self.prompt_version,
                    "cache_hit": False,
                },
            )

        # Step 3: Prepare LLM Prompt with sanitized untrusted report + real KB evidence
        registry = get_prompt_registry()
        try:
            system_prompt = registry.get_prompt("root_cause", self.prompt_version)
        except FileNotFoundError:
            system_prompt = (
                "You are a Root Cause Analysis Specialist. Output valid JSON strictly complying with the schema. "
                "Never invent historical bug IDs."
            )

        raw_report = (
            f"Bug ID: {rc_input.bug_id}\n"
            f"Title: {rc_input.title}\n"
            f"Description: {rc_input.bug_description}\n"
            f"Severity: {rc_input.severity or 'Unknown'}\n"
            f"Affected Component: {rc_input.affected_component or 'Unknown'}\n"
            f"Exception Type: {rc_input.exception_type or 'None'}\n"
            f"Error Message: {rc_input.error_message or 'None'}\n"
            f"Failure Point: {rc_input.failure_point or 'Unknown'}\n"
            f"Code Path:\n" + ("\n".join(rc_input.code_path[:10]) if rc_input.code_path else "None")
        )
        safe_report, prep_warnings = sanitize_and_prepare_content(raw_report)
        warnings.extend(prep_warnings)

        if kb_evidence_all:
            kb_block = "\n".join(
                f"- bug_id={ev.bug_id} | similarity={ev.similarity:.2f} | component={ev.component} | "
                f"summary={ev.summary} | error_pattern={ev.error_pattern} | resolution={ev.resolution}"
                for ev in kb_evidence_all
            )
        else:
            kb_block = "NONE (Empty retrieval from ChromaDB — DO NOT invent any bug_id citations; set cited_bug_ids=[])"

        user_prompt = (
            f"{safe_report}\n\n"
            f"Retrieval Quality Assessment: {retrieval_quality.upper()}\n"
            f"Retrieved Historical Defects from ChromaDB:\n{kb_block}\n\n"
            f"Generate 1 to 3 ranked root cause hypotheses grounded in these signals. "
            f"Cite ONLY valid bug_id values listed above in 'cited_bug_ids' (or [] if none match)."
        )

        # Step 4: Call LLM structured generation
        try:
            llm_resp = client.generate_structured(
                system_prompt=system_prompt,
                user_content=user_prompt,
                response_model=_LLMRootCauseDraft,
                prompt_version=self.prompt_version,
                temperature=0.0,
            )
            draft = llm_resp.data

            hypotheses: list[RootCauseHypothesis] = []
            for h in draft.hypotheses:
                # Strict anti-fabrication filter: only attach authentic ChromaDB hits
                bound_evidence: list[KBEvidence] = []
                for cid in h.cited_bug_ids:
                    if cid in evidence_by_id and all(existing.bug_id != cid for existing in bound_evidence):
                        bound_evidence.append(evidence_by_id[cid])

                # When retrieval is strong/weak and LLM cited nothing, bind matching top evidence if helpful
                if not bound_evidence and retrieval_quality == "strong" and len(hypotheses) == 0:
                    bound_evidence = kb_evidence_all[:2]

                conf = _clamp_conf(h.confidence)
                reasoning = h.agent_reasoning.strip()

                if retrieval_quality == "empty":
                    bound_evidence = []
                    conf = min(conf, 0.45)
                    if "empty" not in reasoning.lower() and "no historical" not in reasoning.lower():
                        reasoning += " (Note: Knowledge base retrieval returned no matching historical defects; confidence lowered.)"
                elif retrieval_quality == "weak":
                    conf = min(conf, 0.55)
                    if "weak" not in reasoning.lower() and "low similarity" not in reasoning.lower():
                        reasoning += " (Note: Retrieved historical defect matches had weak similarity; confidence lowered.)"

                hypotheses.append(
                    RootCauseHypothesis(
                        root_cause=h.root_cause.strip(),
                        confidence=round(conf, 2),
                        kb_evidence=bound_evidence,
                        agent_reasoning=reasoning,
                    )
                )

            hypotheses.sort(key=lambda item: item.confidence, reverse=True)
            overall_conf = _clamp_conf(draft.overall_confidence)
            if retrieval_quality == "empty":
                overall_conf = min(overall_conf, 0.45)
            elif retrieval_quality == "weak":
                overall_conf = min(overall_conf, 0.55)

            status_val: str = "ok" if retrieval_quality == "strong" else "insufficient_evidence"
            final_output = RootCauseResult(
                bug_id=rc_input.bug_id,
                hypotheses=hypotheses,
                overall_confidence=round(overall_conf, 2),
                status=status_val,  # type: ignore[arg-type]
            )
            elapsed_ms = round((time.perf_counter() - start_t) * 1000.0, 2)
            return AgentResult(
                agent_name=self.agent_name,
                status="ok",
                output=final_output,
                warnings=warnings,
                error=None,
                duration_ms=elapsed_ms,
                provenance={
                    "method": "hybrid" if kb_evidence_all else "llm",
                    "provider": llm_resp.provider,
                    "model": llm_resp.model,
                    "retrieval_quality": retrieval_quality,
                    "kb_hits": len(kb_evidence_all),
                    "prompt_version": self.prompt_version,
                    "cache_hit": llm_resp.cache_hit,
                },
            )
        except Exception as exc:
            logger.warning("LLM root cause generation failed (%s: %s)", type(exc).__name__, exc)
            if not self._fallback_on_llm_error:
                elapsed_ms = round((time.perf_counter() - start_t) * 1000.0, 2)
                err_output = RootCauseResult(
                    bug_id=rc_input.bug_id,
                    hypotheses=[],
                    overall_confidence=0.0,
                    status="error",
                )
                return AgentResult(
                    agent_name=self.agent_name,
                    status="failed",
                    output=err_output,
                    warnings=warnings + [f"LLM_ROOT_CAUSE_FAILED_{type(exc).__name__}"],
                    error={"code": type(exc).__name__, "message": str(exc)},
                    duration_ms=elapsed_ms,
                    provenance={
                        "method": "error",
                        "retrieval_quality": retrieval_quality,
                        "kb_hits": len(kb_evidence_all),
                        "prompt_version": self.prompt_version,
                    },
                )

            warnings.append(f"LLM root cause failed ({type(exc).__name__}: {exc}); fallen back to RAG + rule baseline.")
            fallback_output = self._build_deterministic_result(rc_input, kb_evidence_all, retrieval_quality)
            elapsed_ms = round((time.perf_counter() - start_t) * 1000.0, 2)
            return AgentResult(
                agent_name=self.agent_name,
                status="ok",
                output=fallback_output,
                warnings=warnings,
                error=None,
                duration_ms=elapsed_ms,
                provenance={
                    "method": "rule",
                    "provider": "none",
                    "model": "fallback",
                    "retrieval_quality": retrieval_quality,
                    "kb_hits": len(kb_evidence_all),
                    "prompt_version": self.prompt_version,
                    "cache_hit": False,
                },
            )

    def _build_deterministic_result(
        self,
        rc_input: RootCauseInput,
        kb_evidence_all: list[KBEvidence],
        retrieval_quality: str,
    ) -> RootCauseResult:
        """
        Deterministic root cause hypothesis synthesizer combining runtime exception/log signals
        and retrieved ChromaDB historical defects. Strictly separates KB evidence from agent reasoning.
        """
        combined = " ".join([
            rc_input.title,
            rc_input.bug_description,
            rc_input.exception_type or "",
            rc_input.error_message or "",
            rc_input.failure_point or "",
            rc_input.affected_component or "",
            " ".join(rc_input.code_path),
        ]).lower()

        loc_clause = f" at {rc_input.failure_point}" if rc_input.failure_point else ""
        comp_clause = f" in component {rc_input.affected_component}" if rc_input.affected_component else ""
        exc_label = rc_input.exception_type or "unhandled runtime exception"

        primary_cause, secondary_causes = self._infer_causal_hypotheses(
            combined=combined,
            exc_label=exc_label,
            loc_clause=loc_clause,
            comp_clause=comp_clause,
            rc_input=rc_input,
        )

        # Compute base confidence calibrated by evidence strength & signal richness
        has_concrete_signals = bool(rc_input.exception_type or rc_input.failure_point)
        if retrieval_quality == "strong":
            top_sim = kb_evidence_all[0].similarity
            base_conf = min(0.95, max(0.62, 0.55 + top_sim * 0.40 + (0.05 if has_concrete_signals else 0.0)))
            status_val = "ok"
            kb_note = (
                f"Retrieved {len(kb_evidence_all)} semantically similar historical defect(s) from ChromaDB "
                f"(top match {kb_evidence_all[0].bug_id} with similarity {top_sim:.2f})."
            )
            primary_evidence = kb_evidence_all[:2]
        elif retrieval_quality == "weak":
            top_sim = kb_evidence_all[0].similarity if kb_evidence_all else 0.0
            base_conf = min(0.50, max(0.28, 0.25 + top_sim * 0.50 + (0.06 if has_concrete_signals else 0.0)))
            status_val = "insufficient_evidence"
            kb_note = (
                f"Historical knowledge-base retrieval was weak (top similarity {top_sim:.2f} < {STRONG_SIMILARITY_THRESHOLD:.2f}); "
                f"confidence lowered accordingly and primary reasoning relies on local failure signals."
            )
            primary_evidence = kb_evidence_all[:1]
        else:
            base_conf = 0.40 if has_concrete_signals else 0.28
            status_val = "insufficient_evidence"
            kb_note = (
                "No matching historical defects were retrieved from ChromaDB (empty retrieval); "
                "confidence lowered accordingly and no historical KB evidence is cited."
            )
            primary_evidence = []

        signal_summary = []
        if rc_input.exception_type:
            signal_summary.append(f"exception={rc_input.exception_type}")
        if rc_input.failure_point:
            signal_summary.append(f"failure_point={rc_input.failure_point}")
        if rc_input.severity:
            signal_summary.append(f"severity={rc_input.severity}")
        if rc_input.affected_component:
            signal_summary.append(f"component={rc_input.affected_component}")

        primary_reasoning = (
            f"Local diagnostic signals ({', '.join(signal_summary) if signal_summary else 'description text'}) "
            f"point to {primary_cause.lower()} {kb_note}"
        ).strip()

        hypotheses: list[RootCauseHypothesis] = [
            RootCauseHypothesis(
                root_cause=primary_cause,
                confidence=round(base_conf, 2),
                kb_evidence=primary_evidence,
                agent_reasoning=primary_reasoning,
            )
        ]

        # Build Hypothesis #2 from secondary KB evidence or secondary causal pattern
        if len(kb_evidence_all) > 1 and retrieval_quality == "strong":
            sec_ev = kb_evidence_all[1]
            sec_conf = round(max(0.30, min(base_conf - 0.12, 0.40 + sec_ev.similarity * 0.35)), 2)
            hypotheses.append(
                RootCauseHypothesis(
                    root_cause=f"Secondary pattern matching {sec_ev.bug_id}: {sec_ev.summary} ({sec_ev.error_pattern})",
                    confidence=sec_conf,
                    kb_evidence=[sec_ev],
                    agent_reasoning=(
                        f"Alternative hypothesis informed by historical defect {sec_ev.bug_id} "
                        f"(similarity {sec_ev.similarity:.2f}, resolution: {sec_ev.resolution})."
                    ),
                )
            )
        elif secondary_causes:
            sec_text = secondary_causes[0]
            sec_conf = round(max(0.15, base_conf - 0.16), 2)
            hypotheses.append(
                RootCauseHypothesis(
                    root_cause=sec_text,
                    confidence=sec_conf,
                    kb_evidence=kb_evidence_all[1:2] if retrieval_quality == "weak" else [],
                    agent_reasoning=(
                        f"Alternative causal mechanism inferred from upstream error trace and bug description. {kb_note}"
                    ),
                )
            )

        # Build Hypothesis #3 if another distinct secondary cause or 3rd KB defect exists
        if len(secondary_causes) > 1 or (len(kb_evidence_all) > 2 and retrieval_quality == "strong"):
            third_ev = kb_evidence_all[2:3] if retrieval_quality != "empty" else []
            third_cause = (
                secondary_causes[-1]
                if secondary_causes
                else f"Related regression in {kb_evidence_all[2].component}: {kb_evidence_all[2].summary}"
            )
            third_conf = round(max(0.12, hypotheses[-1].confidence - 0.10), 2)
            hypotheses.append(
                RootCauseHypothesis(
                    root_cause=third_cause,
                    confidence=third_conf,
                    kb_evidence=third_ev,
                    agent_reasoning=f"Lower-probability contributing factor based on component context. {kb_note}",
                )
            )

        hypotheses.sort(key=lambda item: item.confidence, reverse=True)
        overall_conf = hypotheses[0].confidence if hypotheses else 0.0

        return RootCauseResult(
            bug_id=rc_input.bug_id,
            hypotheses=hypotheses,
            overall_confidence=round(overall_conf, 2),
            status=status_val,  # type: ignore[arg-type]
        )

    @staticmethod
    def _infer_causal_hypotheses(
        combined: str,
        exc_label: str,
        loc_clause: str,
        comp_clause: str,
        rc_input: RootCauseInput,
    ) -> tuple[str, list[str]]:
        """Map runtime error signatures & description text to specific root-cause hypotheses."""
        if any(k in combined for k in ("nullpointer", "null pointer", "nullreference", "nonetype", "nil pointer")):
            if "cache" in combined or "concurrent" in combined or "close" in combined or "workspace" in combined:
                return (
                    f"Null object dereference due to cache miss or concurrent lifecycle state transition{loc_clause}{comp_clause}, where an entity handle becomes null before access.",
                    [
                        f"Missing defensive null guard or Optional check before method invocation ({exc_label}).",
                        "Race condition invalidating shared state across concurrent worker threads.",
                    ],
                )
            return (
                f"Null pointer / null reference dereference caused by unvalidated lookup returning null{loc_clause}{comp_clause}.",
                [
                    f"Missing upstream input/entity validation prior to dereferencing target object ({exc_label}).",
                    "Unexpected cache eviction or missing record triggering null propagation.",
                ],
            )

        if any(k in combined for k in ("keyerror", "missing key", "no such key")):
            return (
                f"Missing dictionary key access without schema validation or default fallback{loc_clause}{comp_clause} ({rc_input.error_message or exc_label}).",
                [
                    "Upstream telemetry or webhook producer omitted optional nested metadata field.",
                    "Schema version drift between ingestion producer and transformation consumer.",
                ],
            )

        if any(k in combined for k in ("arrayindexoutofbounds", "indexoutofbounds", "indexerror", "out of bounds")):
            return (
                f"Array or collection index out-of-bounds access triggered by malformed trailing delimiter or missing length check{loc_clause}{comp_clause}.",
                [
                    "Missing cursor bounds guard (`index < length`) when advancing past last token.",
                    "Off-by-one offset calculation on empty or trailing-separator input.",
                ],
            )

        if any(k in combined for k in ("connectionpooltimeout", "sockettimeout", "pool", "connection refused", "timed out", "timeout")):
            return (
                f"HTTP connection pool exhaustion and socket timeout caused by low pool limits and unclosed/slow upstream connections{loc_clause}{comp_clause}.",
                [
                    "Missing explicit connect/read timeout bounds causing worker threads to block indefinitely.",
                    "Downstream service latency spike exhausting default max-per-route connection quota.",
                ],
            )

        if any(k in combined for k in ("sigsegv", "double free", "use-after-free", "segmentation fault", "core dump")):
            return (
                f"Memory corruption (double-free / use-after-free) during unsynchronized raw pointer deallocation{loc_clause}{comp_clause}.",
                [
                    "Concurrent cache invalidation releasing raw memory without mutex synchronization or smart pointer ownership.",
                    "Dangling pointer accessed after asynchronous buffer cleanup.",
                ],
            )

        if any(k in combined for k in ("cannot read properties of undefined", "typeerror", "detached dom", "undefined")):
            return (
                f"Undefined object property dereference caused by detached DOM element or uninitialized asynchronous payload{loc_clause}{comp_clause}.",
                [
                    "Missing optional chaining or parentElement null check during event propagation / rendering.",
                    "Component rendered before async API response resolved.",
                ],
            )

        if any(k in combined for k in ("classnotfound", "noclassdeffound", "bundleloader", "osgi")):
            return (
                f"Dynamic classloading failure caused by missing OSGi DynamicImport-Package or isolated bundle classloader visibility{loc_clause}{comp_clause}.",
                [
                    "Missing exported/imported package declaration in module manifest.",
                    "Incompatible classpath or dependency version mismatch at runtime.",
                ],
            )

        if any(k in combined for k in ("zerodivision", "division by zero", "divide by zero")):
            return (
                f"Arithmetic division-by-zero fault due to unvalidated zero denominator input{loc_clause}{comp_clause}.",
                [
                    "Missing zero-guard check on aggregated count or quantity denominator before ratio calculation.",
                    "Empty dataset edge case returning count=0 into division expression.",
                ],
            )

        if any(k in combined for k in ("deadlock", "lock timeout", "lock wait")):
            return (
                f"Database or thread deadlock triggered by inconsistent lock acquisition ordering across concurrent transactions{loc_clause}{comp_clause}.",
                [
                    "Long-running transaction holding row/table locks while waiting for secondary resource.",
                    "Missing lock retry / backoff handling on transaction conflict.",
                ],
            )

        if any(k in combined for k in ("outofmemory", "memory leak", "oom")):
            return (
                f"Heap exhaustion / unbounded memory retention caused by unclosed resources or growing cache{loc_clause}{comp_clause}.",
                [
                    "Missing bounded eviction policy on in-memory cache or buffer.",
                    "Unclosed file/stream/session handles retaining object graphs across requests.",
                ],
            )

        msg_part = f" ({rc_input.error_message})" if rc_input.error_message else ""
        return (
            f"Unhandled {exc_label}{msg_part} due to missing precondition/error-boundary guard{loc_clause}{comp_clause}.",
            [
                f"Invalid state or unexpected external input reaching {rc_input.failure_point or 'execution handler'} without validation.",
                "Missing exception handling and recovery path in service layer.",
            ],
        )
