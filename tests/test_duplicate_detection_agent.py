"""
Milestone 3 — M3.2 Duplicate Detection Agent Unit, Integration & Benchmark Tests.

Covers:
1. Pydantic schema validation (`DuplicateDetectionResult`, `DuplicateMatch`, `DuplicateThresholds`).
2. Configurable threshold switching (`duplicate` vs `related` vs `new`).
3. Empty knowledge base, empty search results, and embedding/search failure handling.
4. Self-exclusion guard (a bug must NEVER be reported as a duplicate of itself).
5. Previously submitted bug indexing & duplicate detection in ChromaDB.
6. LangGraph orchestration (runs in parallel with Root Cause Agent after Triage & Log Analysis) + API endpoints.
7. Precision, recall, and confusion matrix benchmark across duplicate, related, and unrelated bugs.
"""
from __future__ import annotations

import os
import tempfile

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
from app.agents.duplicate_detection.agent import DuplicateDetectionAgent  # noqa: E402
from app.agents.duplicate_detection.schemas import (  # noqa: E402
    DuplicateDetectionInput,
    DuplicateDetectionResult,
    DuplicateMatch,
    DuplicateThresholds,
)
from app.agents.validation.m3_2_eval import evaluate_m3_2_benchmark  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration.graph import run_analysis  # noqa: E402
from app.rag.indexer import Indexer  # noqa: E402
from app.rag.retrieval import RetrievalService  # noqa: E402
from app.schemas.bug_context import BugContext, BugSnapshot  # noqa: E402


class _EmptyKBService:
    def get_total_defect_chunks_count(self) -> int:
        return 0

    def search_defects(self, **kwargs):
        return []


class _EmptySearchResultsService:
    def get_total_defect_chunks_count(self) -> int:
        return 36

    def search_defects(self, **kwargs):
        return []


class _FailingSearchService:
    def get_total_defect_chunks_count(self) -> int:
        return 36

    def search_defects(self, **kwargs):
        raise RuntimeError("Embedding model crashed")


class _FixedScoreService:
    def __init__(self, score: float, bug_id: str = "apache-APACHE-5120"):
        self.score = score
        self.bug_id = bug_id

    def get_total_defect_chunks_count(self) -> int:
        return 36

    def search_defects(self, **kwargs):
        return [
            {
                "id": self.bug_id,
                "bug_id": self.bug_id,
                "summary": "NullPointerException in AuthenticationService.authenticate()",
                "component": "Tomcat:Security",
                "error_pattern": "java.lang.NullPointerException",
                "root_cause": "Missing null guard on cache miss",
                "resolution": "Added Objects.requireNonNull check",
                "similarity": self.score,
            }
        ]


# ---------------------------------------------------------------------------
# 1. Schema Validation Tests
# ---------------------------------------------------------------------------
def test_duplicate_detection_schema_valid():
    res = DuplicateDetectionResult(
        bug_id="55",
        status="duplicate",
        matches=[
            DuplicateMatch(
                bug_id="apache-APACHE-5120",
                similarity=0.91,
                summary="NullPointerException in auth handler",
                component="Tomcat:Security",
                error_info="java.lang.NullPointerException",
                root_cause="Uncaught null user entity on cache miss",
                resolution="Added Objects.requireNonNull guard",
                explanation="Exceeds duplicate threshold (0.91).",
            )
        ],
        thresholds=DuplicateThresholds(duplicate=0.85, related=0.60),
        reasoning="Top match exceeded 0.85 threshold.",
    )
    dumped = res.model_dump()
    assert dumped["bug_id"] == "55"
    assert dumped["status"] == "duplicate"
    assert dumped["thresholds"] == {"duplicate": 0.85, "related": 0.60}
    assert DuplicateDetectionResult.model_validate(dumped) == res


def test_duplicate_detection_schema_rejects_invalid_status():
    with pytest.raises(ValidationError):
        DuplicateDetectionResult(
            bug_id="1",
            status="invalid_status",
            matches=[],
            thresholds=DuplicateThresholds(duplicate=0.85, related=0.60),
        )


# ---------------------------------------------------------------------------
# 2. Threshold Configuration Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("score", "dup_thresh", "rel_thresh", "expected_status"),
    [
        (0.88, 0.85, 0.60, "duplicate"),
        (0.72, 0.85, 0.60, "related"),
        (0.45, 0.85, 0.60, "new"),
        # Tightened/relaxed threshold overrides
        (0.88, 0.92, 0.60, "related"),
        (0.72, 0.70, 0.50, "duplicate"),
        (0.55, 0.85, 0.50, "related"),
    ],
)
def test_duplicate_threshold_changes(score, dup_thresh, rel_thresh, expected_status):
    agent = DuplicateDetectionAgent(
        retrieval_service=_FixedScoreService(score=score),
        duplicate_threshold=dup_thresh,
        related_threshold=rel_thresh,
    )
    inp = DuplicateDetectionInput(
        bug_id="200",
        title="NullPointerException in auth service",
        description="Crash when user entity is null.",
        exception_type="NullPointerException",
    )
    res = agent.run(inp)
    assert res.status == "ok"
    assert res.output is not None
    assert res.output.status == expected_status
    assert res.output.thresholds.duplicate == dup_thresh
    assert res.output.thresholds.related == rel_thresh


# ---------------------------------------------------------------------------
# 3. Edge Cases: Empty KB, Empty Results, Embedding Failure, Self-Exclusion
# ---------------------------------------------------------------------------
def test_empty_knowledge_base_returns_new():
    agent = DuplicateDetectionAgent(retrieval_service=_EmptyKBService())
    inp = DuplicateDetectionInput(bug_id="201", title="Crash", description="Something crashed.")
    res = agent.run(inp)
    assert res.status == "ok"
    assert res.output is not None
    assert res.output.status == "new"
    assert res.output.matches == []
    assert "EMPTY_KNOWLEDGE_BASE" in res.warnings


def test_empty_search_results_returns_new():
    agent = DuplicateDetectionAgent(retrieval_service=_EmptySearchResultsService())
    inp = DuplicateDetectionInput(bug_id="202", title="Crash", description="Something crashed.")
    res = agent.run(inp)
    assert res.status == "ok"
    assert res.output is not None
    assert res.output.status == "new"
    assert res.output.matches == []


def test_embedding_failure_handled_gracefully():
    agent = DuplicateDetectionAgent(retrieval_service=_FailingSearchService())
    inp = DuplicateDetectionInput(bug_id="203", title="Crash", description="Something crashed.")
    res = agent.run(inp)
    assert res.status == "partial"
    assert res.output is not None
    assert res.output.status == "new"
    assert res.output.matches == []
    assert any("EMBEDDING_SEARCH_FAILED" in w for w in res.warnings)


def test_self_exclusion_never_reports_bug_as_duplicate_of_itself():
    # Even if underlying retrieval returns the same bug_id or submitted-{bug_id}, agent filters it out
    agent = DuplicateDetectionAgent(retrieval_service=_FixedScoreService(score=0.99, bug_id="submitted-300"))
    inp = DuplicateDetectionInput(
        bug_id="300",
        title="Identical bug",
        description="Identical description.",
    )
    res = agent.run(inp)
    assert res.output is not None
    assert res.output.matches == []
    assert res.output.status == "new"


def test_submitted_bug_indexing_and_duplicate_match_in_temp_chroma():
    with tempfile.TemporaryDirectory() as tmpdir:
        hist_idx = Indexer(collection_name="test-hist", chroma_path=tmpdir)
        sub_idx = Indexer(collection_name="test-sub", chroma_path=tmpdir)
        svc = RetrievalService(indexer=hist_idx, submitted_indexer=sub_idx)

        ok = svc.index_submitted_bug(
            bug_id=501,
            title="Redis connection pool timeout in session store",
            description="Checkout fails with TimeoutError when Redis connection pool is exhausted.",
            stack_trace="TimeoutError: Pool exhausted at session_store.py:44",
            component="Cache:Redis",
            error_pattern="TimeoutError",
            root_cause="Unclosed Redis connections under concurrency",
        )
        assert ok is True

        agent = DuplicateDetectionAgent(retrieval_service=svc, duplicate_threshold=0.85, related_threshold=0.60)

        # Querying as bug 501 itself must exclude submitted-501
        self_res = agent.run(
            DuplicateDetectionInput(
                bug_id="501",
                title="Redis connection pool timeout in session store",
                description="Checkout fails with TimeoutError when Redis connection pool is exhausted.",
            )
        )
        assert self_res.output is not None
        assert all(m.bug_id != "submitted-501" for m in self_res.output.matches)

        # Querying as a NEW bug 502 with the same issue must detect submitted-501 as duplicate
        dup_res = agent.run(
            DuplicateDetectionInput(
                bug_id="502",
                title="Redis connection pool timeout in session store",
                description="Checkout fails with TimeoutError when Redis connection pool is exhausted.",
                exception_type="TimeoutError",
                component="Cache:Redis",
            )
        )
        assert dup_res.output is not None
        assert dup_res.output.status == "duplicate"
        assert dup_res.output.matches[0].bug_id == "submitted-501"
        assert dup_res.output.matches[0].similarity >= 0.85
        assert dup_res.output.matches[0].root_cause == "Unclosed Redis connections under concurrency"


# ---------------------------------------------------------------------------
# 4. LangGraph Orchestration & API Exposure Tests
# ---------------------------------------------------------------------------
def test_langgraph_runs_duplicate_detection_in_parallel_with_root_cause(monkeypatch):
    monkeypatch.setattr("app.agents.triage.agent.settings.LLM_PROVIDER", "none")
    monkeypatch.setattr("app.agents.root_cause.agent.settings.LLM_PROVIDER", "none")

    inp = AgentInput(
        bug_id=88,
        title="NullPointerException in AuthenticationService.authenticate()",
        description=(
            "User login fails with HTTP 500 error during high traffic periods. "
            "When the user object is not found in the cache, the authentication handler crashes trying to access credentials."
        ),
        stack_trace=(
            "java.lang.NullPointerException: Cannot invoke \"com.example.User.getPasswordHash()\" because \"user\" is null\n"
            "    at com.example.service.AuthenticationService.authenticate(AuthenticationService.java:54)"
        ),
        programming_language="Java",
    )
    snap = BugSnapshot(
        bug_id=88,
        title=inp.title,
        description=inp.description,
        stack_trace=inp.stack_trace,
        programming_language="Java",
        source_type="paste",
        created_at="2026-12-06T00:00:00+00:00",
    )

    ctx = run_analysis(inp, snap, analysis_id=88, triage_after_log=False)
    assert ctx.analysis_status == "complete"
    assert ctx.root_cause is not None
    assert ctx.duplicate_detection is not None

    dup_out = DuplicateDetectionResult.model_validate(ctx.duplicate_detection)
    assert dup_out.bug_id == "88"
    assert dup_out.status == "duplicate"
    assert len(dup_out.matches) >= 1

    run_names = {r.agent_name for r in ctx.agent_runs}
    assert {"triage", "log_analysis", "root_cause", "duplicate_detection"}.issubset(run_names)

    # Round-trip JSON
    ctx2 = BugContext.model_validate_json(ctx.model_dump_json())
    assert ctx2.duplicate_detection is not None


def test_duplicate_detection_api_endpoints(monkeypatch):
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
                    "title": "KeyError 'customer_id' during stream batch transformation",
                    "description": "Stream ingestion fails when incoming telemetry payload does not contain expected customer_id key inside metadata dictionary.",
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

            dup_post = client.post(f"/api/bugs/{bug_id}/duplicates")
            assert dup_post.status_code == 200
            dup_data = dup_post.json()
            DuplicateDetectionResult.model_validate(dup_data)
            assert dup_data["bug_id"] == str(bug_id)
            assert dup_data["status"] in ("duplicate", "related", "new")

            dup_get = client.get(f"/api/bugs/{bug_id}/duplicates")
            assert dup_get.status_code == 200
            assert dup_get.json() == dup_data

            ana_get = client.get(f"/api/bugs/{bug_id}/analysis")
            assert ana_get.status_code == 200
            assert ana_get.json()["duplicate_detection"] == dup_data

            missing = client.get("/api/bugs/999999/duplicates")
            assert missing.status_code == 404
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_db] = prev_override
        else:
            app.dependency_overrides.pop(get_db, None)
        Base.metadata.drop_all(bind=test_engine)


# ---------------------------------------------------------------------------
# 5. Precision, Recall & Confusion Matrix Benchmark Test
# ---------------------------------------------------------------------------
def test_m3_2_benchmark_precision_recall():
    summary = evaluate_m3_2_benchmark()
    assert summary["total"] >= 12
    assert summary["accuracy"] >= 0.75
    for cls in ("duplicate", "related", "new"):
        assert summary["per_class"][cls]["precision"] >= 0.70
        assert summary["per_class"][cls]["recall"] >= 0.70
