# Agent Prompt Changelog

## v1.1.0 (2026-12-06) - Milestone 3 M3.1
- **Root Cause Agent (v1):** RAG-grounded causal analysis prompt (`root_cause/v1.md`) generating ranked root cause hypotheses strictly separating retrieved ChromaDB KB evidence citations from agent reasoning, with mandatory anti-fabrication rules and confidence lowering on weak/empty retrieval.

## v1.0.0 (2026-11-22) - Milestone 2 Baseline
- **Log Analysis Agent (v1):** Structured stack trace and log extractor with strict schema matching `LogAnalysisResult`. Instructs LLM to identify exception type, root error message, failure point, and execution code path. Guarded with untrusted data delimiters and prompt-injection defense.
- **Triage Agent (v1):** Defect classification prompt implementing 4-tier Severity (`Critical`, `High`, `Medium`, `Low`), Priority (`P1`, `P2`, `P3`, `P4`), and candidate Component matching. Embeds the official triage rubric. All few-shot examples are completely synthetic and exclude held-out evaluation pairs.
