"""Hybrid retrieval over derived memory documents plus not-yet-projected deltas."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.features.memory.projection_repository import MemoryProjectionRepository
from app.features.memory.repository import AssistantMemoryRepository
from app.features.memory.snapshot import MemorySnapshotExporter
from app.integrations.embeddings import embed_text, embed_texts
from app.integrations.vector_store.qdrant import (
    delete_points_by_payload,
    ensure_collection,
    search_similar_points_filtered,
    upsert_point,
)

DOCUMENTS = ("USER.md", "SOUL.md", "MEMORY.md")
META_PATTERN = re.compile(r"<!--\s*memory-meta:\s*(\{.*?\})\s*-->")
WORD_PATTERN = re.compile(r"[A-Za-z0-9_+#.-]+|[\u4e00-\u9fff]")


@dataclass(frozen=True)
class MemoryChunk:
    chunk_id: str
    document_type: str
    heading: str
    content: str
    memory_ids: tuple[str, ...]
    canonical_keys: tuple[str, ...]
    source_message_ids: tuple[str, ...]
    relevance: float = 0.0

    def with_relevance(self, value: float) -> "MemoryChunk":
        return MemoryChunk(**{**self.__dict__, "relevance": float(value)})


def parse_memory_documents(workspace: Path) -> list[MemoryChunk]:
    chunks: list[MemoryChunk] = []
    for name in DOCUMENTS:
        path = workspace / name
        if not path.exists():
            continue
        document_type = path.stem
        heading = ""
        section: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                if heading:
                    parsed = _parse_section(document_type, heading, section)
                    if parsed:
                        chunks.append(parsed)
                heading, section = line[3:].strip(), []
            elif heading:
                section.append(line)
        if heading:
            parsed = _parse_section(document_type, heading, section)
            if parsed:
                chunks.append(parsed)
    return chunks


def _parse_section(document_type: str, heading: str, lines: list[str]) -> MemoryChunk | None:
    body = "\n".join(lines).strip()
    match = META_PATTERN.search(body)
    if not match:
        return None
    try:
        meta = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    content = META_PATTERN.sub("", body).strip()
    memory_ids = tuple(str(value) for value in meta.get("memory_ids") or [])
    canonical_keys = tuple(str(value) for value in meta.get("canonical_keys") or [])
    source_ids = tuple(str(value) for value in meta.get("source_message_ids") or [])
    seed = f"{document_type}:{heading}:{'|'.join(memory_ids)}"
    return MemoryChunk(
        chunk_id=str(uuid5(NAMESPACE_URL, seed)), document_type=document_type, heading=heading,
        content=content, memory_ids=memory_ids, canonical_keys=canonical_keys,
        source_message_ids=source_ids,
    )


class MemoryProjectionIndex:
    """Write the current Markdown projection to the dedicated Qdrant collection."""

    def index(self, *, user_id: str, workspace: str | Path, snapshot_hash: str) -> dict[str, Any]:
        chunks = parse_memory_documents(Path(workspace))
        if not chunks:
            return {"indexed": True, "chunk_count": 0, "collection": settings.qdrant_memory_collection}
        vectors = embed_texts([f"{chunk.heading}\n{chunk.content}" for chunk in chunks])
        ensure_collection(settings.qdrant_memory_collection, len(vectors[0]))
        delete_points_by_payload(
            collection_name=settings.qdrant_memory_collection, key="user_id", value=user_id
        )
        for chunk, vector in zip(chunks, vectors, strict=True):
            upsert_point(
                collection_name=settings.qdrant_memory_collection,
                point_id=chunk.chunk_id,
                vector=vector,
                payload={
                    "user_id": user_id, "document_type": chunk.document_type,
                    "heading": chunk.heading, "content": chunk.content,
                    "memory_ids": list(chunk.memory_ids), "canonical_keys": list(chunk.canonical_keys),
                    "source_message_ids": list(chunk.source_message_ids), "snapshot_hash": snapshot_hash,
                    "chunk_id": chunk.chunk_id,
                },
            )
        return {"indexed": True, "chunk_count": len(chunks), "collection": settings.qdrant_memory_collection}


class MemoryRetriever:
    """Build a bounded context from SOUL core, file RAG and database deltas."""

    def __init__(self, db: Session, *, runtime_root: str | Path = Path("/app/runtime")) -> None:
        self.db = db
        self.exporter = MemorySnapshotExporter(runtime_root=runtime_root)
        self.states = MemoryProjectionRepository(db)
        self.memories = AssistantMemoryRepository(db)

    def recall(
        self, *, user_id: str, query: str, recent_messages: list[dict[str, Any]] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        limit = max(1, limit or settings.memory_rag_limit)
        recent_messages = recent_messages or []
        workspace = self.exporter.workspace_path(user_id=user_id)
        chunks = parse_memory_documents(workspace)
        state = self.states.get(user_id=user_id)
        projected_ids = {memory_id for chunk in chunks for memory_id in chunk.memory_ids}
        recent_source_ids = {
            str(message.get("id") or message.get("message_id"))
            for message in recent_messages if message.get("id") or message.get("message_id")
        }

        soul_core = [chunk for chunk in chunks if chunk.document_type == "SOUL"][:3]
        soul_core_ids = {chunk.chunk_id for chunk in soul_core}
        candidates = [
            chunk for chunk in chunks
            if chunk.chunk_id not in soul_core_ids
            and not recent_source_ids.intersection(chunk.source_message_ids)
        ]
        ranked = self._hybrid_rank(
            user_id=user_id, query=query, candidates=candidates,
            vector_indexed=bool((state or {}).get("projection_metadata", {}).get("vector_indexed")),
        )
        selected = mmr_select(ranked, limit=limit, lambda_value=settings.memory_mmr_lambda)

        delta = self.memories.list_updated_after(
            user_id=user_id,
            updated_after=(state or {}).get("last_memory_updated_at"),
            limit=max(20, limit * 4),
        )
        selected_ids = projected_ids | {memory_id for chunk in selected for memory_id in chunk.memory_ids}
        safe_delta = self._deduplicate_delta(delta, selected_ids=selected_ids, recent_source_ids=recent_source_ids)
        snapshot = self.exporter.public_metadata(self.exporter.read_snapshot(user_id=user_id))
        delta_cursor = (state or {}).get("last_memory_updated_at")
        return {
            "count": len(selected) + len(safe_delta),
            "soul_core": [self._chunk_dict(chunk) for chunk in soul_core],
            "rag_items": [self._chunk_dict(chunk) for chunk in selected],
            "delta_items": [self._memory_dict(item) for item in safe_delta[:limit]],
            "memory_snapshot": snapshot,
            "retrieval": {
                "strategy": "hybrid_bm25_dense_mmr",
                "mmr_lambda": settings.memory_mmr_lambda,
                "projected_chunk_count": len(chunks),
                "delta_cursor": delta_cursor.isoformat() if hasattr(delta_cursor, "isoformat") else delta_cursor,
            },
        }

    def _hybrid_rank(
        self, *, user_id: str, query: str, candidates: list[MemoryChunk], vector_indexed: bool
    ) -> list[MemoryChunk]:
        lexical = bm25_scores(query, candidates)
        dense: dict[str, float] = {}
        if vector_indexed and query.strip():
            try:
                points = search_similar_points_filtered(
                    collection_name=settings.qdrant_memory_collection, vector=embed_text(query),
                    filter_key="user_id", filter_value=user_id, limit=max(20, len(candidates)),
                )
                dense = {str((point.payload or {}).get("chunk_id") or point.id): float(point.score) for point in points}
            except Exception:
                dense = {}
        ranked = [
            chunk.with_relevance(0.55 * lexical.get(chunk.chunk_id, 0.0) + 0.45 * dense.get(chunk.chunk_id, 0.0))
            for chunk in candidates
        ]
        return sorted(ranked, key=lambda item: (item.relevance, item.document_type == "SOUL"), reverse=True)

    @staticmethod
    def _deduplicate_delta(
        items: list[dict[str, Any]], *, selected_ids: set[str], recent_source_ids: set[str]
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        detailed_ids: set[str] = set(selected_ids)
        for item in items:
            memory_id = str(item.get("id") or "")
            source_ref = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
            source_ids = _source_ids(source_ref)
            if memory_id in selected_ids or recent_source_ids.intersection(source_ids):
                continue
            if item.get("memory_kind") != "compressed_summary":
                detailed_ids.add(memory_id)
                result.append(item)
        for item in items:
            if item.get("memory_kind") != "compressed_summary":
                continue
            memory_id = str(item.get("id") or "")
            source_ref = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
            contained = {str(value) for value in source_ref.get("memory_ids") or []}
            if memory_id not in selected_ids and not detailed_ids.intersection(contained):
                result.append(item)
        return result

    @staticmethod
    def _chunk_dict(chunk: MemoryChunk) -> dict[str, Any]:
        return {
            "chunk_id": chunk.chunk_id, "document_type": chunk.document_type,
            "heading": chunk.heading, "content": chunk.content,
            "memory_ids": list(chunk.memory_ids), "relevance": round(chunk.relevance, 4),
        }

    @staticmethod
    def _memory_dict(item: dict[str, Any]) -> dict[str, Any]:
        return {
            key: item.get(key) for key in (
                "id", "key", "memory_kind", "scope_type", "summary", "confidence", "source", "source_ref"
            )
        }


def bm25_scores(query: str, chunks: list[MemoryChunk]) -> dict[str, float]:
    query_terms = _tokens(query)
    if not query_terms or not chunks:
        return {chunk.chunk_id: 0.0 for chunk in chunks}
    documents = [_tokens(f"{chunk.heading} {chunk.content}") for chunk in chunks]
    average_length = sum(len(document) for document in documents) / max(1, len(documents))
    document_frequency = Counter(term for term in set(query_terms) for document in documents if term in document)
    scores: dict[str, float] = {}
    for chunk, document in zip(chunks, documents, strict=True):
        frequencies = Counter(document)
        score = 0.0
        for term in query_terms:
            frequency = frequencies[term]
            if not frequency:
                continue
            frequency_docs = document_frequency[term]
            inverse = math.log(1 + (len(documents) - frequency_docs + 0.5) / (frequency_docs + 0.5))
            denominator = frequency + 1.5 * (1 - 0.75 + 0.75 * len(document) / max(1.0, average_length))
            score += inverse * frequency * 2.5 / denominator
        scores[chunk.chunk_id] = score
    maximum = max(scores.values(), default=0.0)
    return {key: value / maximum if maximum else 0.0 for key, value in scores.items()}


def mmr_select(chunks: list[MemoryChunk], *, limit: int, lambda_value: float = 0.75) -> list[MemoryChunk]:
    remaining, selected = list(chunks), []
    lambda_value = min(1.0, max(0.0, lambda_value))
    while remaining and len(selected) < limit:
        def score(candidate: MemoryChunk) -> float:
            redundancy = max((_similarity(candidate, item) for item in selected), default=0.0)
            return lambda_value * candidate.relevance - (1 - lambda_value) * redundancy
        best = max(remaining, key=score)
        remaining.remove(best)
        selected.append(best)
    return selected


def _tokens(value: str) -> list[str]:
    base = [token.lower() for token in WORD_PATTERN.findall(value or "")]
    chinese = "".join(token for token in base if len(token) == 1 and "\u4e00" <= token <= "\u9fff")
    return base + [chinese[index:index + 2] for index in range(max(0, len(chinese) - 1))]


def _similarity(left: MemoryChunk, right: MemoryChunk) -> float:
    left_tokens, right_tokens = set(_tokens(left.content)), set(_tokens(right.content))
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens)


def _source_ids(source_ref: dict[str, Any]) -> set[str]:
    values = {str(source_ref[key]) for key in ("message_id", "source_message_id") if source_ref.get(key)}
    values.update(str(value) for value in source_ref.get("message_ids") or [])
    return values


__all__ = [
    "MemoryChunk", "MemoryProjectionIndex", "MemoryRetriever", "bm25_scores",
    "mmr_select", "parse_memory_documents",
]
