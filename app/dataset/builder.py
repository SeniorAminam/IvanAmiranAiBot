"""Build training datasets from approved, consented, PII-free knowledge only."""
from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import DatasetRun, Experience, ExperienceStatus
from ..security import can_train_on, detect_pii, redact_pii

SPLITS = ("train", "validation", "test")


def _record(exp: Experience) -> tuple[dict, str]:
    """Return a redacted export and all source text that must pass the PII gate."""
    answer_parts = []
    for heading, key in (
        ("خلاصه", "summary"), ("نکات کلیدی", "key_points"), ("روشهای اجرایی", "methods"),
        ("شرایط استفاده", "conditions"), ("استثناها", "exceptions"),
        ("ریسکها", "risks"), ("محدودیتها", "limitations"),
    ):
        value = getattr(exp, key, None)
        if value:
            answer_parts.append(f"{heading}: " + (
                "\n".join(f"- {v}" for v in value) if isinstance(value, list) else str(value)
            ))
    clarifications = (exp.structured or {}).get("clarifications", [])
    for item in clarifications if isinstance(clarifications, list) else []:
        if isinstance(item, dict):
            question = str(item.get("question", ""))
            answer = str(item.get("answer", ""))
            if question or answer:
                answer_parts.append(f"پرسش تکمیلی: {question}\nپاسخ کارشناس: {answer}")
    raw_answer = "\n".join(answer_parts)
    raw_title = exp.title or ""
    raw_topic = exp.topic or ""
    raw_category = (exp.structured or {}).get("evidence_type", "تجربه شخصی") if exp.structured else "تجربه شخصی"
    raw_tags = exp.tags or []
    pii_scan_text = "\n".join([
        raw_title, raw_topic, str(raw_category),
        *(str(tag) for tag in raw_tags), raw_answer,
    ])
    record = {
        "source_id": str(exp.id),
        "instruction": redact_pii(f"در زمینه املاک، {raw_title}؟"),
        "input": redact_pii(raw_topic),
        "output": redact_pii(raw_answer),
        "category": redact_pii(str(raw_category)),
        "tags": [redact_pii(str(tag)) for tag in raw_tags],
    }
    return record, pii_scan_text


def _chat_record(item: dict) -> dict:
    """Unsloth-ready chat sample: the Gemma chat template is applied at training time."""
    user = item["instruction"]
    if item.get("input"):
        user = f"{user}\n{item['input']}"
    return {"messages": [{"role": "user", "content": user},
                         {"role": "assistant", "content": item["output"]}]}


def _split(source_id: str) -> str:
    bucket = int.from_bytes(hashlib.sha256(source_id.encode()).digest()[:4], "big") % 100
    return "train" if bucket < 80 else "validation" if bucket < 90 else "test"


def build_dataset(db: Session, settings: Settings | None = None,
                  created_by: uuid.UUID | None = None) -> DatasetRun:
    settings = settings or Settings()
    run = DatasetRun(
        id=uuid.uuid4(),
        params={"split": "80/10/10 by source_id"},
        created_by=created_by,
    )
    db.add(run)
    db.commit()

    experiences = db.execute(
        select(Experience).where(Experience.status == ExperienceStatus.approved)
    ).scalars().all()
    records, seen, pii_hits, dropped = [], set(), 0, 0
    for exp in experiences:
        if not can_train_on(exp, db):
            dropped += 1
            continue
        item, pii_scan_text = _record(exp)
        # Scan every exported text field before redaction, not only the answer.
        if detect_pii(pii_scan_text):
            pii_hits += 1
            continue
        fingerprint = hashlib.sha256(
            (item["instruction"] + item["output"]).strip().encode()
        ).hexdigest()
        if fingerprint in seen:
            dropped += 1
            continue
        seen.add(fingerprint)
        item["split"] = _split(item["source_id"])
        records.append(item)

    root = settings.dataset_dir / str(run.id)
    root.mkdir(parents=True, exist_ok=True)
    counts = Counter(item["split"] for item in records)
    for name in SPLITS:
        rows = [item for item in records if item["split"] == name]
        with (root / f"{name}.jsonl").open("w", encoding="utf-8") as fh:
            for item in rows:
                fh.write(json.dumps({k: v for k, v in item.items() if k != "split"},
                                    ensure_ascii=False) + "\n")
        # Same split, chat/messages format: what Unsloth expects for Gemma.
        with (root / f"{name}.chat.jsonl").open("w", encoding="utf-8") as fh:
            for item in rows:
                fh.write(json.dumps(_chat_record(item), ensure_ascii=False) + "\n")
    with (root / "knowledge.jsonl").open("w", encoding="utf-8") as fh:
        for item in records:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    with (root / "dataset_sources.jsonl").open("w", encoding="utf-8") as fh:
        for item in records:
            fh.write(json.dumps({"source_id": item["source_id"],
                                 "consent": "approved + storage + training"}, ensure_ascii=False) + "\n")
    metadata = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "run_id": str(run.id),
        "model_format": "unsloth: {split}.chat.jsonl (messages) + {split}.jsonl (alpaca)",
        "counts": dict(counts),
        "total": len(records),
        "split_policy": "sha256(source_id) bucket; no source appears in two splits",
    }
    (root / "dataset_metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "dataset_quality_report.json").write_text(json.dumps({
        "rejected_pii": pii_hits,
        "rejected_duplicate_or_no_consent": dropped,
        "candidate_experiences": len(experiences),
        "source_overlap_between_splits": 0,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    run.status = "done"
    run.counts = {**dict(counts), "pii_rejected": pii_hits, "dropped": dropped}
    run.artifact_path = str(root)
    db.commit()
    return run
