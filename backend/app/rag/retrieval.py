from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.rag.embedding import EmbeddingModel
from app.rag.indexer import Indexer

logger = logging.getLogger(__name__)

SUBMITTED_COLLECTION_NAME = "submitted-bugs"


class RetrievalService:
    """Semantic similarity retrieval service backed by ChromaDB historical and submitted defects."""

    def __init__(
        self,
        indexer: Indexer | None = None,
        submitted_indexer: Indexer | None = None,
        collection_name: str | None = None,
        chroma_path: str | Path | None = None,
    ) -> None:
        self._indexer = indexer or Indexer(collection_name=collection_name, chroma_path=chroma_path)
        self._submitted_indexer = submitted_indexer or Indexer(
            collection_name=SUBMITTED_COLLECTION_NAME,
            chroma_path=chroma_path if chroma_path is not None else self._indexer.chroma_path,
        )

    def get_index_count(self) -> int:
        return self._indexer.get_count()

    def get_total_defect_chunks_count(self) -> int:
        return self._indexer.get_count() + self._submitted_indexer.get_count()

    def index_submitted_bug(
        self,
        *,
        bug_id: int | str,
        title: str,
        description: str,
        stack_trace: str | None = None,
        component: str | None = None,
        error_pattern: str | None = None,
        root_cause: str | None = None,
        resolution: str | None = None,
    ) -> bool:
        """Embed and upsert a submitted bug into the ChromaDB submitted-bugs collection."""
        if self._submitted_indexer.collection is None:
            return False

        canonical_id = f"submitted-{bug_id}"
        parts = [title.strip(), description.strip()]
        if stack_trace and stack_trace.strip():
            parts.append("\n".join(stack_trace.strip().splitlines()[:8]))
        text = "\n\n".join(p for p in parts if p)
        if not text:
            return False

        first_trace_line = ""
        if stack_trace and stack_trace.strip():
            first_trace_line = stack_trace.strip().splitlines()[0].strip()[:200]

        chunk = {
            "chunk_id": f"{canonical_id}::submission::0",
            "text": text,
            "metadata": {
                "defect_id": canonical_id,
                "raw_bug_id": str(bug_id),
                "summary": title.strip()[:200] or description.strip()[:120],
                "project": "submitted",
                "component": (component or "Unknown").strip() or "Unknown",
                "error_pattern": (error_pattern or first_trace_line or title.strip())[:200],
                "root_cause": (root_cause or "")[:500],
                "resolution_text": (resolution or "")[:500],
                "resolution": "submitted",
                "has_stack_trace": bool(stack_trace and stack_trace.strip()),
            },
        }
        try:
            model = EmbeddingModel()
            embedding = model.embed_text(text)
            self._submitted_indexer.upsert([chunk], [embedding])
            return True
        except Exception as exc:
            logger.warning("Failed to index submitted bug %s in ChromaDB: %s", bug_id, exc)
            return False

    @staticmethod
    def _parse_raw_results(
        raw: dict[str, Any],
        *,
        min_similarity: float = 0.0,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        docs = raw.get("documents", [[]])[0] if raw.get("documents") else []
        ids = raw.get("ids", [[]])[0] if raw.get("ids") else []
        metas = raw.get("metadatas", [[]])[0] if raw.get("metadatas") else []
        dists = raw.get("distances", [[]])[0] if raw.get("distances") else []

        by_defect: dict[str, dict[str, Any]] = {}
        excluded = exclude_ids or set()

        for idx, doc in enumerate(docs):
            chunk_id = ids[idx] if idx < len(ids) else ""
            meta = metas[idx] if idx < len(metas) and metas[idx] else {}
            dist = dists[idx] if idx < len(dists) and dists[idx] is not None else 1.0
            similarity = round(max(0.0, min(1.0, 1.0 - float(dist))), 4)

            if similarity < min_similarity:
                continue

            defect_id = str(
                meta.get("defect_id")
                or (chunk_id.split("::")[0] if "::" in str(chunk_id) else chunk_id)
                or ""
            ).strip()
            raw_bug_id = str(meta.get("raw_bug_id") or "").strip()
            if not defect_id:
                continue
            if defect_id in excluded or (raw_bug_id and raw_bug_id in excluded):
                continue

            summary = str(meta.get("summary") or "").strip()
            if not summary and doc:
                summary = doc.splitlines()[0].strip()[:150]

            component = str(meta.get("component") or "Unknown").strip() or "Unknown"
            error_pattern = str(meta.get("error_pattern") or "").strip()
            if not error_pattern and "::stack_trace::" in str(chunk_id) and doc:
                error_pattern = doc.splitlines()[0].strip()[:200]
            if not error_pattern:
                error_pattern = summary[:150]

            root_cause_val = str(meta.get("root_cause") or "").strip() or None
            resolution_text = str(meta.get("resolution_text") or "").strip()
            resolution_status = str(meta.get("resolution") or "").strip()
            if resolution_text:
                resolution: str | None = resolution_text
            elif "::resolution::" in str(chunk_id) or "::comment::" in str(chunk_id):
                resolution = doc.strip()[:300]
            elif resolution_status and resolution_status not in ("unknown", "submitted"):
                resolution = resolution_status
            else:
                resolution = None

            existing = by_defect.get(defect_id)
            if existing is None or similarity > existing["similarity"]:
                by_defect[defect_id] = {
                    "id": defect_id,
                    "bug_id": defect_id,
                    "summary": summary,
                    "component": component,
                    "error_pattern": error_pattern,
                    "root_cause": root_cause_val,
                    "resolution": resolution,
                    "resolution_status": resolution_status or "unknown",
                    "severity": str(meta.get("severity") or "unknown"),
                    "priority": str(meta.get("priority") or "unknown"),
                    "project": str(meta.get("project") or "unknown"),
                    "source_url": str(meta.get("source_url") or ""),
                    "similarity": similarity,
                    "text": doc,
                    "chunk_id": chunk_id,
                    "metadata": meta,
                }

        return by_defect

    def search_defects(
        self,
        query: str,
        top_k: int = 5,
        min_similarity: float = 0.0,
        exclude_bug_id: str | int | None = None,
        where: dict[str, Any] | None = None,
        include_submitted: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Query ChromaDB and return deduplicated defect-level evidence records sorted by similarity.
        When `include_submitted=True`, searches both historical defects and previously submitted bugs.
        """
        if not query or not query.strip():
            return []

        exclude_ids: set[str] = set()
        if exclude_bug_id is not None:
            raw_ex = str(exclude_bug_id).strip()
            if raw_ex:
                exclude_ids.add(raw_ex)
                exclude_ids.add(f"submitted-{raw_ex}")

        merged: dict[str, dict[str, Any]] = {}

        if self._indexer.get_count() > 0:
            fetch_k = min(max(top_k * 3, top_k), self._indexer.get_count())
            raw_hist = self._indexer.query(query_text=query.strip(), k=fetch_k, where=where)
            merged.update(self._parse_raw_results(raw_hist, min_similarity=min_similarity, exclude_ids=exclude_ids))

        if include_submitted and self._submitted_indexer.get_count() > 0:
            fetch_sub_k = min(max(top_k * 2, top_k), self._submitted_indexer.get_count())
            raw_sub = self._submitted_indexer.query(query_text=query.strip(), k=fetch_sub_k, where=where)
            sub_hits = self._parse_raw_results(raw_sub, min_similarity=min_similarity, exclude_ids=exclude_ids)
            for k, v in sub_hits.items():
                if k not in merged or v["similarity"] > merged[k]["similarity"]:
                    merged[k] = v

        ranked = sorted(merged.values(), key=lambda x: x["similarity"], reverse=True)
        return ranked[:top_k]

    def search(self, query: str, top_k: int = 5, **kwargs: Any) -> list[dict[str, Any]]:
        """Alias used by TriageAgent._fetch_retrieval_prior and callers expecting defect hits."""
        return self.search_defects(query=query, top_k=top_k, **kwargs)

    def get_defect_detail(self, defect_id: str) -> dict[str, Any] | None:
        """Fetch full stored metadata and text for a historical or submitted defect by ID."""
        target_id = defect_id.strip()
        if not target_id:
            return None

        for indexer in (self._indexer, self._submitted_indexer):
            if indexer.collection is None or indexer.get_count() == 0:
                continue
            try:
                res = indexer.collection.get(where={"defect_id": target_id}, limit=10)
                ids = res.get("ids") or []
                if not ids:
                    continue
                docs = res.get("documents") or []
                metas = res.get("metadatas") or []
                meta = metas[0] if metas and metas[0] else {}
                combined_text = "\n\n".join(str(d) for d in docs if d)
                return {
                    "id": target_id,
                    "bug_id": target_id,
                    "summary": str(meta.get("summary") or (docs[0].splitlines()[0] if docs else target_id)),
                    "component": str(meta.get("component") or "Unknown"),
                    "error": str(meta.get("error_pattern") or ""),
                    "root_cause": str(meta.get("root_cause") or "") or None,
                    "resolution": str(meta.get("resolution_text") or meta.get("resolution") or "fixed"),
                    "project": str(meta.get("project") or "unknown"),
                    "severity": str(meta.get("severity") or "unknown"),
                    "priority": str(meta.get("priority") or "unknown"),
                    "status": str(meta.get("status") or "unknown"),
                    "source_url": str(meta.get("source_url") or "") or None,
                    "details": combined_text[:1500],
                }
            except Exception as exc:
                logger.warning("Failed fetching defect detail for %s: %s", target_id, exc)
        return None
