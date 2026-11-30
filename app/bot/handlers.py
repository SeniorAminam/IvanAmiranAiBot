"""Persian bot state machine. Depends only on the messaging port."""
from __future__ import annotations

import uuid
import logging
from datetime import datetime, timezone
from hashlib import sha256
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..admin.bot import ADMIN_BUTTON, handle_admin_update, is_admin, show_admin_home
from ..ai import get_embedder, get_llm
from ..audio.storage import get_storage
from ..config import Settings
from ..knowledge.service import (
    answer_clarification, create_experience, get_or_create_user,
)
from ..memory.service import (
    active_conversation, append_turn, clear_state, get_state, get_topic,
    recent_turns, set_state, set_topic,
)
from ..messaging.base import IncomingMessage, MessageKind, MessagingPort
from ..models import AnswerTrace, ConsentKind, Experience, ExperienceStatus, MediaFile, MediaKind, Role
from ..observability import log_event
from ..rag.answerer import answer_question
from ..security import grant_consent, has_consent, redact_pii, safe_error
from ..worker.jobs import save_text_media
from ..worker.queue import enqueue
from ..worker.jobs import analyze_media, transcribe_media

logger = logging.getLogger(__name__)

MENU = [
    ["🎙 ثبت تجربه با ویس", "✍️ ثبت تجربه متنی"],
    ["🧠 گفتگو با هوش مصنوعی", "📚 تجربیات من"],
    ["📊 آمار مشارکت", "ℹ️ راهنما", "🔐 تنظیمات حریم خصوصی"],
]
WELCOME = (
    "به دستیار دانش املاک ایوان امیران خوش آمدید.\n"
    "تجربه واقعی خود را ثبت کنید تا در پاسخ‌های آینده مورد استفاده قرار گیرد.\n"
    "برای ذخیره دانش و استفاده آموزشی، تنظیمات حریم خصوصی را بررسی کنید."
)
HELP = (
    "راهنما:\n"
    "🎙 ویس بفرستید تا تبدیل به متن و تجربه شود.\n"
    "✍️ متن تجربه خود را ارسال کنید.\n"
    "🧠 درباره املاک بپرسید؛ پاسخ از تجربیات تأییدشده است.\n"
    "📚 وضعیت تجربیات خود را ببینید.\n"
    "🔐 رضایت خود را مدیریت کنید."
)
PRIVACY_MENU = [
    ["✅ ذخیره دانش", "❌ لغو ذخیره دانش"],
    ["✅ استفاده آموزشی", "❌ لغو استفاده آموزشی"],
    ["🔙 بازگشت به منو"],
]
PRIVACY = (
    "حریم خصوصی:\n"
    "✅ ذخیره دانش — اجازه نگهداری تجربه در پایگاه دانش\n"
    "❌ لغو ذخیره دانش\n"
    "✅ استفاده آموزشی — اجازه جداگانه برای دیتاست آموزش مدل\n"
    "❌ لغو استفاده آموزشی\n"
    "فایل صوتی و متن خام همیشه محفوظ نگهداری میشوند."
)
_AUDIO_MIMES = {
    "audio/ogg", "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav",
    "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/aac", "audio/webm", "audio/opus",
}
_STATUS_FA = {
    ExperienceStatus.draft: "پیشنویس", ExperienceStatus.needs_clarification: "نیاز به توضیح",
    ExperienceStatus.pending_review: "در انتظار تأیید", ExperienceStatus.approved: "تأییدشده",
    ExperienceStatus.rejected: "ردشده",
}
# Stable action names in the logs; the Persian button label itself is not a log key.
_ACTIONS = {
    "/start": "start", "شروع": "start", "🔙 بازگشت به منو": "menu",
    "🎙 ثبت تجربه با ویس": "experience_voice", "✍️ ثبت تجربه متنی": "experience_text",
    "🧠 گفتگو با هوش مصنوعی": "chat", "📚 تجربیات من": "my_experiences",
    "📊 آمار مشارکت": "my_stats", "ℹ️ راهنما": "help",
    "🔐 تنظیمات حریم خصوصی": "privacy", "/admin": "admin_panel",
    ADMIN_BUTTON: "admin_panel",
    "✅ ذخیره دانش": "consent_storage_on", "❌ لغو ذخیره دانش": "consent_storage_off",
    "✅ استفاده آموزشی": "consent_training_on", "❌ لغو استفاده آموزشی": "consent_training_off",
}


def _log_interaction(user, msg: IncomingMessage, text: str, admin: bool, state: dict) -> None:
    """Audit trail of what a person did in the bot, without storing raw media."""
    fields = {"user_id": str(user.id), "bale_user_id": msg.sender_id,
              "is_admin": admin, "step": state.get("step"), "kind": msg.kind.value}
    action = _ACTIONS.get(text)
    if action:
        log_event(logger, "bot.user.action", action=action, **fields)
    elif text:
        log_event(logger, "bot.user.text", chars=len(text),
                  preview=redact_pii(text).replace("\n", " ")[:200], **fields)
    elif msg.kind in {MessageKind.voice, MessageKind.audio, MessageKind.document}:
        log_event(logger, "bot.user.audio", file_bytes=msg.file_size,
                  mime_type=msg.mime_type, **fields)


def _send(messenger: MessagingPort, chat_id: str, text: str, *, menu: bool = True,
          keyboard: list[list[str]] | None = None) -> None:
    selected = keyboard
    if selected is None and menu:
        selected = [*MENU]
        if str(chat_id) in Settings().admin_user_ids:
            selected.append([ADMIN_BUTTON])
    messenger.send_text(chat_id, text[:4096], selected)


def handle_message(db: Session, msg: IncomingMessage, messenger: MessagingPort) -> None:
    started = perf_counter()
    log_event(logger, "bot.handler.started", kind=msg.kind.value,
              message_id=msg.message_id, text_chars=len(msg.text or msg.caption or ""),
              file_bytes=msg.file_size)
    try:
        _handle_message(db, msg, messenger)
    except Exception as exc:
        log_event(logger, "bot.handler.failed", level=logging.ERROR,
                  duration_ms=round((perf_counter() - started) * 1000, 1),
                  error=safe_error(exc))
        raise
    log_event(logger, "bot.handler.completed",
              duration_ms=round((perf_counter() - started) * 1000, 1))


def _handle_message(db: Session, msg: IncomingMessage, messenger: MessagingPort) -> None:
    settings = Settings()
    if not msg.sender_id:
        log_event(logger, "bot.update.ignored", reason="missing_sender_id")
        return
    user = get_or_create_user(db, msg.sender_id, msg.sender_name)
    admin = is_admin(settings, msg.sender_id)
    if admin and user.role != Role.manager:
        user.role = Role.manager
        db.commit()
        log_event(logger, "admin.identity.registered", user_id=str(user.id), bale_user_id=msg.sender_id)
    chat_id = msg.sender_id
    if msg.kind == MessageKind.callback:
        if admin:
            handle_admin_update(db, msg, messenger, user, settings)
        else:
            if msg.callback_id:
                try:
                    messenger.answer_callback_query(msg.callback_id, "دسترسی مجاز نیست")
                except Exception as exc:
                    log_event(logger, "admin.callback.ack_failed", level=logging.WARNING,
                              bale_user_id=msg.sender_id, error=safe_error(exc))
            log_event(logger, "admin.callback.denied", level=logging.WARNING,
                      bale_user_id=msg.sender_id)
        return
    state = get_state(msg.sender_id)
    text = (msg.text or msg.caption or "").strip()
    _log_interaction(user, msg, text, admin, state)

    if admin and text in {"/admin", ADMIN_BUTTON}:
        clear_state(msg.sender_id)
        log_event(logger, "admin.menu.opened", user_id=str(user.id))
        show_admin_home(messenger, chat_id)
        return
    if admin and handle_admin_update(db, msg, messenger, user, settings):
        return

    if text in {"/start", "شروع", "🔙 بازگشت به منو"}:
        set_state(msg.sender_id, {"step": "chat"})
        _send(messenger, chat_id, WELCOME)
        return

    if text == "🎙 ثبت تجربه با ویس":
        set_state(msg.sender_id, {"step": "voice"})
        _send(messenger, chat_id, "لطفاً ویس یا فایل صوتی تجربه خود را ارسال کنید.", menu=False)
        return
    if text == "✍️ ثبت تجربه متنی":
        set_state(msg.sender_id, {"step": "text"})
        _send(messenger, chat_id, "تجربه خود را بنویسید و ارسال کنید.", menu=False)
        return
    if text == "🧠 گفتگو با هوش مصنوعی":
        set_state(msg.sender_id, {"step": "chat"})
        _send(messenger, chat_id, "سؤال خود را درباره املاک بپرسید.")
        return
    if text == "ℹ️ راهنما":
        _send(messenger, chat_id, HELP)
        return
    if text == "🔐 تنظیمات حریم خصوصی":
        storage_status = "فعال" if has_consent(db, user.id, ConsentKind.knowledge_storage) else "غیرفعال"
        train_status = "فعال" if has_consent(db, user.id, ConsentKind.model_training) else "غیرفعال"
        _send(messenger, chat_id,
              f"{PRIVACY}\nوضعیت ذخیره دانش: {storage_status}\nوضعیت آموزش: {train_status}",
              menu=False, keyboard=PRIVACY_MENU)
        return
    if text in {"✅ ذخیره دانش", "❌ لغو ذخیره دانش", "✅ استفاده آموزشی", "❌ لغو استفاده آموزشی"}:
        return _handle_consent(db, messenger, user, text)

    if text == "📚 تجربیات من":
        rows = db.execute(
            select(Experience).where(Experience.expert_id == user.id)
            .order_by(Experience.created_at.desc()).limit(5)
        ).scalars().all()
        lines = [f"• {e.title} — {_STATUS_FA.get(e.status, e.status.value)}" for e in rows]
        _send(messenger, chat_id, "\n".join(lines) or "تاکنون تجربیاتی ثبت نکردهاید.")
        return
    if text == "📊 آمار مشارکت":
        rows = db.execute(
            select(Experience.status).where(Experience.expert_id == user.id)
        ).scalars().all()
        _send(messenger, chat_id, f"تعداد تجربیات ثبتشده: {len(rows)}")
        return

    if state.get("step") == "awaiting_clarification" and msg.kind == MessageKind.text:
        exp = db.get(Experience, uuid.UUID(str(state.get("experience_id"))))
        if exp and exp.expert_id == user.id:
            answer_clarification(db, exp, text)
            clear_state(msg.sender_id)
            _send(messenger, chat_id, "پاسخ به تجربه اصلی متصل شد. متشکرم.")
            return

    if state.get("step") == "voice" and msg.kind in {MessageKind.voice, MessageKind.audio, MessageKind.document}:
        if msg.kind == MessageKind.document and (msg.mime_type not in _AUDIO_MIMES):
            _send(messenger, chat_id, "لطفاً فایل صوتی ارسال کنید.", menu=False)
            return
        _ingest_audio(db, msg, user, messenger, settings)
        return

    if state.get("step") == "text" and msg.kind == MessageKind.text:
        if not text or len(text) > 8000:
            _send(messenger, chat_id, "متن تجربه باید بین ۱ تا ۸۰۰۰ نویسه باشد.", menu=False)
            return
        if not has_consent(db, user.id, ConsentKind.knowledge_storage):
            _send(messenger, chat_id,
                  "برای ثبت تجربه، ابتدا رضایت «✅ ذخیره دانش» را در تنظیمات حریم خصوصی فعال کنید.",
                  menu=False, keyboard=PRIVACY_MENU)
            return
        media = save_text_media(db, user, text)
        if media.expert_id != user.id:
            # sha256 dedupe is global; never attach someone else's experience to this user.
            _send(messenger, chat_id, "این متن پیش‌تر توسط کارشناس دیگری ثبت شده است.", menu=False)
            clear_state(msg.sender_id)
            return
        job_id = enqueue(db, "analyze", str(media.id), analyze_media, str(media.id))
        clear_state(msg.sender_id)
        _send(messenger, chat_id, f"تجربه ثبت شد و در صف تحلیل است.\nشناسه پردازش: {job_id}")
        return

    if msg.kind == MessageKind.text and text:
        _answer_chat(db, msg, user, messenger, text, settings)
        return

    if msg.kind in {MessageKind.voice, MessageKind.audio, MessageKind.document}:
        _send(messenger, chat_id, "برای ثبت این فایل، ابتدا «🎙 ثبت تجربه با ویس» را انتخاب کنید.",
              menu=False)
        return

    _send(messenger, chat_id, HELP)


def _handle_consent(db: Session, messenger: MessagingPort, user, text: str) -> None:
    mapping = {
        "✅ ذخیره دانش": (ConsentKind.knowledge_storage, True),
        "❌ لغو ذخیره دانش": (ConsentKind.knowledge_storage, False),
        "✅ استفاده آموزشی": (ConsentKind.model_training, True),
        "❌ لغو استفاده آموزشی": (ConsentKind.model_training, False),
    }
    kind, granted = mapping.get(text, (None, False))
    if kind is None:
        return
    grant_consent(db, user, kind, granted)
    log_event(logger, "consent.updated", user_id=str(user.id), kind=kind.value, granted=granted)
    message = "تنظیمات حریم خصوصی به‌روزرسانی شد."
    if granted and kind == ConsentKind.knowledge_storage:
        # Keep the pending step so the next message is recorded without a retry.
        message += "\nحالا متن یا ویس تجربه‌تان را بفرستید."
    _send(messenger, user.bale_user_id, message)


def _ingest_audio(db: Session, msg: IncomingMessage, user, messenger: MessagingPort,
                  settings: Settings) -> None:
    started = perf_counter()
    log_event(logger, "knowledge.audio.received", kind=msg.kind.value,
              declared_bytes=msg.file_size, mime_type=msg.mime_type,
              duration_seconds=msg.duration_sec)
    if not has_consent(db, user.id, ConsentKind.knowledge_storage):
        log_event(logger, "knowledge.audio.rejected", user_id=str(user.id), reason="consent_missing")
        _send(messenger, msg.sender_id,
              "برای ثبت فایل، ابتدا رضایت «✅ ذخیره دانش» را در تنظیمات حریم خصوصی فعال کنید.",
              menu=False, keyboard=PRIVACY_MENU)
        return
    if msg.file_size and msg.file_size > settings.max_audio_mb * 1024 * 1024:
        log_event(logger, "knowledge.audio.rejected", user_id=str(user.id), reason="declared_size_limit",
                  bytes=msg.file_size, max_bytes=settings.max_audio_mb * 1024 * 1024)
        _send(messenger, msg.sender_id, f"حجم فایل باید کمتر از {settings.max_audio_mb} مگابایت باشد.", menu=False)
        return
    try:
        data, suffix = messenger.download_file(msg.file_id)
    except Exception as exc:
        log_event(logger, "knowledge.audio.download_failed", level=logging.ERROR,
                  user_id=str(user.id), error=safe_error(exc))
        _send(messenger, msg.sender_id, "دانلود فایل ناموفق بود. لطفاً کمی بعد دوباره تلاش کنید.", menu=False)
        return
    if len(data) > settings.max_audio_mb * 1024 * 1024:
        log_event(logger, "knowledge.audio.rejected", user_id=str(user.id), reason="actual_size_limit",
                  bytes=len(data), max_bytes=settings.max_audio_mb * 1024 * 1024)
        _send(messenger, msg.sender_id, "فایل بزرگتر از حد مجاز است.", menu=False)
        return
    digest = sha256(data).hexdigest()
    existing = db.execute(
        select(MediaFile).where(MediaFile.sha256 == digest)
    ).scalar_one_or_none()
    if existing:
        if existing.expert_id != user.id:
            log_event(logger, "knowledge.audio.duplicate.denied", user_id=str(user.id),
                      existing_owner_id=str(existing.expert_id))
            _send(messenger, msg.sender_id, "این فایل پیش‌تر توسط کارشناس دیگری ثبت شده است.")
            clear_state(msg.sender_id)
            return
        # A previous delivery may have committed the media row but failed to
        # enqueue its RQ job. Reusing the stable job id repairs that state.
        job_id = enqueue(
            db, "transcribe", str(existing.id), transcribe_media,
            str(existing.id), queue_name="audio",
        )
        clear_state(msg.sender_id)
        log_event(logger, "knowledge.audio.duplicate.requeued", user_id=str(user.id),
                  media_id=str(existing.id), job_id=job_id)
        _send(messenger, msg.sender_id,
              f"این فایل قبلاً ثبت شده بود؛ وضعیت پردازش آن بررسی شد.\nشناسه پردازش: {job_id}")
        return
    key = f"audio/{digest[:2]}/{digest}{suffix}"
    get_storage(settings).put(key, data)
    media = MediaFile(
        expert_id=user.id, kind=MessageKind.voice.value if msg.kind == MessageKind.voice else MediaKind.audio.value,
        storage_key=key, sha256=digest, mime_type=msg.mime_type or "audio/ogg",
        size_bytes=len(data), duration_sec=msg.duration_sec,
        original_name=f"source{suffix}", source_message_id=msg.message_id,
    )
    db.add(media)
    db.commit()
    db.refresh(media)
    job_id = enqueue(db, "transcribe", str(media.id), transcribe_media, str(media.id), queue_name="audio")
    clear_state(msg.sender_id)
    log_event(logger, "knowledge.audio.queued", user_id=str(user.id), media_id=str(media.id),
              bytes=len(data), job_id=job_id,
              duration_ms=round((perf_counter() - started) * 1000, 1))
    _send(messenger, msg.sender_id, f"ویس دریافت شد و در صف تبدیل است.\nشناسه پردازش: {job_id}")


def _answer_chat(db: Session, msg: IncomingMessage, user, messenger: MessagingPort,
                 question: str, settings: Settings) -> None:
    convo = active_conversation(db, user)
    turns = recent_turns(db, convo)
    history = "\n".join(
        f"{'کاربر' if m.role == 'user' else 'دستیار'}: {m.content[:300]}"
        for m in turns
    )
    trace_data: dict = {}
    trace_id = uuid.uuid4()
    received_at = datetime.now(timezone.utc)
    started = perf_counter()
    trace_row = AnswerTrace(
        id=trace_id, user_id=user.id, conversation_id=convo.id,
        received_at=received_at, status="started", question=redact_pii(question),
        llm_model=(settings.openai_model or "unknown")[:200],
        embedding_model=settings.embedding_model[:300],
    )
    try:
        db.add(trace_row)
        db.commit()
    except Exception as exc:
        db.rollback()
        trace_row = None
        log_event(logger, "chat.answer.trace_start_persist_failed", level=logging.ERROR,
                  trace_id=str(trace_id), user_id=str(user.id), error=safe_error(exc))
    log_event(logger, "chat.question.received", trace_id=str(trace_id), user_id=str(user.id),
              question_chars=len(question), history_turns=len(turns))
    try:
        _send(messenger, msg.sender_id,
              "سؤال دریافت شد؛ در حال بررسی دانش تأییدشده و آماده‌سازی پاسخ هستم.",
              menu=False)
    except Exception as exc:
        # A progress notice is helpful but must never prevent the actual answer.
        log_event(logger, "chat.progress_notice.failed", level=logging.WARNING,
                  trace_id=str(trace_id), user_id=str(user.id), error=safe_error(exc))
    try:
        answer, sources = answer_question(
            db, get_llm(), get_embedder(), question, settings, history=history, trace=trace_data
        )
    except Exception as exc:
        trace_data.setdefault("question", redact_pii(question))
        trace_data.setdefault("llm_model", settings.openai_model or "unknown")
        trace_data.setdefault("embedding_model", settings.embedding_model)
        trace_data.setdefault("retrieved", [])
        trace_data.setdefault("retrieval_count", 0)
        trace_data.setdefault("context_text", "")
        trace_data.setdefault("system_prompt", "")
        trace_data.setdefault("user_prompt", "")
        trace_data.setdefault("timings_ms", {})
        trace_data["status"] = "error"
        trace_data["error"] = safe_error(exc)
        trace_data["answer"] = "در پاسخ‌گویی خطایی رخ داد. لطفاً بعداً دوباره تلاش کنید."
        log_event(logger, "chat.answer.failed", level=logging.ERROR, trace_id=str(trace_id),
                  user_id=str(user.id), error=safe_error(exc))
        answer, sources = trace_data["answer"], []
    if sources:
        answer += "\nمنابع: " + "، ".join(f"DSH-{sid}" for sid in sources)
    append_turn(db, convo, "user", question)
    append_turn(db, convo, "assistant", answer, sources)

    completed_at = datetime.now(timezone.utc)
    if trace_row is None:
        trace_row = AnswerTrace(
            id=trace_id, user_id=user.id, conversation_id=convo.id,
            received_at=received_at, question=redact_pii(question),
        )
    trace_row.completed_at = completed_at
    trace_row.status = trace_data.get("status", "error")
    trace_row.question = redact_pii(trace_data.get("question", question))
    trace_row.llm_model = str(trace_data.get("llm_model", settings.openai_model or "unknown"))[:200]
    trace_row.embedding_model = str(trace_data.get("embedding_model", settings.embedding_model))[:300]
    trace_row.retrieval_count = int(trace_data.get("retrieval_count", 0))
    trace_row.retrieved = trace_data.get("retrieved", [])
    trace_row.context_text = redact_pii(trace_data.get("context_text", ""))
    trace_row.system_prompt = redact_pii(trace_data.get("system_prompt", ""))
    trace_row.user_prompt = redact_pii(trace_data.get("user_prompt", ""))
    trace_row.answer = redact_pii(trace_data.get("answer", answer))
    trace_row.timings_ms = trace_data.get("timings_ms", {})
    trace_row.error = safe_error(trace_data.get("error")) if trace_data.get("error") else None
    db.add(trace_row)
    db.commit()
    log_event(logger, "chat.answer.trace_saved", trace_id=str(trace_id), user_id=str(user.id),
              status=trace_data.get("status", "error"), retrieved_count=trace_data.get("retrieval_count", 0),
              source_count=len(sources), duration_ms=round((perf_counter() - started) * 1000, 1))
    if not get_topic(msg.sender_id):
        set_topic(msg.sender_id, question[:60])
    _send(messenger, msg.sender_id, answer)
