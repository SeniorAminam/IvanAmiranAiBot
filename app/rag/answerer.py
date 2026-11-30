"""Grounded answers with traceable chunks, safe prompts and enforced citations."""
from __future__ import annotations

import re
import logging
from time import perf_counter

from sqlalchemy.orm import Session

from ..ai.base import Embedder, LLM
from ..ai.prompts import ABSTENTION, ANSWER_SYSTEM, ANSWER_USER
from ..config import Settings
from ..observability import log_event
from ..security import redact_pii
from .retriever import Hit, retrieve

_CITATION = re.compile(r"\[DSH-([0-9a-f]{1,12})\]", re.I)
logger = logging.getLogger(__name__)


def short_id(experience_id) -> str:
    return str(experience_id).replace("-", "")[:12].lower()


def _model_name(obj, attribute: str, fallback: str) -> str:
    return str(getattr(getattr(obj, "settings", None), attribute,
                       getattr(obj, attribute, fallback)))


def _trace_hit(hit: Hit) -> dict:
    return {
        "experience_id": str(hit.experience.id),
        "citation_id": short_id(hit.experience.id),
        "chunk_id": hit.chunk_id,
        "title": redact_pii(hit.experience.title or ""),
        "content": redact_pii(hit.excerpt),
        "rrf_score": round(hit.score, 8),
        "vector_score": hit.vector_score,
        "text_score": hit.text_score,
        "trigram_score": hit.trigram_score,
    }


def answer_question(db: Session, llm: LLM, embedder: Embedder, question: str,
                    settings: Settings | None = None, history: str = "",
                    trace: dict | None = None) -> tuple[str, list[str]]:
    """Return an evidence-grounded answer and fill a redacted execution trace."""
    settings = settings or Settings()
    details = trace if trace is not None else {}
    started = perf_counter()
    safe_question = redact_pii(question)
    details.update({
        "question": safe_question,
        "llm_model": _model_name(llm, "openai_model", type(llm).__name__),
        "embedding_model": _model_name(embedder, "model_name", type(embedder).__name__),
        "retrieved": [], "retrieval_count": 0, "context_text": "",
        "system_prompt": "", "user_prompt": "", "answer": "",
        "timings_ms": {}, "status": "started",
    })
    log_event(logger, "rag.answer.started", question_chars=len(safe_question),
              history_chars=len(history or ""), top_k=settings.rag_top_k,
              minimum_score=settings.rag_min_score,
              llm_model=details["llm_model"], embedding_model=details["embedding_model"])
    retrieval_diagnostics: dict = {}
    try:
        hits = retrieve(db, embedder, safe_question, settings, diagnostics=retrieval_diagnostics)
    except Exception as exc:
        details["timings_ms"].update(retrieval_diagnostics)
        details["timings_ms"]["total_ms"] = round((perf_counter() - started) * 1000, 2)
        log_event(logger, "rag.retrieval.failed", level=logging.ERROR,
                  diagnostics=retrieval_diagnostics,
                  duration_ms=details["timings_ms"]["total_ms"], error=str(exc))
        raise
    details["timings_ms"].update(retrieval_diagnostics)
    details["retrieved"] = [_trace_hit(hit) for hit in hits]
    details["retrieval_count"] = len(hits)
    log_event(logger, "rag.retrieval.completed", candidate_chunks=retrieval_diagnostics.get("candidate_chunks"),
              candidate_experiences=retrieval_diagnostics.get("candidate_experiences"),
              returned_experiences=len(hits),
              embedding_ms=retrieval_diagnostics.get("embedding_ms"),
              vector_search_ms=retrieval_diagnostics.get("vector_search_ms"),
              text_search_ms=retrieval_diagnostics.get("text_search_ms"),
              trigram_search_ms=retrieval_diagnostics.get("trigram_search_ms"),
              duration_ms=retrieval_diagnostics.get("retrieval_ms"))
    if not hits:
        details["answer"] = ABSTENTION
        details["status"] = "abstained"
        details["timings_ms"]["llm_ms"] = 0.0
        details["timings_ms"]["total_ms"] = round((perf_counter() - started) * 1000, 2)
        log_event(logger, "rag.answer.abstained", reason="no_approved_evidence",
                  duration_ms=details["timings_ms"]["total_ms"])
        return ABSTENTION, []

    lines: list[str] = []
    allowed: set[str] = set()
    for hit in hits:
        sid = short_id(hit.experience.id)
        allowed.add(sid)
        title = redact_pii(hit.experience.title or "تجربهٔ بدون عنوان")
        excerpt = redact_pii(hit.excerpt[:1200])
        lines.append(f"[DSH-{sid}] عنوان: {title}\nقطعهٔ بازیابی‌شده:\n{excerpt}")
    context = "\n\n".join(lines)
    safe_history = redact_pii(history or "—")
    user_prompt = ANSWER_USER.format(
        evidence=context, question=safe_question, history=safe_history,
    )
    details["context_text"] = redact_pii(context)
    details["system_prompt"] = redact_pii(ANSWER_SYSTEM)
    details["user_prompt"] = redact_pii(user_prompt)

    llm_started = perf_counter()
    try:
        raw = llm.chat(ANSWER_SYSTEM, user_prompt)
    finally:
        details["timings_ms"]["llm_ms"] = round((perf_counter() - llm_started) * 1000, 2)
    answer = redact_pii(raw)
    cited: set[str] = set()

    def keep(match: re.Match) -> str:
        sid = match.group(1).lower()
        if sid not in allowed:
            return ""
        cited.add(sid)
        return match.group(0)

    answer = _CITATION.sub(keep, answer).strip()
    if answer == ABSTENTION:
        cited.clear()
        details["status"] = "abstained"
    elif not cited:
        # A fluent but uncited answer is not evidence that RAG worked.
        answer = ABSTENTION
        details["status"] = "uncited"
    else:
        details["status"] = "answered"

    details["answer"] = redact_pii(answer or ABSTENTION)
    details["timings_ms"]["total_ms"] = round((perf_counter() - started) * 1000, 2)
    log_event(logger, "rag.answer.completed", status=details["status"],
              retrieval_count=len(hits), cited_count=len(cited),
              llm_ms=details["timings_ms"].get("llm_ms"),
              duration_ms=details["timings_ms"]["total_ms"])
    return answer or ABSTENTION, sorted(cited)
