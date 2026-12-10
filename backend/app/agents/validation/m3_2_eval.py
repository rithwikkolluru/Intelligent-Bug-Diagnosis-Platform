"""
M3.2 Duplicate Detection Agent Evaluation Benchmark.

Evaluates precision, recall, and 3x3 confusion matrix across known duplicate pairs,
related pairs, and unrelated ('new') bugs against ChromaDB historical defects,
and writes `docs/milestone-3/m3_2_results.md`.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.agents.duplicate_detection.agent import DuplicateDetectionAgent
from app.agents.duplicate_detection.schemas import DuplicateDetectionInput

ROOT_DIR = Path(__file__).resolve().parents[4]
CLASSES = ("duplicate", "related", "new")


@dataclass
class DuplicateEvalCase:
    case_id: str
    expected_class: str  # "duplicate" | "related" | "new"
    title: str
    description: str
    stack_trace: str
    exception_type: str | None = None
    component: str | None = None
    expected_match_id: str | None = None


EVAL_CASES: list[DuplicateEvalCase] = [
    # --- Known Duplicate Pairs (expected similarity >= 0.85) ---
    DuplicateEvalCase(
        case_id="M3-DUP-01",
        expected_class="duplicate",
        title="NullPointerException in AuthenticationService.authenticate()",
        description=(
            "User login fails with HTTP 500 error during high traffic periods. "
            "When the user object is not found in the cache, the authentication handler crashes trying to access credentials."
        ),
        stack_trace=(
            "java.lang.NullPointerException: Cannot invoke \"com.example.User.getPasswordHash()\" because \"user\" is null\n"
            "    at com.example.service.AuthenticationService.authenticate(AuthenticationService.java:54)"
        ),
        exception_type="NullPointerException",
        component="Tomcat:Security",
        expected_match_id="apache-APACHE-5120",
    ),
    DuplicateEvalCase(
        case_id="M3-DUP-02",
        expected_class="duplicate",
        title="KeyError 'customer_id' during stream batch transformation",
        description=(
            "Stream ingestion fails when incoming telemetry payload does not contain expected customer_id key "
            "inside metadata dictionary."
        ),
        stack_trace=(
            "Traceback (most recent call last):\n"
            "  File \"/app/etl/transformer.py\", line 82, in process_batch\n"
            "    customer_id = record['metadata']['customer_id']\n"
            "KeyError: 'customer_id'"
        ),
        exception_type="KeyError",
        component="PyDev:Pipeline",
        expected_match_id="eclipse-ECLIPSE-6541",
    ),
    DuplicateEvalCase(
        case_id="M3-DUP-03",
        expected_class="duplicate",
        title="SIGSEGV in CacheBuffer::release() double free",
        description=(
            "Memory corruption and crash during concurrent HTTP cache invalidation when deallocating raw network socket buffers."
        ),
        stack_trace=(
            "#0  0x00007ffff7a24c37 in __GI_raise () at raise.c:51\n"
            "#2  0x0000000000401824 in CacheBuffer::release () at cache_buffer.cpp:112"
        ),
        exception_type="SIGSEGV",
        component="Network:Cache",
        expected_match_id="mozilla-MOZ-88931",
    ),
    DuplicateEvalCase(
        case_id="M3-DUP-04",
        expected_class="duplicate",
        title="TypeError: Cannot read properties of undefined in DOM event dispatch",
        description=(
            "Event dispatcher crashes when bubbling custom events through a detached DOM sub-tree. "
            "The target element reference is nullified before bubble completion."
        ),
        stack_trace=(
            "TypeError: Cannot read properties of undefined (reading 'dispatchEvent')\n"
            "    at EventTarget.bubble (dom.js:142:15)"
        ),
        exception_type="TypeError",
        component="Core:DOM",
        expected_match_id="mozilla-MOZ-12048",
    ),
    # --- Known Related Pairs (0.60 <= expected similarity < 0.85) ---
    DuplicateEvalCase(
        case_id="M3-REL-01",
        expected_class="related",
        title="NullPointerException in UserProfileService when user session missing",
        description=(
            "Profile endpoint returns 500 Internal Server Error because user session lookup returns null under load."
        ),
        stack_trace="java.lang.NullPointerException: user session is null at UserProfileService.load(UserProfileService.java:39)",
        exception_type="NullPointerException",
        component="Auth:Session",
        expected_match_id="apache-APACHE-5120",
    ),
    DuplicateEvalCase(
        case_id="M3-REL-02",
        expected_class="related",
        title="CSV parser index out of bounds on empty trailing column",
        description=(
            "Batch importer crashes with ArrayIndexOutOfBoundsException when splitting CSV rows with trailing separator."
        ),
        stack_trace="java.lang.ArrayIndexOutOfBoundsException: Index 5 out of bounds at CsvImporter.splitRow(CsvImporter.java:61)",
        exception_type="ArrayIndexOutOfBoundsException",
        component="Commons:Lang",
        expected_match_id="apache-APACHE-3391",
    ),
    DuplicateEvalCase(
        case_id="M3-REL-03",
        expected_class="related",
        title="HTTP client connection pool starvation during microservice spike",
        description=(
            "Upstream REST calls hang and fail with ConnectionPoolTimeoutException when concurrent threads exceed route limits."
        ),
        stack_trace="org.apache.http.conn.ConnectionPoolTimeoutException at RestGateway.call(RestGateway.java:104)",
        exception_type="ConnectionPoolTimeoutException",
        component="HttpComponents:Client",
        expected_match_id="apache-APACHE-7890",
    ),
    DuplicateEvalCase(
        case_id="M3-REL-04",
        expected_class="related",
        title="TypeError undefined property when rendering detached React modal",
        description=(
            "UI throws Cannot read properties of undefined during click event propagation on an unmounted component."
        ),
        stack_trace="TypeError: Cannot read properties of undefined at ModalContainer.jsx:48",
        exception_type="TypeError",
        component="Core:DOM",
        expected_match_id="mozilla-MOZ-12048",
    ),
    # --- Unrelated / New Bugs (expected similarity < 0.60) ---
    DuplicateEvalCase(
        case_id="M3-NEW-01",
        expected_class="new",
        title="ZeroDivisionError in quarterly billing tax ratio calculation",
        description="Invoice generator divides total revenue by zero active seats on suspended enterprise accounts.",
        stack_trace="ZeroDivisionError: division by zero at billing/tax.py:42",
        exception_type="ZeroDivisionError",
        component="Billing:Tax",
    ),
    DuplicateEvalCase(
        case_id="M3-NEW-02",
        expected_class="new",
        title="PostgreSQL deadlock detected during parallel inventory reservation",
        description="Concurrent checkout transactions acquire row locks in opposite order causing database deadlock abort.",
        stack_trace="psycopg2.errors.DeadlockDetected: deadlock detected at inventory.py:119",
        exception_type="DeadlockDetected",
        component="Database:Postgres",
    ),
    DuplicateEvalCase(
        case_id="M3-NEW-03",
        expected_class="new",
        title="OutOfMemoryError: Java heap space during PDF report export",
        description="Generating large 500MB PDF exports buffers entire byte stream in heap memory causing JVM OOM.",
        stack_trace="java.lang.OutOfMemoryError: Java heap space at PdfExporter.render(PdfExporter.java:210)",
        exception_type="OutOfMemoryError",
        component="Reporting:PDF",
    ),
    DuplicateEvalCase(
        case_id="M3-NEW-04",
        expected_class="new",
        title="TLS certificate verification failed on webhook callback",
        description="Outbound webhook dispatcher rejects self-signed partner SSL certificate with SSLError.",
        stack_trace="ssl.SSLCertVerificationError: certificate verify failed at webhook_sender.py:77",
        exception_type="SSLCertVerificationError",
        component="Security:TLS",
    ),
]


def evaluate_m3_2_benchmark(
    duplicate_threshold: float | None = None,
    related_threshold: float | None = None,
) -> dict[str, Any]:
    agent = DuplicateDetectionAgent(
        duplicate_threshold=duplicate_threshold,
        related_threshold=related_threshold,
    )

    confusion: dict[str, dict[str, int]] = {
        exp: {pred: 0 for pred in CLASSES} for exp in CLASSES
    }
    case_rows: list[dict[str, Any]] = []

    for idx, case in enumerate(EVAL_CASES, start=1):
        inp = DuplicateDetectionInput(
            bug_id=f"eval-{idx}",
            title=case.title,
            description=case.description,
            component=case.component,
            exception_type=case.exception_type,
            stack_trace=case.stack_trace,
        )
        res = agent.run(inp)
        out = res.output
        assert out is not None
        pred_class = out.status
        confusion[case.expected_class][pred_class] += 1

        top_match = out.matches[0] if out.matches else None
        case_rows.append({
            "case_id": case.case_id,
            "expected": case.expected_class,
            "predicted": pred_class,
            "correct": pred_class == case.expected_class,
            "top_match_id": top_match.bug_id if top_match else None,
            "top_similarity": top_match.similarity if top_match else 0.0,
        })

    per_class: dict[str, dict[str, float | int]] = {}
    for cls in CLASSES:
        tp = confusion[cls][cls]
        fp = sum(confusion[other][cls] for other in CLASSES if other != cls)
        fn = sum(confusion[cls][other] for other in CLASSES if other != cls)
        precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 0.0
        recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 0.0
        per_class[cls] = {"tp": tp, "fp": fp, "fn": fn, "precision": precision, "recall": recall}

    total = len(case_rows)
    correct = sum(1 for r in case_rows if r["correct"])
    accuracy = round(correct / total, 4) if total else 0.0

    return {
        "total": total,
        "correct": correct,
        "accuracy": accuracy,
        "thresholds": {"duplicate": agent.duplicate_threshold, "related": agent.related_threshold},
        "per_class": per_class,
        "confusion_matrix": confusion,
        "cases": case_rows,
    }


def generate_results_markdown(summary: dict[str, Any]) -> str:
    cm = summary["confusion_matrix"]
    pc = summary["per_class"]
    th = summary["thresholds"]

    lines = [
        "# Milestone 3 — M3.2 Duplicate Detection Agent Evaluation Results",
        "",
        "**Date:** 2026-12-06  ",
        "**Agent:** `DuplicateDetectionAgent` (`backend/app/agents/duplicate_detection/agent.py`)  ",
        "**Embedding Model:** `sentence-transformers/all-MiniLM-L6-v2` (ChromaDB Cosine Space)  ",
        f"**Thresholds:** `duplicate >= {th['duplicate']:.2f}`, `related >= {th['related']:.2f}`, `new < {th['related']:.2f}`  ",
        f"**Evaluation Set:** {summary['total']} test cases (4 duplicate pairs, 4 related pairs, 4 unrelated bugs)",
        "",
        "---",
        "",
        "## 1. Per-Class Precision & Recall",
        "",
        f"**Overall Accuracy:** **{summary['accuracy'] * 100:.1f}%** ({summary['correct']} / {summary['total']})",
        "",
        "| Class | TP | FP | FN | Precision | Recall |",
        "|---|---|---|---|---|---|",
    ]
    for cls in CLASSES:
        m = pc[cls]
        lines.append(
            f"| `{cls}` | {m['tp']} | {m['fp']} | {m['fn']} | **{m['precision'] * 100:.1f}%** | **{m['recall'] * 100:.1f}%** |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 2. Confusion Matrix (Actual vs. Predicted)",
        "",
        "| Actual \\ Predicted | `duplicate` | `related` | `new` |",
        "|---|---|---|---|",
    ])
    for exp in CLASSES:
        lines.append(
            f"| **`{exp}`** | {cm[exp]['duplicate']} | {cm[exp]['related']} | {cm[exp]['new']} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 3. Per-Case Breakdown",
        "",
        "| Case ID | Expected | Predicted | Match | Top ChromaDB Match | Similarity |",
        "|---|---|---|---|---|---|",
    ])
    for r in summary["cases"]:
        lines.append(
            f"| `{r['case_id']}` | `{r['expected']}` | `{r['predicted']}` | "
            f"{'✅' if r['correct'] else '❌'} | `{r['top_match_id'] or 'None'}` | {r['top_similarity']:.4f} |"
        )

    return "\n".join(lines)


if __name__ == "__main__":
    summary = evaluate_m3_2_benchmark()
    print(f"Overall Accuracy: {summary['accuracy'] * 100:.1f}% ({summary['correct']}/{summary['total']})")
    for cls, metrics in summary["per_class"].items():
        print(f"  {cls}: precision={metrics['precision']:.2f}, recall={metrics['recall']:.2f}")
    md = generate_results_markdown(summary)
    out_path = ROOT_DIR / "docs" / "milestone-3" / "m3_2_results.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    print(f"Wrote {out_path}")
