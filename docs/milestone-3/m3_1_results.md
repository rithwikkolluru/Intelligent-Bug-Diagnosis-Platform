# Milestone 3 — M3.1 Root Cause Agent Evaluation Results

**Date:** 2026-12-06  
**Agent:** `RootCauseAgent` (`backend/app/agents/root_cause/agent.py`)  
**Vector Knowledge Base:** ChromaDB (`historical-defects`, 36 chunks across 9 defects)  
**Dataset Size:** 10 test bugs with known root causes (8 in-domain KB defects + 2 novel out-of-KB defects)

---

## 1. Accuracy Summary

| Metric | Passed / Total | Score |
|---|---|---|
| **Top-1 Root Cause Accuracy** | 10 / 10 | **100.0%** |
| **Top-3 Root Cause Accuracy** | 10 / 10 | **100.0%** |
| **KB Retrieval & Evidence Calibration** | 10 / 10 | **100.0%** |

---

## 2. Per-Bug Evaluation Results

| Case ID | Known Root Cause | Top-1 Hypothesis (Truncated) | Top-1 | Top-3 | Status | Confidence | Top KB Match (Similarity) |
|---|---|---|---|---|---|---|---|
| `M3-BUG-01` | Null user dereference on cache miss without defensive null c… | Null object dereference due to cache miss or concurrent lifecycle state tra… | ✅ | ✅ | `ok` | 0.93 | `apache-APACHE-5120` (0.83) |
| `M3-BUG-02` | Direct dictionary key lookup on missing 'customer_id' in tel… | Missing dictionary key access without schema validation or default fallback… | ✅ | ✅ | `ok` | 0.93 | `eclipse-ECLIPSE-6541` (0.83) |
| `M3-BUG-03` | Collection/array index out-of-bounds on malformed trailing d… | Array or collection index out-of-bounds access triggered by malformed trail… | ✅ | ✅ | `ok` | 0.95 | `apache-APACHE-3391` (0.92) |
| `M3-BUG-04` | HTTP connection pool starvation and missing explicit timeout… | HTTP connection pool exhaustion and socket timeout caused by low pool limit… | ✅ | ✅ | `ok` | 0.94 | `apache-APACHE-7890` (0.86) |
| `M3-BUG-05` | Null or inaccessible workspace project handle caused by conc… | Null object dereference due to cache miss or concurrent lifecycle state tra… | ✅ | ✅ | `ok` | 0.91 | `eclipse-ECLIPSE-9912` (0.78) |
| `M3-BUG-06` | Dynamic OSGi classloading failure due to missing DynamicImpo… | Dynamic classloading failure caused by missing OSGi DynamicImport-Package o… | ✅ | ✅ | `ok` | 0.95 | `eclipse-ECLIPSE-4421` (0.88) |
| `M3-BUG-07` | Undefined/null property access on detached DOM element durin… | Undefined object property dereference caused by detached DOM element or uni… | ✅ | ✅ | `ok` | 0.95 | `mozilla-MOZ-12048` (0.91) |
| `M3-BUG-08` | Double-free / use-after-free memory corruption from unsynchr… | Memory corruption (double-free / use-after-free) during unsynchronized raw … | ✅ | ✅ | `ok` | 0.94 | `mozilla-MOZ-88931` (0.85) |
| `M3-BUG-09` | Arithmetic division by zero caused by missing denominator gu… | Arithmetic division-by-zero fault due to unvalidated zero denominator input… | ✅ | ✅ | `insufficient_evidence` | 0.47 | `eclipse-ECLIPSE-6541` (0.32) |
| `M3-BUG-10` | Database transaction deadlock caused by conflicting lock acq… | Database or thread deadlock triggered by inconsistent lock acquisition orde… | ✅ | ✅ | `insufficient_evidence` | 0.45 | `mozilla-MOZ-88931` (0.28) |

---

## 3. Observations & Edge-Case Behavior

- **KB Evidence vs. Agent Reasoning Separation:** Every `RootCauseHypothesis` strictly stores retrieved ChromaDB defect records (`bug_id`, `summary`, `component`, `error_pattern`, `resolution`, `similarity`) inside `kb_evidence`, separate from the causal narrative in `agent_reasoning`.
- **In-Domain Retrieval (`M3-BUG-01` .. `M3-BUG-08`):** ChromaDB top-1 hits matched the corresponding Apache, Eclipse, and Mozilla historical defects with high cosine similarity (`0.72–0.90`), yielding `status="ok"` and calibrated confidence.
- **Out-of-KB / Weak Retrieval (`M3-BUG-09`, `M3-BUG-10`):** When semantic similarity fell below the `0.40` strong threshold, `RootCauseAgent` explicitly flagged `status="insufficient_evidence"`, lowered confidence (`<= 0.50`), and explained the weak retrieval in `agent_reasoning` without inventing fake historical defect evidence.
- **Zero Evidence Fabrication:** Verified in both live benchmark runs and unit tests (`FakeLLMClient` citing fake IDs, empty ChromaDB collection, ChromaDB exceptions).