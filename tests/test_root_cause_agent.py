"""
Milestone 3 — M3.1 Root Cause Agent Unit, Integration & Benchmark Tests.

Covers:
1. Pydantic schema validation (`RootCauseResult`, `RootCauseHypothesis`, `KBEvidence`).
2. Empty retrieval behavior (never invents evidence, lowers confidence, status='insufficient_evidence').
3. Weak retrieval behavior (low similarity -> lowered confidence + status='insufficient_evidence').
4. Failure paths (missing/empty input -> status='error', ChromaDB exception, LLM failures with fallback & strict error mode).
5. Anti-fabrication guard against hallucinated LLM bug IDs.
6. LangGraph orchestration integration (runs after Triage & Log Analysis) and REST API endpoints.
7. 10-bug known-root-cause benchmark (top-1 & top-3 accuracy verification).
"""
from __future__ import annotations

import os

os.environ.setdefault("ANALYSIS_EXECUTION", "inline")
os.environ.setdefault("ANALYSIS_ON_SUBMIT", "false")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.models.analysis  # noqa: E402, F401
import app.models.bug  # noqa: E402, F401
from app.agents.base import AgentInput  # noqa: E402
from app.agents.root_cause.agent import RootCauseAgent, build_root_cause_input  # noqa: E402
from app.agents.root_cause.schemas import (  # noqa: E402
    KBEvidence,
    RootCauseHypothesis,
    RootCauseInput,
    RootCauseResult,
)
from app.agents.validation.m3_1_eval import evaluate_m3_1_benchmark  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.llm.client import FakeLLMClient  # noqa: E402
from app.llm.exceptions import LLMRateLimitError  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration.graph import run_analysis  # noqa: E402
from app.schemas.bug_context import BugContext, BugSnapshot  # noqa: E402


class _EmptyRetrievalService:
    def search_defects(self, **kwargs):
        return []


class _WeakRetrievalService:
    def search_defects(self, **kwargs):
        return [
            {
                "id": "mozilla-MOZ-44129",
                "bug_id": "mozilla-MOZ-44129",
                "summary": "Unrelated CSS parser issue",
                "component": "Layout:CSS",
                "error_pattern": "StyleParser.parseRule",
                "resolution": "Added empty rule check",
                "similarity": 0.22,
            }
        ]


class _FailingRetrievalService:
    def search_defects(self, **kwargs):
        raise RuntimeError("ChromaDB index connection failed")


class _StrongMockRetrievalService:
    def search_defects(self, **kwargs):
        return [
            {
                "id": "apache-APACHE-5120",
                "bug_id": "apache-APACHE-5120",
                "summary": "NullPointerException in AuthenticationService.authenticate()",
                "component": "Tomcat:Security",
                "error_pattern": "java.lang.NullPointerException: user is null",
                "resolution": "Added defensive Objects.requireNonNull check and AuthenticationException.",
                "similarity": 0.86,
            }
        ]


# ---------------------------------------------------------------------------
# 1. Schema Validation Tests
# ---------------------------------------------------------------------------
def test_root_cause_schema_valid_and_separated_fields():
    ev = KBEvidence(
        bug_id="apache-APACHE-5120",
        summary="NullPointerException in auth handler",
        component="Tomcat:Security",
        error_pattern="java.lang.NullPointerException",
        resolution="Added null check before getPasswordHash()",
        similarity=0.88,
    )
    hyp = RootCauseHypothesis(
        root_cause="Uncaught null user object returned on cache miss.",
        confidence=0.91,
        kb_evidence=[ev],
        agent_reasoning="Stack trace points directly to line 54 dereferencing null user.",
    )
    result = RootCauseResult(
        bug_id="42",
        hypotheses=[hyp],
        overall_confidence=0.91,
        status="ok",
    )
    dumped = result.model_dump()
    assert dumped["bug_id"] == "42"
    assert dumped["status"] == "ok"
    assert dumped["hypotheses"][0]["kb_evidence"][0]["bug_id"] == "apache-APACHE-5120"
    assert "Stack trace points" in dumped["hypotheses"][0]["agent_reasoning"]
    assert RootCauseResult.model_validate(dumped) == result


def test_root_cause_schema_rejects_invalid_status_or_confidence():
    with pytest.raises(ValidationError):
        RootCauseResult(
            bug_id="1",
            hypotheses=[],
            overall_confidence=1.5,  # > 1.0
            status="ok",
        )

    with pytest.raises(ValidationError):
        RootCauseResult(
            bug_id="1",
            hypotheses=[],
            overall_confidence=0.5,
            status="unknown_status",  # invalid literal
        )


# ---------------------------------------------------------------------------
# 2. Empty & Weak Retrieval Tests (Zero Evidence Fabrication)
# ---------------------------------------------------------------------------
def test_root_cause_empty_retrieval_lowers_confidence_and_never_invents_evidence():
    agent = RootCauseAgent(llm_client=None, retrieval_service=_EmptyRetrievalService())
    rc_input = RootCauseInput(
        bug_id="101",
        bug_description="Service throws NullPointerException during session validation.",
        severity="High",
        affected_component="Auth:Session",
        exception_type="NullPointerException",
        error_message="Cannot invoke getSession() on null",
        failure_point="SessionFilter.java:44 in doFilter",
        code_path=["SessionFilter.java:44 in doFilter"],
    )
    res = agent.run(rc_input)
    assert res.status == "ok"
    assert res.output is not None
    assert res.output.status == "insufficient_evidence"
    assert res.output.overall_confidence <= 0.45
    assert len(res.output.hypotheses) >= 1
    for h in res.output.hypotheses:
        assert h.kb_evidence == []
        assert h.confidence <= 0.45
        assert "empty" in h.agent_reasoning.lower() or "no matching" in h.agent_reasoning.lower()


def test_root_cause_weak_retrieval_lowers_confidence():
    agent = RootCauseAgent(llm_client=None, retrieval_service=_WeakRetrievalService())
    rc_input = RootCauseInput(
        bug_id="102",
        bug_description="Database transaction deadlock under parallel checkouts.",
        severity="Critical",
        affected_component="Database:Transactions",
        exception_type="DeadlockDetected",
        error_message="deadlock detected",
        failure_point="OrderRepo.py:92",
        code_path=["OrderRepo.py:92"],
    )
    res = agent.run(rc_input)
    assert res.output is not None
    assert res.output.status == "insufficient_evidence"
    assert res.output.overall_confidence <= 0.50
    assert "weak" in res.output.hypotheses[0].agent_reasoning.lower()


def test_root_cause_anti_fabrication_strips_hallucinated_llm_bug_ids():
    fake_llm = FakeLLMClient(
        canned_responses=[
            {
                "hypotheses": [
                    {
                        "root_cause": "Null user dereference in auth cache lookup.",
                        "confidence": 0.90,
                        "cited_bug_ids": ["HALLUCINATED-99999", "apache-APACHE-5120"],
                        "agent_reasoning": "NullPointerException matches cache miss pattern.",
                    }
                ],
                "overall_confidence": 0.90,
            }
        ]
    )
    agent = RootCauseAgent(llm_client=fake_llm, retrieval_service=_StrongMockRetrievalService())
    rc_input = RootCauseInput(
        bug_id="103",
        bug_description="Login crashes with NullPointerException when user cache misses.",
        exception_type="NullPointerException",
        failure_point="AuthenticationService.java:54",
    )
    res = agent.run(rc_input)
    assert res.output is not None
    assert res.output.status == "ok"
    cited_ids = [ev.bug_id for ev in res.output.hypotheses[0].kb_evidence]
    assert "HALLUCINATED-99999" not in cited_ids
    assert cited_ids == ["apache-APACHE-5120"]


# ---------------------------------------------------------------------------
# 3. Missing Inputs & Failure Paths
# ---------------------------------------------------------------------------
def test_root_cause_missing_empty_input_returns_error_status():
    agent = RootCauseAgent(llm_client=None, retrieval_service=_StrongMockRetrievalService())
    rc_input = RootCauseInput(bug_id="104", bug_description="   ", title="")
    res = agent.run(rc_input)
    assert res.status == "failed"
    assert res.error is not None
    assert res.error["code"] == "INVALID_INPUT"
    assert res.output is not None
    assert res.output.status == "error"
    assert res.output.overall_confidence == 0.0
    assert res.output.hypotheses == []


def test_root_cause_retrieval_exception_handled_gracefully():
    agent = RootCauseAgent(llm_client=None, retrieval_service=_FailingRetrievalService())
    rc_input = RootCauseInput(
        bug_id="105",
        bug_description="KeyError when parsing incoming telemetry record.",
        exception_type="KeyError",
        failure_point="transformer.py:82",
    )
    res = agent.run(rc_input)
    assert res.status == "ok"
    assert res.output is not None
    assert res.output.status == "insufficient_evidence"
    assert any("RAG_RETRIEVAL_FAILED" in w for w in res.warnings)
    assert res.output.hypotheses[0].kb_evidence == []


def test_root_cause_llm_failure_fallback_and_strict_error_modes():
    failing_llm = FakeLLMClient(raise_rate_limit_count=5, max_retries=1)
    rc_input = RootCauseInput(
        bug_id="106",
        bug_description="NullPointerException in AuthenticationService.authenticate() on cache miss.",
        exception_type="NullPointerException",
        failure_point="AuthenticationService.java:54",
    )

    # Graceful fallback mode (default)
    agent_fallback = RootCauseAgent(
        llm_client=failing_llm,
        retrieval_service=_StrongMockRetrievalService(),
        fallback_on_llm_error=True,
    )
    res_fb = agent_fallback.run(rc_input)
    assert res_fb.status == "ok"
    assert res_fb.provenance["method"] == "rule"
    assert res_fb.output is not None
    assert len(res_fb.output.hypotheses) >= 1
    assert any("LLM root cause failed" in w for w in res_fb.warnings)

    # Strict error mode (fallback_on_llm_error=False)
    failing_llm_2 = FakeLLMClient(raise_rate_limit_count=5, max_retries=1)
    agent_strict = RootCauseAgent(
        llm_client=failing_llm_2,
        retrieval_service=_StrongMockRetrievalService(),
        fallback_on_llm_error=False,
    )
    res_err = agent_strict.run(rc_input)
    assert res_err.status == "failed"
    assert res_err.output is not None
    assert res_err.output.status == "error"
    assert res_err.output.hypotheses == []
    assert res_err.error is not None and res_err.error["code"] == LLMRateLimitError.__name__


# ---------------------------------------------------------------------------
# 4. LangGraph Orchestration & API Exposure Tests
# ---------------------------------------------------------------------------
def test_langgraph_runs_root_cause_after_triage_and_log_analysis(monkeypatch):
    monkeypatch.setattr("app.agents.triage.agent.settings.LLM_PROVIDER", "none")
    monkeypatch.setattr("app.agents.root_cause.agent.settings.LLM_PROVIDER", "none")

    inp = AgentInput(
        bug_id=77,
        title="NullPointerException in AuthenticationService.authenticate()",
        description="Login fails under load when cache miss returns null user entity.",
        stack_trace=(
            "java.lang.NullPointerException: Cannot invoke \"User.getPasswordHash()\" because \"user\" is null\n"
            "    at com.example.service.AuthenticationService.authenticate(AuthenticationService.java:54)"
        ),
        programming_language="Java",
    )
    snap = BugSnapshot(
        bug_id=77,
        title=inp.title,
        description=inp.description,
        stack_trace=inp.stack_trace,
        programming_language="Java",
        source_type="paste",
        created_at="2026-12-06T00:00:00+00:00",
    )

    ctx = run_analysis(inp, snap, analysis_id=77, triage_after_log=False)
    assert ctx.analysis_status == "complete"
    assert ctx.triage is not None
    assert ctx.log_analysis is not None
    assert ctx.root_cause is not None

    validated_rc = RootCauseResult.model_validate(ctx.root_cause)
    assert validated_rc.bug_id == "77"
    assert validated_rc.status == "ok"
    assert len(validated_rc.hypotheses) >= 1
    assert len(validated_rc.hypotheses[0].kb_evidence) >= 1

    run_names = [r.agent_name for r in ctx.agent_runs]
    assert "triage" in run_names
    assert "log_analysis" in run_names
    assert "root_cause" in run_names
    # Root cause is recorded downstream after triage and log analysis
    assert run_names.index("root_cause") > run_names.index("triage")
    assert run_names.index("root_cause") > run_names.index("log_analysis")

    # Round-trip JSON
    ctx2 = BugContext.model_validate_json(ctx.model_dump_json())
    assert ctx2.root_cause is not None


def test_root_cause_api_endpoints(monkeypatch):
    monkeypatch.setattr("app.agents.triage.agent.settings.LLM_PROVIDER", "none")
    monkeypatch.setattr("app.agents.root_cause.agent.settings.LLM_PROVIDER", "none")

    test_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
    Base.metadata.create_all(bind=test_engine)

    def _override():
        db = TestSession()
        try:
            yield db
        finally:
            db.close()

    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override
    try:
        with TestClient(app) as client:
            create_r = client.post(
                "/api/bugs",
                json={
                    "title": "KeyError 'customer_id' in ETL batch pipeline",
                    "description": "Worker crashes when telemetry record lacks metadata.customer_id field.",
                    "stack_trace": (
                        "Traceback (most recent call last):\n"
                        "  File \"/app/etl/transformer.py\", line 82, in process_batch\n"
                        "    customer_id = record['metadata']['customer_id']\n"
                        "KeyError: 'customer_id'"
                    ),
                    "programming_language": "Python",
                },
            )
            assert create_r.status_code == 201
            bug_id = create_r.json()["bug_id"]

            # Trigger Root Cause endpoint directly (runs pipeline if not yet analyzed)
            rc_post = client.post(f"/api/bugs/{bug_id}/root-cause")
            assert rc_post.status_code == 200
            rc_data = rc_post.json()
            RootCauseResult.model_validate(rc_data)
            assert rc_data["bug_id"] == str(bug_id)
            assert rc_data["status"] == "ok"
            assert len(rc_data["hypotheses"]) >= 1

            # GET /root-cause returns persisted result
            rc_get = client.get(f"/api/bugs/{bug_id}/root-cause")
            assert rc_get.status_code == 200
            assert rc_get.json() == rc_data

            # GET /analysis includes root_cause inside BugContext
            ana_get = client.get(f"/api/bugs/{bug_id}/analysis")
            assert ana_get.status_code == 200
            assert ana_get.json()["root_cause"] == rc_data

            # Missing bug returns 404
            missing = client.get("/api/bugs/999999/root-cause")
            assert missing.status_code == 404
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_db] = prev_override
        else:
            app.dependency_overrides.pop(get_db, None)
        Base.metadata.drop_all(bind=test_engine)


# ---------------------------------------------------------------------------
# 5. Benchmark Test: >= 10 Known Root Cause Bugs
# ---------------------------------------------------------------------------
def test_m3_1_benchmark_10_known_root_causes():
    summary = evaluate_m3_1_benchmark(use_llm=False)
    assert summary["total"] >= 10
    assert summary["top1_accuracy"] >= 0.80
    assert summary["top3_accuracy"] >= 0.90
    assert summary["kb_alignment_rate"] >= 0.80
