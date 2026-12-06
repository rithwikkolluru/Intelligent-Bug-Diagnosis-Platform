# Milestone 3 — Step 0 Audit & Remediation Report

**Date:** 2026-12-06  
**Repository:** `Intelligent-Bug-Diagnosis-Platform`  
**Audit Scope:** Milestone 1 (Bug Submission, Data Cleaning, Chunking, Embeddings, ChromaDB Knowledge Base) & Milestone 2 (Triage Agent, Log Analysis Agent, LangGraph Orchestration, API, Frontend Build)

---

## 1. Existing Repository Inventory

### Milestone 1 Components
- **Bug Submission & Persistence:**
  - `backend/app/api/bugs.py`: `POST /api/bugs`, `POST /api/bugs/upload`, `GET /api/bugs/{bug_id}`, `GET /api/bugs`.
  - `backend/app/services/submission.py`, `parsing.py`, `stacktrace.py`, `redaction.py`: Validation, upload parsing (`.txt`, `.log`, `.md`, `.json`, `.csv`), stack trace extraction/splitting, and secret scrubbing.
  - `backend/app/models/bug.py`: `BugReport` SQLAlchemy model (`bug_reports` table).
- **RAG Data Pipeline & ChromaDB Knowledge Base:**
  - `backend/app/rag/loaders.py`: Multi-source loader (`mozilla`, `eclipse`, `apache` under `data/raw/`).
  - `backend/app/rag/clean.py`: HTML entity unescaping, tag stripping, boilerplate removal, and exact deduplication.
  - `backend/app/rag/standardise.py`: `HistoricalDefect` normalization schema & field canonicalization.
  - `backend/app/rag/chunking.py`: Splits defects into `description`, `stack_trace`, `comment`, and `resolution` chunks with token/overlap limits.
  - `backend/app/rag/embedding.py`: `SentenceTransformer` (`sentence-transformers/all-MiniLM-L6-v2`) with SHA-256 deterministic numpy fallback and local `.npy` vector caching.
  - `backend/app/rag/indexer.py`, `build_index.py`, `smoke_search.py`: Persistent ChromaDB collection `historical-defects` at `chroma_db/`.
  - **Raw Historical Defects:** 9 source defects across `data/raw/apache/defects.json` (3), `data/raw/eclipse/defects.json` (3), and `data/raw/mozilla/defects.json` (3), plus `data/processed/defects.parquet`.

### Milestone 2 Components
- **LLM Infrastructure:**
  - `backend/app/llm/client.py`, `cache.py`, `rate_limiter.py`, `exceptions.py`: Unified `LLMClient` abstraction (`GeminiClient`, `GroqClient`, `OllamaClient`, `FakeLLMClient`) with SQLite response cache, sliding-window rate limiter, structured Pydantic output + 1 repair attempt.
- **Agents:**
  - `backend/app/agents/base.py`, `prompt_registry.py`: `BaseAgent`, `AgentInput`, `AgentResult`, prompt injection delimiter & secondary redaction safety net.
  - `backend/app/agents/triage/`: `TriageAgent`, rule baseline (`rules.py`), vocabulary matching (`vocabulary.py`), `TriageResult` schema (`schemas.py`).
  - `backend/app/agents/log_analysis/`: `LogAnalysisAgent`, heuristics (`heuristics.py`), 9 format-specific deterministic parsers (`java`, `python`, `javascript_v8`, `javascript_firefox`, `cpp_gdb`, `dotnet`, `go`, `android_logcat`, `generic_log`), `LogAnalysisResult` schema.
  - `backend/app/agents/validation/runner.py`: Accuracy evaluation harness (`docs/validation/results-report-m2.md`).
- **Orchestration & Persistence:**
  - `backend/app/orchestration/graph.py`: LangGraph `StateGraph` (`validate_input` -> parallel or sequential `log_analysis` + `triage` -> `merge_context`), generating versioned `BugContext` (`schema_version = "2.0"`).
  - `backend/app/models/analysis.py`, `backend/app/services/analysis_repo.py`, `analysis_service.py`: Persistence for `BugAnalysis` & `AgentRun`, startup stuck-job recovery.
  - `backend/app/api/analysis.py`, `diagnosis.py`, `code_diff.py`, `multi_llm.py`.
- **Frontend:**
  - `frontend/src/App.jsx`, `components/DiagnosisView.jsx`, `components/AnalysisPanel.jsx`, `pages/PasteTab.jsx`, `pages/UploadTab.jsx`, `pages/CodeFixDiffPage.jsx`, `pages/MultiLlmCouncilPage.jsx`.

---

## 2. Issues & Broken Flows Found During Audit

1. **Failing Unit Test (`test_triage_agent_rule_fallback_when_no_llm`):**
   - Running `pytest -c backend/pytest.ini` reported `1 failed, 173 passed`.
   - **Root Cause:** `TriageAgent.__init__(self, llm_client: LLMClient | None = None)` could not distinguish between omitting `llm_client` (meaning "auto-load from `.env` settings") and explicitly passing `llm_client=None` to force deterministic rule-only mode. Because `.env` configured `GEMINI_API_KEY`, `TriageAgent(llm_client=None)` still called Gemini and returned `method="hybrid"` instead of `"rule"`.
2. **Broken RAG Retrieval Import in `TriageAgent` (`ModuleNotFoundError`):**
   - `backend/app/agents/triage/agent.py` (`_fetch_retrieval_prior`) attempted `from app.rag.retrieval import RetrievalService`, which did not exist in `backend/app/rag/`. The failure was silently swallowed inside `except Exception`.
3. **Milestone 1 Standardisation & Chunking Data Bugs:**
   - In `backend/app/rag/standardise.py`, `component=str(raw.get("component") or ... or None)` and `resolution_text=str(... or None)` evaluated to the literal string `"None"` when fields were omitted. This caused `chunk_resolution()` to index bogus `"fixed\nNone"` resolution chunks in ChromaDB, while ignoring actual fix descriptions present in raw defect `comments`.
   - Lines 173-176 of `standardise.py` overwrote Pydantic-normalized `severity`, `priority`, `status`, and `resolution` enums with raw unnormalized strings.
   - In `backend/app/rag/chunking.py`, `stack_trace` chunking had a tautological condition `elif line.startswith("at ") or "" in line:`, and chunk metadata lacked `defect_id`, `summary`, `error_pattern`, and `resolution_text` needed for downstream structured RAG evidence.
   - `build_index.py` ignored the `--rebuild` flag when indexing into ChromaDB.
4. **LangGraph Reducer Warning/Error Duplication Bug:**
   - In `backend/app/orchestration/graph.py`, `AnalysisState.warnings` and `AnalysisState.errors` use `Annotated[..., operator.add]`. However, `log_analysis_node` and `triage_after_log_node` returned `{**state, "warnings": list(state.get("warnings", [])) + result.warnings}`, causing LangGraph's `add` reducer to duplicate existing warnings and errors across state transitions.
5. **Unsafe Cross-Thread SQLAlchemy Session in `BackgroundTasks`:**
   - `backend/app/api/bugs.py` and `backend/app/api/analysis.py` passed FastAPI's request-scoped `db: Session` into `background_tasks.add_task(run_analysis_background, db, bug_id)`, which executes in a thread pool executor after the HTTP request lifecycle can close the session.
6. **Broken Auto-Diagnose Orchestration Flow (`POST /api/diagnose`):**
   - `frontend/src/pages/PasteTab.jsx` defaults `autoDiagnose = true` and calls `POST /api/diagnose`, then switches to `DiagnosisView`, which mounts `AnalysisPanel` and polls `GET /api/bugs/{bug_id}/analysis`.
   - `POST /api/diagnose` in `backend/app/api/diagnosis.py` never triggered the LangGraph orchestration pipeline or persisted a `BugAnalysis` record, causing `GET /api/bugs/{bug_id}/analysis` to return HTTP `404 ANALYSIS_NOT_FOUND`.
   - Additionally, `App.jsx` did not switch to `Diagnosis Dashboard` when submitting a report with auto-diagnose unchecked ("Save Bug Report Only"), leaving live `AnalysisPanel` polling hidden unless the user manually clicked the submission in the drawer.

---

## 3. Fixes Applied

1. **`backend/app/agents/triage/agent.py`**:
   - Added `_UNSET = object()` sentinel default for `llm_client` so `TriageAgent(llm_client=None)` deterministically enforces rule-only execution, while `TriageAgent()` resolves from configured settings.
2. **`backend/app/rag/retrieval.py` (Created)**:
   - Implemented `RetrievalService` backed by ChromaDB `Indexer` (`historical-defects`) returning deduplicated historical defect evidence (`bug_id`, `summary`, `component`, `error_pattern`, `resolution`, `similarity`) and supporting `TriageAgent._fetch_retrieval_prior`.
3. **`backend/app/rag/standardise.py`, `chunking.py`, `indexer.py`, `build_index.py`**:
   - Fixed `"None"` coercion for `component` and `resolution_text`; extracted real fix descriptions from historical committer/developer/reviewer comments when `resolution_text` is omitted.
   - Preserved normalized enum values (`severity`, `priority`, `status`, `resolution`).
   - Enriched chunk metadata with `defect_id`, `summary`, `error_pattern`, and `resolution_text`, fixed stack trace line logic, and wired `--rebuild` to `Indexer.reset_collection()`.
   - Rebuilt ChromaDB index: **9 defects -> 36 clean chunks** indexed with `all-MiniLM-L6-v2` embeddings.
4. **`backend/app/orchestration/graph.py`**:
   - Updated `log_analysis_node`, `triage_after_log_node`, and `merge_context_node` to return incremental state deltas instead of `{**state, ...}` so `operator.add` reducers do not duplicate warnings or errors.
5. **`backend/app/services/analysis_service.py`, `bugs.py`, `analysis.py`**:
   - Updated `run_analysis_background` to accept the SQLAlchemy `Engine`/`bind` (`db.get_bind()`) and open an isolated thread-local `Session(bind=bind)` inside `_execute_analysis_with_bind`.
6. **`backend/app/api/diagnosis.py` & `frontend/src/App.jsx`**:
   - Wired `POST /api/diagnose` to trigger the LangGraph orchestration pipeline (`run_analysis_sync` / `run_analysis_background`) when `ANALYSIS_ON_SUBMIT=True` so `GET /api/bugs/{bug_id}/analysis` succeeds immediately after PasteTab submission.
   - Updated `handleBugDiagnosed` in `App.jsx` to switch to the Diagnosis Dashboard whenever a bug is saved/submitted.

---

## 4. Verification Results

- **ChromaDB Knowledge Base:** `RetrievalService().get_index_count()` = **36 chunks** across **9 historical defects** (`mozilla`, `eclipse`, `apache`), returning valid similarity-ranked defect metadata (`bug_id`, `summary`, `component`, `error_pattern`, `resolution`, `similarity`).
- **Backend Test Suite (`pytest -c backend/pytest.ini`):** **174 passed, 0 failed** (100% pass rate).
- **Frontend Production Build (`npm run build`):** Succeeded in `~300ms`, zero errors.
- **Submission -> Orchestration Flow:** Verified `POST /api/bugs` and `POST /api/diagnose` both trigger `triage` and `log_analysis` agents and return combined `BugContext` via `GET /api/bugs/{bug_id}/analysis` (`200 OK`, `analysis_status: complete`).
