"""Every user-facing string of the bot, in one place.

Plain text only: the Bale messenger port sends without parse_mode, so markdown is
not rendered. Consistency therefore comes from a small, fixed emoji vocabulary
and one layout: icon + short title, a blank line, bullets, and an optional final
line that says what to do next.

Emoji vocabulary (do not invent new ones for the same meaning):

    👋 welcome        ℹ️ help            🧭 how it works
    🎙 voice          ✍️ typed text      🧠 chat with the assistant
    📚 my experiences 📊 my stats        🔐 privacy
    ✅ done           ⏳ in progress     🆔 tracking id
    ⚠️ needs action   ⛔ failed          💡 tip
    ❓ a question from the assistant     🔎 sources
"""
from __future__ import annotations

from ..models import ExperienceStatus

# --- keyboards -------------------------------------------------------------

MENU: list[list[str]] = [
    ["🎙 ثبت تجربه با ویس", "✍️ ثبت تجربه متنی"],
    ["🧠 گفتگو با هوش مصنوعی", "📚 تجربیات من"],
    ["📊 آمار مشارکت", "ℹ️ راهنما", "🔐 تنظیمات حریم خصوصی"],
]

PRIVACY_MENU: list[list[str]] = [
    ["✅ ذخیره دانش", "❌ لغو ذخیره دانش"],
    ["✅ استفاده آموزشی", "❌ لغو استفاده آموزشی"],
    ["🔙 بازگشت به منو"],
]

BACK = "🔙 بازگشت به منو"

CONSENT_STORAGE_ON = "✅ ذخیره دانش"
CONSENT_STORAGE_OFF = "❌ لغو ذخیره دانش"
CONSENT_TRAINING_ON = "✅ استفاده آموزشی"
CONSENT_TRAINING_OFF = "❌ لغو استفاده آموزشی"


def card(icon: str, title: str, items: list[str] | None = None,
         footer: str | None = None) -> str:
    """Build one message: header, bullet list, optional closing line."""
    parts = [f"{icon} {title}"]
    if items:
        parts.append("")
        # One marker per line: an item that already opens with an icon would
        # otherwise render as "• 🆔 ...".
        parts.extend(item if item[:1] and ord(item[0]) >= 0x2600 else f"• {item}"
                     for item in items)
    if footer:
        parts.extend(["", footer])
    return "\n".join(parts)


# --- static screens --------------------------------------------------------

WELCOME = card(
    "👋", "به دستیار دانش املاک ایوان امیران خوش آمدید",
    [
        "🎙 تجربه‌تان را با ویس یا ✍️ متن ثبت کنید.",
        "🧠 دربارهٔ املاک بپرسید؛ پاسخ فقط از دانش تأییدشده می‌آید.",
        "🔐 حریم خصوصی و استفادهٔ آموزشی را خودتان کنترل می‌کنید.",
    ],
    "👇 برای شروع یکی از گزینه‌های زیر را انتخاب کنید.",
)

HELP = "\n".join([
    "ℹ️ راهنمای استفاده",
    "",
    "🎙 ثبت تجربه با ویس",
    "• ویس یا فایل صوتی بفرستید؛ متنش خودکار استخراج می‌شود.",
    "",
    "✍️ ثبت تجربه متنی",
    "• تجربه را بنویسید؛ رضایت «✅ ذخیره دانش» باید فعال باشد.",
    "",
    "🧠 گفتگو با هوش مصنوعی",
    "• سؤال املاکی بپرسید؛ پاسخ با ارجاع به تجربه‌های تأییدشده (DSH-…) می‌آید.",
    "",
    "📚 تجربیات من و 📊 آمار مشارکت",
    "• وضعیت تجربه‌ها و شمار مشارکت شما.",
    "",
    "🔐 تنظیمات حریم خصوصی",
    "• ذخیرهٔ دانش و استفادهٔ آموزشی، جداگانه و قابل لغو.",
    "",
    "💡 نکته: هر زمان با «🔙 بازگشت به منو» به منوی اصلی برگردید.",
])

PRIVACY = "\n".join([
    "🔐 تنظیمات حریم خصوصی",
    "",
    "• ✅ ذخیره دانش — نگه‌داشتن تجربه در پایگاه دانش و استفاده در پاسخ‌ها.",
    "• ✅ استفاده آموزشی — اجازهٔ جداگانه برای ساخت دیتاست آموزش مدل.",
    "• فایل صوتی و متن خام همیشه نگه‌داری می‌شوند.",
    "",
    "⚠️ هر دو اجازه مستقل‌اند و هر زمان قابل لغو هستند.",
])


# --- prompts ---------------------------------------------------------------

def voice_prompt(max_mb: int) -> str:
    return card(
        "🎙", "ثبت تجربه با ویس",
        ["ویس یا فایل صوتی تجربه را بفرستید.", f"حداکثر حجم فایل: {max_mb} مگابایت."],
        "⏳ بلافاصله پس از دریافت، شناسهٔ پردازش را می‌فرستم.",
    )

TEXT_PROMPT = card(
    "✍️", "ثبت تجربه متنی",
    ["تجربه را در یک پیام بنویسید (۱ تا ۸۰۰۰ نویسه)."],
    "⏳ پس از ثبت، شناسهٔ پردازش را می‌فرستم.",
)

CHAT_PROMPT = card(
    "🧠", "گفتگو با هوش مصنوعی",
    ["سؤال خود را دربارهٔ املاک بپرسید."],
    "🔎 پاسخ فقط از تجربه‌های تأییدشده ساخته می‌شود و ارجاع DSH-… دارد.",
)

def clarification_prompt(question: str) -> str:
    return card(
        "❓", "یک سؤال کوتاه برای تکمیل تجربه",
        [question],
        "پاسخ خود را در یک پیام بفرستید تا به همان تجربه متصل شود.",
    )


# --- outcomes --------------------------------------------------------------

def queued(job_id: str, *, verb: str = "تجربه") -> str:
    return card(
        "⏳", f"{verb} ثبت شد و در صف پردازش است",
        [f"🆔 شناسهٔ پردازش: {job_id}"],
        "نتیجه را همین‌جا اعلام می‌کنم.",
    )


def duplicate_requeued(job_id: str) -> str:
    return card(
        "⏳", "این فایل قبلاً ثبت شده بود",
        [f"🆔 شناسهٔ پردازش: {job_id}"],
        "وضعیت پردازش قبلی دوباره بررسی شد.",
    )


REVIEW_PENDING = card(
    "✅", "تجربه ثبت شد",
    ["وضعیت: در انتظار بررسی مدیر."],
    "پس از تأیید، در پاسخ‌های آینده استفاده می‌شود.",
)

CLARIFICATION_SAVED = card(
    "✅", "پاسخ شما ثبت شد",
    ["به همان تجربه متصل شد."],
    "از همراهی شما متشکرم.",
)

PRIVACY_UPDATED = card(
    "✅", "تنظیمات حریم خصوصی به‌روزرسانی شد",
    footer="می‌توانید همین حالا تجربه‌تان را بفرستید.",
)

NO_EXPERIENCES = card(
    "📚", "هنوز تجربه‌ای ثبت نکرده‌اید",
    ["با 🎙 ویس یا ✍️ متن، اولین تجربه را ثبت کنید."],
)

TEXT_TOO_LONG = card(
    "⚠️", "طول متن قابل قبول نیست",
    ["متن تجربه باید بین ۱ تا ۸۰۰۰ نویسه باشد."],
    "لطفاً کوتاه‌تر بفرستید.",
)

AUDIO_ONLY = card(
    "⚠️", "این نوع فایل پذیرفته نمی‌شود",
    ["برای ثبت، فایل صوتی (ogg/mp3/wav/m4a) بفرستید."],
)

NOT_STARTED = card(
    "💡", "برای ثبت این فایل، حالت ثبت را انتخاب کنید",
    ["ابتدا «🎙 ثبت تجربه با ویس» را از منو بزنید."],
)

DUPLICATE_TEXT = card(
    "⚠️", "این متن پیش‌تر ثبت شده است",
    ["همان متن قبلاً توسط کارشناس دیگری ثبت شده بود."],
    "تجربهٔ تازه‌ای بنویسید.",
)

DUPLICATE_AUDIO = card(
    "⚠️", "این فایل پیش‌تر ثبت شده است",
    ["همان فایل قبلاً توسط کارشناس دیگری ثبت شده بود."],
)

DOWNLOAD_FAILED = card(
    "⛔", "دریافت فایل ناموفق بود",
    ["ارتباط با سرور بله برقرار نشد."],
    "کمی بعد دوباره تلاش کنید.",
)

TRANSCRIBE_FAILED = card(
    "⛔", "تبدیل ویس ناموفق بود",
    ["دوباره ارسال کنید؛ اگر تکرار شد به مدیر اطلاع دهید."],
)

ANALYZE_FAILED = card(
    "⛔", "تحلیل تجربه ناموفق بود",
    ["دوباره ارسال کنید؛ اگر تکرار شد به مدیر اطلاع دهید."],
)

CHAT_PROGRESS = "🔎 سؤال دریافت شد؛ در حال بررسی دانش تأییدشده هستم…"

CHAT_ERROR = card(
    "⛔", "پاسخ‌گویی با خطا روبه‌رو شد",
    ["لطفاً کمی بعد دوباره تلاش کنید."],
)

ACCESS_DENIED = "⛔ دسترسی مجاز نیست."


def file_too_large(max_mb: int) -> str:
    return card("⚠️", "حجم فایل بیش از حد مجاز است", [f"حداکثر: {max_mb} مگابایت."])


def consent_required_text() -> str:
    return card(
        "🔐", "برای ثبت تجربه، رضایت لازم است",
        ["ابتدا «✅ ذخیره دانش» را در تنظیمات حریم خصوصی فعال کنید."],
    )


def consent_required_audio() -> str:
    return card(
        "🔐", "برای ثبت فایل، رضایت لازم است",
        ["ابتدا «✅ ذخیره دانش» را در تنظیمات حریم خصوصی فعال کنید."],
    )


_STATUS_FA = {
    ExperienceStatus.draft: "پیش‌نویس",
    ExperienceStatus.needs_clarification: "نیاز به توضیح",
    ExperienceStatus.pending_review: "در انتظار تأیید",
    ExperienceStatus.approved: "تأییدشده",
    ExperienceStatus.rejected: "ردشده",
}


def status_fa(status: ExperienceStatus) -> str:
    return _STATUS_FA.get(status, status.value)


def experiences_list(rows) -> str:
    if not rows:
        return NO_EXPERIENCES
    body = [f"{row.title} — {status_fa(row.status)}" for row in rows]
    return card("📚", "پنج تجربهٔ آخر شما", body, "برای مشاهدهٔ همه، از پنل مدیریت استفاده کنید.")


def stats(total: int, approved: int) -> str:
    return card(
        "📊", "آمار مشارکت شما",
        [f"کل تجربه‌های ثبت‌شده: {total}", f"تأییدشده و قابل استفاده: {approved}"],
    )


def sources_line(ids: list[str]) -> str:
    return "🔎 منابع: " + "، ".join(f"DSH-{sid}" for sid in ids)
