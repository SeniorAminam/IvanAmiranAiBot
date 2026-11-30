"""Hybrid retrieval over approved knowledge with current-consent filtering."""
from __future__ import annotations

from dataclasses import dataclass
import math
from time import perf_counter
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ..ai.base import Embedder
from ..config import Settings
from ..models import Experience, ExperienceStatus


@dataclass(frozen=True)
class Hit:
    experience: Experience
    score: float
    excerpt: str
    chunk_id: str = ""
    vector_score: float | None = None
    text_score: float | None = None
    trigram_score: float | None = None


def rrf(rankings: list[list[tuple[str, float]]], k: int = 60) -> dict[str, float]:
    """Reciprocal rank fusion over ranked lists of unique document ids."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        seen: set[str] = set()
        for rank, (doc_id, _raw) in enumerate(ranking, start=1):
            if doc_id in seen:
                continue
            seen.add(doc_id)
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return scores


def _best_per_experience(rows) -> dict[str, tuple]:
    """Keep only the strongest chunk per experience for each retrieval method."""
    best: dict[str, tuple] = {}
    for row in rows:
        experience_id = str(row[1])
        if experience_id not in best or float(row[2]) > float(best[experience_id][2]):
            best[experience_id] = row
    return best


def _ranked_ids(best: dict[str, tuple]) -> list[tuple[str, float]]:
    return sorted(
        ((experience_id, float(row[2])) for experience_id, row in best.items()),
        key=lambda pair: pair[1], reverse=True,
    )


def retrieve(db: Session, llm: Embedder, question: str, settings: Settings | None = None,
             diagnostics: dict | None = None) -> list[Hit]:
    """Return the best evidence chunk for each approved, currently consented experience."""
    settings = settings or Settings()
    diag = diagnostics if diagnostics is not None else {}
    started = perf_counter()
    k = max(1, settings.rag_top_k)
    if not question.strip():
        diag.update({"embedding_ms": 0.0, "vector_search_ms": 0.0,
                     "text_search_ms": 0.0, "trigram_search_ms": 0.0,
                     "retrieval_ms": 0.0, "candidate_chunks": 0})
        return []

    mark = perf_counter()
    vectors = llm.embed([question])
    diag["embedding_ms"] = round((perf_counter() - mark) * 1000, 2)
    if not vectors or not vectors[0]:
        raise ValueError("embedding model returned no vector for the query")
    vector = vectors[0]
    if len(vector) != settings.embedding_dim:
        raise ValueError(
            f"query embedding dimension mismatch: expected {settings.embedding_dim}, got {len(vector)}"
        )
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("embedding model returned a non-finite query vector")
    like = f"%{question[:120]}%"

    # Each retrieval path filters before LIMIT. A user's revoked storage consent
    # therefore removes their chunks from answers immediately, without deleting
    # the immutable source or historical audit data.
    eligible = """
        FROM knowledge_chunks kc
        JOIN experiences e ON e.id = kc.experience_id
        JOIN LATERAL (
            SELECT c.granted
            FROM consents c
            WHERE c.user_id = e.expert_id AND c.kind = :consent_kind
            ORDER BY c.created_at DESC, c.id DESC
            LIMIT 1
        ) latest_consent ON TRUE
        WHERE e.status = :approved_status AND latest_consent.granted IS TRUE
    """

    mark = perf_counter()
    vector_rows = db.execute(text(f"""
        SELECT kc.id::text AS chunk_id, kc.experience_id::text AS experience_id,
               1 - (kc.embedding <=> :vec) AS score, kc.content
        {eligible}
        ORDER BY kc.embedding <=> :vec LIMIT :k
    """), {"vec": str(vector), "k": k, "approved_status": ExperienceStatus.approved.value,
          "consent_kind": "knowledge_storage"}).all()
    diag["vector_search_ms"] = round((perf_counter() - mark) * 1000, 2)

    mark = perf_counter()
    text_rows = db.execute(text(f"""
        SELECT kc.id::text AS chunk_id, kc.experience_id::text AS experience_id,
               ts_rank_cd(kc.search_text, plainto_tsquery('simple', :q)) AS score,
               kc.content
        {eligible}
          AND (kc.search_text @@ plainto_tsquery('simple', :q) OR kc.content ILIKE :like)
        ORDER BY score DESC LIMIT :k
    """), {"q": question, "like": like, "k": k,
          "approved_status": ExperienceStatus.approved.value,
          "consent_kind": "knowledge_storage"}).all()
    diag["text_search_ms"] = round((perf_counter() - mark) * 1000, 2)

    mark = perf_counter()
    trgm_rows = db.execute(text(f"""
        SELECT kc.id::text AS chunk_id, kc.experience_id::text AS experience_id,
               similarity(kc.content, :q) AS score, kc.content
        {eligible}
          AND kc.content % :q
        ORDER BY score DESC LIMIT :k
    """), {"q": question, "k": k,
          "approved_status": ExperienceStatus.approved.value,
          "consent_kind": "knowledge_storage"}).all()
    diag["trigram_search_ms"] = round((perf_counter() - mark) * 1000, 2)

    vector_best = _best_per_experience(vector_rows)
    text_best = _best_per_experience(text_rows)
    trgm_best = _best_per_experience(trgm_rows)
    rankings = [_ranked_ids(rows) for rows in (vector_best, text_best, trgm_best)]
    fused = rrf(rankings)
    diag["candidate_chunks"] = len(vector_rows) + len(text_rows) + len(trgm_rows)
    diag["candidate_experiences"] = len(fused)
    diag["returned_experiences"] = 0

    if not fused:
        diag["retrieval_ms"] = round((perf_counter() - started) * 1000, 2)
        return []

    # Prefer the chunk that received the strongest cross-method rank support.
    chunk_votes: dict[str, dict[str, float]] = {}
    chunk_rows: dict[str, dict[str, tuple]] = {}
    for best in (vector_best, text_best, trgm_best):
        ranked = sorted(best.items(), key=lambda pair: float(pair[1][2]), reverse=True)
        for rank, (experience_id, row) in enumerate(ranked, start=1):
            chunk_id = str(row[0])
            chunk_votes.setdefault(experience_id, {})[chunk_id] = (
                chunk_votes.setdefault(experience_id, {}).get(chunk_id, 0.0) + 1.0 / (60 + rank)
            )
            chunk_rows.setdefault(experience_id, {})[chunk_id] = row

    ids = list(fused)
    experiences = {
        str(exp.id): exp for exp in db.execute(
            select(Experience).where(
                Experience.id.in_([UUID(uid) for uid in ids]),
                Experience.status == ExperienceStatus.approved,
            )
        ).scalars()
    }
    hits: list[Hit] = []
    for experience_id in sorted(fused, key=fused.get, reverse=True):
        if experience_id not in experiences:
            continue
        vector_row = vector_best.get(experience_id)
        # Retain the configured semantic floor for vector candidates. Pure
        # lexical/trigram matches remain useful when vector search misses them.
        if vector_row and float(vector_row[2]) < settings.rag_min_score:
            continue
        votes = chunk_votes.get(experience_id, {})
        if not votes:
            continue
        chunk_id = max(votes, key=votes.get)
        chosen = chunk_rows[experience_id][chunk_id]
        text_row = text_best.get(experience_id)
        trigram_row = trgm_best.get(experience_id)
        hits.append(Hit(
            experience=experiences[experience_id], score=fused[experience_id],
            excerpt=str(chosen[3]), chunk_id=chunk_id,
            vector_score=float(vector_row[2]) if vector_row else None,
            text_score=float(text_row[2]) if text_row else None,
            trigram_score=float(trigram_row[2]) if trigram_row else None,
        ))
        if len(hits) >= k:
            break

    diag["returned_experiences"] = len(hits)
    diag["retrieval_ms"] = round((perf_counter() - started) * 1000, 2)
    return hits
