# Milestone 3 — M3.2 Duplicate Detection Agent Evaluation Results

**Date:** 2026-12-06  
**Agent:** `DuplicateDetectionAgent` (`backend/app/agents/duplicate_detection/agent.py`)  
**Embedding Model:** `sentence-transformers/all-MiniLM-L6-v2` (ChromaDB Cosine Space)  
**Thresholds:** `duplicate >= 0.85`, `related >= 0.60`, `new < 0.60`  
**Evaluation Set:** 12 test cases (4 duplicate pairs, 4 related pairs, 4 unrelated bugs)

---

## 1. Per-Class Precision & Recall

**Overall Accuracy:** **91.7%** (11 / 12)

| Class | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| `duplicate` | 4 | 0 | 0 | **100.0%** | **100.0%** |
| `related` | 3 | 0 | 1 | **100.0%** | **75.0%** |
| `new` | 4 | 1 | 0 | **80.0%** | **100.0%** |

---

## 2. Confusion Matrix (Actual vs. Predicted)

| Actual \ Predicted | `duplicate` | `related` | `new` |
|---|---|---|---|
| **`duplicate`** | 4 | 0 | 0 |
| **`related`** | 0 | 3 | 1 |
| **`new`** | 0 | 0 | 4 |

---

## 3. Per-Case Breakdown

| Case ID | Expected | Predicted | Match | Top ChromaDB Match | Similarity |
|---|---|---|---|---|---|
| `M3-DUP-01` | `duplicate` | `duplicate` | ✅ | `apache-APACHE-5120` | 0.9355 |
| `M3-DUP-02` | `duplicate` | `duplicate` | ✅ | `eclipse-ECLIPSE-6541` | 0.9394 |
| `M3-DUP-03` | `duplicate` | `duplicate` | ✅ | `mozilla-MOZ-88931` | 0.9369 |
| `M3-DUP-04` | `duplicate` | `duplicate` | ✅ | `mozilla-MOZ-12048` | 0.9828 |
| `M3-REL-01` | `related` | `related` | ✅ | `apache-APACHE-5120` | 0.6335 |
| `M3-REL-02` | `related` | `related` | ✅ | `apache-APACHE-3391` | 0.7864 |
| `M3-REL-03` | `related` | `related` | ✅ | `apache-APACHE-7890` | 0.6859 |
| `M3-REL-04` | `related` | `new` | ❌ | `mozilla-MOZ-12048` | 0.5119 |
| `M3-NEW-01` | `new` | `new` | ✅ | `eclipse-ECLIPSE-6541` | 0.2891 |
| `M3-NEW-02` | `new` | `new` | ✅ | `mozilla-MOZ-88931` | 0.3239 |
| `M3-NEW-03` | `new` | `new` | ✅ | `mozilla-MOZ-88931` | 0.3351 |
| `M3-NEW-04` | `new` | `new` | ✅ | `apache-APACHE-5120` | 0.3288 |