"""Private-chat administration through Bale inline buttons."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ai import get_embedder
from ..config import Settings
from ..dataset.builder import build_dataset
from ..knowledge.service import create_category, list_categories, review_experience
from ..memory.service import clear_state, get_state, set_state
from ..messaging.base import IncomingMessage, MessageKind, MessagingPort
from ..models import (
    AnswerTrace, ConsentKind, Experience, ExperienceStatus, KnowledgeChunk,
    ProcessingJob, Role, User,
)
from ..observability import log_event
from ..security import has_consent, safe_error

logger = logging.getLogger(__name__)
ADMIN_BUTTON = "🛠 پنل مدیریت"
_TEHRAN = ZoneInfo("Asia/Tehran")
_STATUS_FA = {
    ExperienceStatus.draft: "پیشنویس",
    ExperienceStatus.needs_clarification: "نیاز به توضیح",
    ExperienceStatus.pending_review: "در انتظار بازبینی",
    ExperienceStatus.approved: "تأییدشده",
    ExperienceStatus.rejected: "ردشده",
}


def is_admin(settings: Settings, bale_user_id: str) -> bool:
    return str(bale_user_id) in settings.admin_user_ids


def _button(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


def _home_keyboard() -> list[list[dict[str, str]]]:
    return [
        [_button("📊 نمای کلی", "adm:stats"), _button("📥 بازبینی دانش", "adm:review")],
        [_button("🧰 عملیات و خطاها", "adm:ops"), _button("🧾 پاسخ‌های اخیر", "adm:answers")],
        [_button("🏷 دسته‌بندی‌ها", "adm:categories"), _button("👥 کاربران", "adm:users")],
        [_button("🧪 ساخت دیتاست", "adm:dataset")],
    ]


def show_admin_home(messenger: MessagingPort, chat_id: str, text: str = "پنل مدیریت") -> None:
    messenger.send_text(chat_id, text, inline_keyboard=_home_keyboard())


def _back_keyboard() -> list[list[dict[str, str]]]:
    return [[_button("⬅️ پنل مدیریت", "adm:home")]]


def _local_time(value: datetime | None) -> str:
    if value is None:
        return "نامشخص"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_TEHRAN).strftime("%m/%d %H:%M")


def _answer_status(trace: AnswerTrace, now: datetime | None = None) -> str:
    if trace.status != "started":
        return trace.status
    now = now or datetime.now(timezone.utc)
    received = trace.received_at
    if received.tzinfo is None:
        received = received.replace(tzinfo=timezone.utc)
    return "احتمالاً گیرکرده" if (now - received).total_seconds() > 900 else "در حال پردازش"


def _count(db: Session, model, *criteria) -> int:
    return int(db.scalar(select(func.count()).select_from(model).where(*criteria)) or 0)


def _stats(db: Session, messenger: MessagingPort, chat_id: str) -> None:
    counts = {status: _count(db, Experience, Experience.status == status)
              for status in ExperienceStatus}
    media_count = _count(db, KnowledgeChunk)
    failed = _count(db, ProcessingJob, ProcessingJob.status.in_(["failed", "enqueue_failed"]))
    running = _count(db, ProcessingJob, ProcessingJob.status == "running")
    pending = counts[ExperienceStatus.pending_review] + counts[ExperienceStatus.needs_clarification]
    text = (
        "📊 وضعیت دانش\n"
        f"در انتظار بازبینی/توضیح: {pending}\n"
        f"تأییدشده: {counts[ExperienceStatus.approved]}\n"
        f"ردشده: {counts[ExperienceStatus.rejected]}\n"
        f"قطعه‌های قابل جست‌وجو: {media_count}\n"
        f"پردازش در حال اجرا: {running}\n"
        f"پردازش ناموفق: {failed}"
    )
    messenger.send_text(chat_id, text, inline_keyboard=_back_keyboard())


def _operations(db: Session, messenger: MessagingPort, chat_id: str) -> None:
    jobs = db.execute(select(ProcessingJob).order_by(ProcessingJob.updated_at.desc()).limit(12)).scalars().all()
    if not jobs:
        messenger.send_text(chat_id, "هنوز پردازشی ثبت نشده است.", inline_keyboard=_back_keyboard())
        return
    lines = ["🧰 پردازش‌های اخیر (زمان تهران)"]
    for job in jobs:
        status = job.status
        if status == "running" and job.started_at:
            started = job.started_at if job.started_at.tzinfo else job.started_at.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - started).total_seconds() > 900:
                status = "احتمالاً گیرکرده"
        line = f"• {job.kind} · {status} · تلاش {job.attempts} · {_local_time(job.updated_at)}"
        if job.error:
            line += f"\n  خطا: {safe_error(job.error)[:180]}"
        lines.append(line)
    messenger.send_text(chat_id, "\n".join(lines)[:4000], inline_keyboard=_back_keyboard())


def _pending(db: Session, messenger: MessagingPort, chat_id: str) -> None:
    experiences = db.execute(
        select(Experience).where(Experience.status.in_([
            ExperienceStatus.pending_review, ExperienceStatus.needs_clarification,
        ])).order_by(Experience.created_at.asc()).limit(12)
    ).scalars().all()
    if not experiences:
        messenger.send_text(chat_id, "تجربه‌ای در صف بازبینی نیست.", inline_keyboard=_back_keyboard())
        return
    keyboard = [[_button(f"{exp.title[:48]} · {_STATUS_FA.get(exp.status, exp.status.value)}",
                         f"adm:exp:{exp.id}")] for exp in experiences]
    keyboard.append([_button("⬅️ پنل مدیریت", "adm:home")])
    messenger.send_text(chat_id, f"📥 موارد در انتظار: {len(experiences)}", inline_keyboard=keyboard)


def _experience(db: Session, messenger: MessagingPort, chat_id: str, exp_id: str) -> None:
    try:
        exp = db.get(Experience, uuid.UUID(exp_id))
    except ValueError:
        exp = None
    if exp is None:
        messenger.send_text(chat_id, "این تجربه پیدا نشد.", inline_keyboard=_back_keyboard())
        return
    text = (
        f"📥 {exp.title}\n"
        f"وضعیت: {_STATUS_FA.get(exp.status, exp.status.value)} · نسخه {exp.version}\n"
        f"زمان ثبت: {_local_time(exp.created_at)}\n\n"
        f"{(exp.summary or 'خلاصه ندارد')[:1700]}"
    )
    keyboard: list[list[dict[str, str]]] = []
    if exp.status in {ExperienceStatus.pending_review, ExperienceStatus.needs_clarification}:
        keyboard.append([_button("✅ تأیید و ایندکس", f"adm:approve:{exp.id}"),
                         _button("❌ رد", f"adm:reject:{exp.id}")])
    keyboard.append([_button("⬅️ فهرست بازبینی", "adm:review"), _button("🏠 پنل", "adm:home")])
    messenger.send_text(chat_id, text[:4000], inline_keyboard=keyboard)


def _answers(db: Session, messenger: MessagingPort, chat_id: str) -> None:
    traces = db.execute(select(AnswerTrace).order_by(AnswerTrace.received_at.desc()).limit(10)).scalars().all()
    if not traces:
        messenger.send_text(chat_id, "پاسخی برای نمایش ثبت نشده است.", inline_keyboard=_back_keyboard())
        return
    now = datetime.now(timezone.utc)
    keyboard = [[_button(f"{_answer_status(trace, now)} · {trace.question[:44] or str(trace.id)[:8]}",
                         f"adm:answer:{trace.id}")] for trace in traces]
    keyboard.append([_button("⬅️ پنل مدیریت", "adm:home")])
    messenger.send_text(chat_id, "🧾 برای دیدن trace هر پاسخ انتخاب کنید:", inline_keyboard=keyboard)


def _answer_detail(db: Session, messenger: MessagingPort, chat_id: str, trace_id: str) -> None:
    try:
        trace = db.get(AnswerTrace, uuid.UUID(trace_id))
    except ValueError:
        trace = None
    if trace is None:
        messenger.send_text(chat_id, "trace پیدا نشد.", inline_keyboard=_back_keyboard())
        return
    lines = [
        f"🧾 وضعیت: {_answer_status(trace)} · {_local_time(trace.received_at)}",
        f"شناسهٔ پیگیری: {trace.id}",
        f"مدل: {trace.llm_model or 'نامشخص'}",
        f"بازیابی: {trace.retrieval_count} قطعه",
        f"زمان مرحله‌ها: {trace.timings_ms or {}}",
        f"پرسش: {trace.question[:500]}",
        f"پاسخ: {trace.answer[:900]}",
    ]
    if trace.status == "started":
        lines.append("این پاسخ هنوز کامل نشده؛ شناسهٔ پیگیری را در لاگ‌های poller با trace_id جست‌وجو کنید.")
    if trace.error:
        lines.append(f"خطا: {safe_error(trace.error)[:400]}")
    messenger.send_text(chat_id, "\n\n".join(lines)[:4000], inline_keyboard=_back_keyboard())


def _categories(db: Session, messenger: MessagingPort, chat_id: str) -> None:
    categories = list_categories(db)
    names = "، ".join(category.name for category in categories[:35]) or "هنوز دسته‌ای ثبت نشده است."
    keyboard = [[_button("➕ افزودن دسته", "adm:category:add")],
                [_button("⬅️ پنل مدیریت", "adm:home")]]
    messenger.send_text(chat_id, f"🏷 دسته‌ها ({len(categories)}):\n{names}", inline_keyboard=keyboard)


def _users(db: Session, messenger: MessagingPort, chat_id: str) -> None:
    users = db.execute(select(User).order_by(User.created_at.desc()).limit(12)).scalars().all()
    if not users:
        messenger.send_text(chat_id, "کاربری ثبت نشده است.", inline_keyboard=_back_keyboard())
        return
    keyboard = [[_button(f"{user.full_name or 'کاربر'} · {user.role.value}", f"adm:user:{user.id}")]
                for user in users]
    keyboard.append([_button("⬅️ پنل مدیریت", "adm:home")])
    messenger.send_text(chat_id, "👥 کاربران اخیر:", inline_keyboard=keyboard)


def _user_detail(db: Session, messenger: MessagingPort, chat_id: str,
                 settings: Settings, user_id: str) -> None:
    try:
        user = db.get(User, uuid.UUID(user_id))
    except ValueError:
        user = None
    if user is None:
        messenger.send_text(chat_id, "کاربر پیدا نشد.", inline_keyboard=_back_keyboard())
        return
    text = f"👤 {user.full_name or 'بدون نام'}\nشناسه بله: {user.bale_user_id}\nنقش: {user.role.value}\nفعال: {user.is_active}"
    keyboard: list[list[dict[str, str]]] = []
    if user.bale_user_id not in settings.admin_user_ids:
        keyboard = [[_button("کاربر", f"adm:role:{user.id}:user"),
                     _button("کارشناس", f"adm:role:{user.id}:expert")]]
    keyboard.append([_button("⬅️ کاربران", "adm:users"), _button("🏠 پنل", "adm:home")])
    messenger.send_text(chat_id, text, inline_keyboard=keyboard)


def _dataset(db: Session, messenger: MessagingPort, chat_id: str, actor: User) -> None:
    started = datetime.now(timezone.utc)
    log_event(logger, "admin.dataset.started", actor_id=str(actor.id))
    try:
        run = build_dataset(db, created_by=actor.id)
    except Exception as exc:
        db.rollback()
        log_event(logger, "admin.dataset.failed", level=logging.ERROR,
                  actor_id=str(actor.id), error=safe_error(exc))
        messenger.send_text(chat_id, f"ساخت دیتاست ناموفق شد: {safe_error(exc)[:500]}",
                            inline_keyboard=_back_keyboard())
        return
    seconds = (datetime.now(timezone.utc) - started).total_seconds()
    log_event(logger, "admin.dataset.completed", actor_id=str(actor.id), run_id=str(run.id),
              status=run.status, counts=run.counts, duration_seconds=round(seconds, 2))
    messenger.send_text(chat_id,
                        f"دیتاست ساخته شد.\nشناسه: {run.id}\nآمار: {run.counts}\nمسیر: {run.artifact_path}",
                        inline_keyboard=_back_keyboard())


def handle_admin_update(db: Session, msg: IncomingMessage, messenger: MessagingPort,
                        actor: User, settings: Settings) -> bool:
    """Handle an admin text state or callback; return whether it was consumed."""
    if msg.kind == MessageKind.callback:
        _handle_callback(db, msg, messenger, actor, settings)
        return True
    state = get_state(msg.sender_id)
    if state.get("step") == "admin_category_input":
        category_name = (msg.text or "").strip()
        if not category_name or len(category_name) > 120:
            messenger.send_text(msg.sender_id, "نام دسته باید بین ۱ تا ۱۲۰ نویسه باشد.")
            return True
        try:
            category = create_category(db, category_name, actor_id=actor.id)
        except Exception as exc:
            db.rollback()
            log_event(logger, "admin.category.failed", level=logging.ERROR,
                      actor_id=str(actor.id), error=safe_error(exc))
            messenger.send_text(msg.sender_id, f"ثبت دسته ناموفق شد: {safe_error(exc)[:300]}")
            return True
        clear_state(msg.sender_id)
        log_event(logger, "admin.category.created", actor_id=str(actor.id), category_id=str(category.id))
        messenger.send_text(msg.sender_id, f"دسته «{category.name}» ثبت شد.",
                            inline_keyboard=_back_keyboard())
        return True
    return False


def _handle_callback(db: Session, msg: IncomingMessage, messenger: MessagingPort,
                     actor: User, settings: Settings) -> None:
    callback = msg.callback_data or ""
    if msg.callback_id:
        try:
            messenger.answer_callback_query(msg.callback_id, "در حال پردازش")
        except Exception as exc:
            log_event(logger, "admin.callback.ack_failed", level=logging.WARNING,
                      actor_id=str(actor.id), error=safe_error(exc))
    log_event(logger, "admin.action.started", actor_id=str(actor.id), action=callback.split(":", 2)[:2])
    if callback == "adm:home":
        show_admin_home(messenger, msg.sender_id)
    elif callback == "adm:stats":
        _stats(db, messenger, msg.sender_id)
    elif callback == "adm:ops":
        _operations(db, messenger, msg.sender_id)
    elif callback == "adm:review":
        _pending(db, messenger, msg.sender_id)
    elif callback == "adm:answers":
        _answers(db, messenger, msg.sender_id)
    elif callback == "adm:categories":
        _categories(db, messenger, msg.sender_id)
    elif callback == "adm:users":
        _users(db, messenger, msg.sender_id)
    elif callback == "adm:category:add":
        set_state(msg.sender_id, {"step": "admin_category_input"})
        messenger.send_text(msg.sender_id, "نام دسته جدید را بفرستید. برای لغو /admin را بزنید.")
    elif callback.startswith("adm:exp:"):
        _experience(db, messenger, msg.sender_id, callback.split(":", 2)[2])
    elif callback.startswith("adm:answer:"):
        _answer_detail(db, messenger, msg.sender_id, callback.split(":", 2)[2])
    elif callback.startswith("adm:user:"):
        _user_detail(db, messenger, msg.sender_id, settings, callback.split(":", 2)[2])
    elif callback.startswith("adm:role:"):
        parts = callback.split(":")
        if len(parts) == 4 and parts[3] in {Role.user.value, Role.expert.value}:
            try:
                target = db.get(User, uuid.UUID(parts[2]))
            except ValueError:
                target = None
            if target and target.bale_user_id not in settings.admin_user_ids:
                old_role = target.role.value
                target.role = Role(parts[3])
                db.commit()
                log_event(logger, "admin.user.role_changed", actor_id=str(actor.id),
                          target_user_id=str(target.id), previous_role=old_role, role=target.role.value)
                messenger.send_text(msg.sender_id, f"نقش کاربر به {target.role.value} تغییر کرد.",
                                    inline_keyboard=_back_keyboard())
            else:
                messenger.send_text(msg.sender_id, "کاربر پیدا نشد یا تغییر نقش برای این حساب مجاز نیست.",
                                    inline_keyboard=_back_keyboard())
    elif callback.startswith("adm:approve:") or callback.startswith("adm:reject:"):
        action, exp_id = callback.split(":", 2)[1:]
        try:
            exp = db.get(Experience, uuid.UUID(exp_id))
        except ValueError:
            exp = None
        if exp is None:
            messenger.send_text(msg.sender_id, "این تجربه پیدا نشد.", inline_keyboard=_back_keyboard())
            return
        if exp.status not in {ExperienceStatus.pending_review, ExperienceStatus.needs_clarification}:
            messenger.send_text(msg.sender_id, "این تجربه قبلاً بررسی شده است.", inline_keyboard=_back_keyboard())
            return
        approve = action == "approve"
        try:
            review_experience(db, exp, actor.id, approve=approve,
                              llm=get_embedder() if approve else None,
                              note="تأیید از پنل ربات" if approve else "رد از پنل ربات")
        except Exception as exc:
            db.rollback()
            log_event(logger, "admin.experience.review_failed", level=logging.ERROR,
                      actor_id=str(actor.id), experience_id=exp_id, decision=action,
                      error=safe_error(exc))
            messenger.send_text(msg.sender_id, f"بازبینی ناموفق شد: {safe_error(exc)[:500]}",
                                inline_keyboard=_back_keyboard())
            return
        indexed_chunks = int(db.scalar(select(func.count()).select_from(KnowledgeChunk)
                                       .where(KnowledgeChunk.experience_id == exp.id)) or 0)
        storage_consent = has_consent(db, exp.expert_id, ConsentKind.knowledge_storage)
        log_event(logger, "admin.experience.reviewed", actor_id=str(actor.id),
                  experience_id=exp_id, decision=action, indexed_chunks=indexed_chunks,
                  storage_consent=storage_consent)
        if approve and indexed_chunks:
            confirmation = f"تجربه تأیید و {indexed_chunks} قطعه ایندکس شد."
        elif approve and not storage_consent:
            confirmation = "تجربه تأیید شد؛ رضایت ذخیره‌سازی فعال نیست، پس وارد جست‌وجو نشد."
        elif approve:
            confirmation = "تجربه تأیید شد، اما قطعه‌ای برای ایندکس تولید نشد."
        else:
            confirmation = "تجربه رد شد."
        messenger.send_text(msg.sender_id,
                            confirmation,
                            inline_keyboard=[[ _button("📥 ادامه بازبینی", "adm:review")],
                                             [_button("🏠 پنل", "adm:home")]])
    elif callback == "adm:dataset":
        _dataset(db, messenger, msg.sender_id, actor)
    else:
        messenger.send_text(msg.sender_id, "این دکمه دیگر معتبر نیست.", inline_keyboard=_back_keyboard())
