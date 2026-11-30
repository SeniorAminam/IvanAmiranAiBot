# IVAN KNOWLEDGE — IVAN AMIRAN

دستیار جمعآوری دانش املاک از طریق ربات بله: کارشناس ویس یا متن میفرستد، ربات آن را ذخیره و رونویسی میکند، با مدل Gemma 4 موجود روی سرور شما به نکات ساختاریافته تبدیل میکند، نسخه تأییدشده را نگه میدارد و در نهایت آنرا به فرمت JSONL مناسب Unsloth صادر میکند.

**مرز مهم:** ربات هیچ آموزش مدل انجام نمیدهد. مدل Gemma 4 از قبل روی سرور گرافیکی شماست و آموزش LoRA/Unsloth را دستی انجام میدهید. ربات فقط منبع، ساختار، رضایت و خروجی دیتاست را فراهم میکند.

**تاریخ وضعیت:** ۲۰۲۶-۱۱-۲۸

---

## فهرست

1. [وضعیت واقعی پیادهسازی](#1-وضعیت-واقعی-پیادهسازی)
2. [شروع سریع](#2-شروع-سریع)
3. [تنظیمات](#3-تنظیمات)
4. [جریان کار](#4-جریان-کار)
5. [ مدل Gemma 4](#5-مدل-gemma-4)
6. [اتصال بله](#6-اتصال-بله)
7. [پایگاه داده](#7-پایگاه-داده)
8. [صوت و متن](#8-صوت-و-متن)
9. [استخراج دانش](#9-استخراج-دانش)
10. [نگهداری و بازیابی دانش](#10-نگهداری-و-بازیابی-دانش)
11. [پنل مدیر](#11-پنل-مدیر)
12. [خروجی دیتاست برای Unsloth](#12-خروجی-دیتاست-برای-unsloth)
13. [امنیت و حریم خصوصی](#13-امنیت-و-حریم-خصوصی)
14. [سختافزار و استقرار](#14-سختافزار-و-استقرار)
15. [آزمونها](#15-آزمونها)
16. [ساختار فایلها و وضعیت کارها](#16-ساختار-فایلها-و-وضعیت-کارها)
17. [محدودیتها](#17-محدودیتها)
18. [نحوه اجرا](#18-نحوه-اجرا)

---

## 1. وضعیت واقعی پیادهسازی

| بخش | وضعیت | توضیح |
|---|---|---|
| چرخهٔ ingestion، رضایت و صف | منطق اصلاح و تست شده | رضایت پیش از دریافت بررسی می‌شود؛ job قابل بازیابی و retry محدود است |
| retrieval و پاسخ مستند | منطق اصلاح و تست آفلاین | فیلتر رضایت جاری، chunk واقعی، citation معتبر و abstention |
| مدیریت و مشاهده‌پذیری | داخل ربات بله | دکمه‌های مدیر، trace پاسخ‌ها، خطاها و وضعیت پردازش؛ لاگ ساخت‌یافته در stdout کانتینرها |
| migration مشاهده‌پذیری | افزایشی و rollback مستند | اجرا روی PostgreSQL واقعی در این نوبت ممکن نبود |
| تست‌های واحد | ۲۰ تست OK | شامل سناریوهای مستقیم، مفهومی، ترکیبی و بی‌ربط با retrieval شبیه‌سازی‌شده |
| اتصال زنده Bale، Postgres/pgvector، Redis و MinIO | اجرا نشده | Docker در محیط بررسی موجود نبود؛ دسترسی زندهٔ سرویس‌ها اثبات نشد |
| جریان کامل ویس → تأیید → دیتاست | اجرا نشده | به سرویس‌های بالا و دسترسی واقعی وابسته است |

نتایج این نوبت: ۲۰ تست واحد OK، `compileall` برای `app` و `tests` OK، و کامپایل DDL مدل‌ها با dialect PostgreSQL OK. اجرای واقعی Compose، migration و مسیر end-to-end در این محیط انجام نشد. مستندات قبلی پروژه از اجرای زندهٔ مدل گزارش می‌دادند؛ این بررسی آن اتصال را دوباره اجرا یا تأیید نکرد.

---

## 2. شروع سریع

```bash
cp .env.example .env
# پر کنید: DATABASE_URL, BALE_TOKEN, OPENAI_API_KEY, MINIO_ACCESS_KEY/SECRET_KEY
docker compose up -d --build
curl http://localhost:8000/health
```

- ربات بله: `python -m app.bot.poller` (یا سرویس `poller` در Compose). poller مدل embedding را هنگام بالا آمدن بارگذاری می‌کند تا درخواست اول کاربر منتظر بارگذاری مدل نماند؛ رخدادهای `poller.embedding_warmup.*` زمان و نتیجه را در لاگ نشان می‌دهند. برای هر پرسش هم پیام کوتاه دریافت و شروع بررسی فرستاده می‌شود.
- پنل مدیر: در چت خصوصی ربات، دکمهٔ «🛠 پنل مدیریت» یا دستور `/admin`
- وبهوک بله (اختیاری): `POST /webhook/bale?secret=...`

شناسه‌های مدیر از `ADMIN_USER_IDS` خوانده می‌شوند؛ نمونه شامل دو شناسهٔ اعلام‌شده است.

---

## 3. تنظیمات

تمام تنظیمات از متغیر محیطی خوانده میشوند (`app/config.py`)؛ هیچ secret در منبع ذخیره نمیشود.

| گروه | متغیر | مقدار / توضیح |
|---|---|---|
| core | `DATABASE_URL` | الزامی، `postgresql+psycopg://ivan:PASS@postgres:5432/ivan` |
| core | `POSTGRES_PASSWORD` | همان PASS بالا؛ Compose از آن برای ساخت دیتابیس استفاده میکند |
| core | `REDIS_URL` | `redis://redis:6379/0` |
| core | `ENVIRONMENT` | `dev` |
| بله | `MESSAGING_ADAPTER` | `bale` |
| بله | `BALE_TOKEN` | توکن ربات از @Botfather |
| بله | `BALE_API_BASE` | `https://tapi.bale.ai` |
| بله | `BALE_POLL_INTERVAL` | `1.0` ثانیه |
| بله | `BALE_WEBHOOK_SECRET` | در حالت وبهوک الزامی |
| مدل چت | `OPENAI_BASE_URL` | `http://193.93.169.247:20128/v1` |
| مدل چت | `OPENAI_MODEL` | `Iag4a/Gemma-4-26B-A4B-it` |
| مدل چت | `OPENAI_API_KEY` | فقط در `.env` سرور |
| مدل چت | `LLM_TIMEOUT_SEC` / `LLM_CONCURRENCY` | `300` / `1` |
| Embedding | `EMBEDDING_MODEL` / `EMBEDDING_DIM` | `BAAI/bge-m3` / `1024` (محلی) |
| STT | `STT_BACKEND` | `faster-whisper` |
| STT | `STT_MODEL` | `large-v3` |
| STT | `STT_DEVICE` / `STT_COMPUTE_TYPE` | پیشفرض `cpu` / `int8`؛ با GPU محلی و NVIDIA Container Toolkit: `cuda` / `float16` |
| STT | `STT_CONCURRENCY` / `MAX_AUDIO_MB` | `1` / `20` |
| ذخیره | `STORAGE_BACKEND` | `minio` یا `local` |
| ذخیره | `MINIO_IMAGE` | `pgsty/silo` با release و digest ثابت؛ fork سازگار MinIO |
| ذخیره | `MINIO_ENDPOINT/ACCESS_KEY/SECRET_KEY/BUCKET/SECURE` | تنظیمات S3-سازگار |
| ذخیره | `LOCAL_AUDIO_DIR` | `./var/audio` |
| مدیریت ربات | `ADMIN_USER_IDS` | شناسه‌های عددی بله با کاما، پیش‌فرض: `1040785496,1686246152` |
| لاگ | `LOG_LEVEL` | پیش‌فرض `INFO`؛ رویدادهای ساخت‌یافته بدون متن خام کاربر یا توکن |
| API | `API_BIND_ADDRESS` | پیش‌فرض `127.0.0.1`؛ فقط روی loopback میزبان منتشر می‌شود |
| بازیابی | `RAG_TOP_K` / `RAG_MIN_SCORE` | `8` / `0.25` |
| گفتگو | `MAX_CLARIFICATIONS` / `MAX_HISTORY_TURNS` | `2` / `8` |
| دیتاست | `DATASET_DIR` | `./var/datasets` |

---

## 4. جریان کار

```
بله (poller / webhook) → پورت پیامرسان → handlerهای فارسی
        ├─ متن → MediaFile → صف ai
        └─ ویس → Storage → صف audio → Whisper → Transcript
                                  ↓
                     Gemma 4 → استخراج JSON ساختاریافته
                                  ↓
        Experience + نسخه +audit → سؤال تکمیلی (حداکثر ۲)
                                  ↓
                     تأیید توسط مدیر از دکمه‌های پنل داخل ربات
                                  ↓
     KnowledgeChunk (برای بازیابی) + رکورد واجد شرایط دیتاست
                                  ↓
                  هفت فایل JSONL قابل دانلود از پنل
                                  ↓
                    آموزش دستی Unsloth توسط شما (خارج از ربات)
```

منوی ربات: ثبت تجربه با ویس، ثبت تجربه متنی، گفتگو، تجربیات من، آمار، راهنما، حریم خصوصی.

### لایهها

| لایه | پیادهسازی | نحوه تعویض |
|---|---|---|
| پیامرسان | `app/messaging/bale.py` | پیادهسازی مجدد `MessagingPort` |
| مدل چت | `app/ai/openai_compatible.py` | تغییر `OPENAI_BASE_URL` / `OPENAI_MODEL` |
| Embedding | `app/ai/embeddings.py` | پیادهسازی مجدد `Embedder` |
| ذخیره فایل | `app/audio/storage.py` | `LocalStorage` یا `MinioStorage` |
| STT | `app/audio/transcribe.py` | جایگزینی `transcribe()` |

دو صف RQ وجود دارد: `audio` و `ai`. شناسه job به شکل `kind-ref_id` است (RQ فقط حروف، رقم، `_` و `-` را می‌پذیرد) تا پردازش تکراری نشود؛ وضعیتها در `processing_jobs` میمانند، برای خطا حداکثر ۳ تلاش مجدد با فواصل ۳۰/۱۲۰/۶۰۰ ثانیه انجام میشود و timeout هر job برابر ۹۰۰ ثانیه است. تحویل مجدد update صوتی می‌تواند enqueue ناموفق قبلی را با همان شناسهٔ پایدار ترمیم کند. Redis با `appendonly yes` تنظیم شده است.

---

## 5. مدل Gemma 4

مدل از قبل توسط شما روی سرور گرافیکی اجرا شده و تنها از طریق رابط OpenAI-compatible استفاده میشود:

- endpoint: `http://193.93.169.247:20128/v1`
- model: `Iag4a/Gemma-4-26B-A4B-it`

هیچ مسیر Ollama و هیچ کد آموزش مدل در ربات وجود ندارد. پاسخ پروکسی پس از JSON دارای خط `data: [DONE]` است؛ `parse_completion` آنرا حذف میکند تا `json.loads` با خطای `Extra data` شکست نخورد. مستندات قبلی پروژه یک آزمون زندهٔ استخراج موفق را گزارش می‌کردند؛ این نوبت به‌دلیل نبود دسترسی امن و قابل تأیید به endpoint، آن آزمون دوباره اجرا نشد.

آزمونها: `python scripts/probe_models.py` و `python scripts/smoke_gemma.py`.

---

## 6. اتصال بله

تمام موارد زیر از مستندات رسمی بله بررسی شدهاند (۲۰۲۶-۱۱-۲۶): `https://docs.bale.ai` و `https://bale.ai/dev`. هیچ endpoint حدس زدهای وجود ندارد و SDK تلگرام استفاده نمیشود.

| مورد | مقدار تأییدشده |
|---|---|
| آدرس API | `https://tapi.bale.ai/bot<TOKEN>/<METHOD>`؛ توکن در مسیر URL |
| متدها | `getMe`, `getUpdates`, `setWebhook`, `deleteWebhook`, `getWebhookInfo`, `sendMessage`, `sendVoice`, `sendAudio`, `getFile`, `getChat`, `getChatMember`, `answerCallbackQuery` |
| دانلود | `getFile` → `file_path` → `/file/bot<TOKEN>/<file_path>`؛ حداکثر ۲۰ مگابایت |
| polling | `getUpdates(offset, limit=1..100, timeout)`؛ `offset` برابر آخرین `update_id + 1` |
| webhook | فقط HTTPS روی پورت ۴۴۳ یا ۸۸ بدون `allowed_updates` |
| Update | `update_id`, `message`, `edited_message`, `callback_query`, `pre_checkout_query` |
| Voice | فقط `file_id` و `file_unique_id` — بدون duration/size/mime |
| Audio | `file_id`, `file_unique_id`, `duration`, `title`, `file_name`, `mime_type`, `file_size` |
| Document | `file_id`, `file_unique_id`, `file_name`, `mime_type`, `file_size` |
| کاربر | فیلد `from` در پیام؛ متد `getUser` وجود ندارد |
| دکمهها | `reply_markup.keyboard` و `inline_keyboard` با `callback_data` تا ۶۴ بایت |
| محدودیت متن | ۱ تا ۴۰۹۶ نویسه |
| محدودیت فایل | آپلود تا ۵۰ مگابایت، دانلود ربات تا ۲۰ مگابایت |
| نرخ ارسال | توصیه کمتر از ۲ پیام/ثانیه؛ سقف ۲۰ پیام/ثانیه و ۱۲۰ پیام/دقیقه در هر چت |

تفاوتهایی که SDK تلگرام را میشکنند: host متفاوت، نبود `downloadFile` و `getUser`، نبود فیلدهای duration/size در Voice، نبود `inline_query` و `poll` در Update، پورت محدود webhook، و نام متدهایی مانند `getChatMembersCount` و `unPinChatMessage`.

---

## 7. پایگاه داده

Postgres 16 با extensionهای `vector` و `pg_trgm`؛ تعریفها در `app/models.py` و ساخت اولیه با `init_schema()`.

| جدول | نقش |
|---|---|
| `users` | شناسه بله، نام، نقش (`user` / `expert` / `manager`) |
| `consents` | رضایت ذخیره دانش و رضایت استفاده در دیتاست؛ فقط اضافه میشود |
| `media_files` | فایل صوتی/متن اصلی، sha256، مسیر، شناسه پیام منبع |
| `transcripts` | `raw_text` تغییرناپذیر، `corrected_text`, `final_text` |
| `categories` | دستهبندی درختی |
| `experiences` | نکته استخراجشده، وضعیت، نسخه، رضایت |
| `experience_versions` | عکس کامل هر تغییر |
| `clarifications` | سؤال و پاسخ تکمیلی متصل به همان تجربه |
| `knowledge_chunks` | قطعات متن، embedding، `tsvector`، ایندکس trgm |
| `conversations` / `messages` | تاریخچه گفتگو |
| `experience_relations` | روابط similar / contradicts / related |
| `audit_logs` | تاریخچه تغییرات |
| `processing_jobs` | وضعیت jobها |
| `dataset_runs` | نسخههای دیتاست و آمار |

- فایل صوتی و `raw_text` در هیچ مسیری آپدیت یا حذف نمیشوند.
- ایندکس HNSW روی embedding با `vector_cosine_ops`؛ GIN روی `tsvector` و `gin_trgm_ops`.
- `to_tsvector('simple', ...)` عمداً انتخاب شد تا stemmer زبان دیگری روی فارسی اعمال نشود.
- وضعیت: `draft → needs_clarification → pending_review → approved | rejected`.

```bash
DATABASE_URL=... python -c "from app.db import init_schema; init_schema()"
pg_dump -h HOST -U ivan -Fc ivan > backup_$(date +%F).dump
```

---

## 8. صوت و متن

`faster-whisper` با `large-v3`، `language="fa"`, `beam_size=5`, `vad_filter=True`. مدل در نخستین اجرا دانلود میشود؛ `ffmpeg` در Dockerfile نصب است.

1. پیام ویس/صوت/سند با SHA-256، MIME و اندازه اعتبارسنجی و ذخیره میشود.
2. job صف `audio` رونویسی میکند و خروجی دقیق مدل در `raw_text` میماند.
3. `corrected_text`: نرمالسازی فارسی (اعداد، الف/ی، کاشیده، «قول نامه» → «قولنامه»، «سر قفلی» → «سرقفلی»).
4. `final_text`: همان متن پس از پاکسازی اطلاعات شخصی.
5. سپس job صف `ai` برای استخراج ساخته میشود.

**UNTESTED:** GPU قابل استفادهای در محیط توسعه نبود؛ هیچ ویس واقعی رونویسی نشده است.

---

## 9. استخراج دانش

مدل با `response_format=json_object` فراخوانی و خروجی با Pydantic اعتبارسنجی میشود.(JSON نامعتبر یک بار تلاش مجدد میکند سپس خطا میدهد.)

قانون ضد جعل: هر نکته باید دارای نقل قول دقیقی از متن منبع باشد. کد نقل قول را نرمالسازی و با متن مطابقت میدهد؛ نکته بیمنبع **حذف** میشود. انواع شواهد: تجربه شخصی، نظر فردی، مشاهده بازار، پیشنهاد اجرایی، واقعیت تأییدشده.

اگر مدل اعلام کند اطلاعات ناکافی است، حداکثر `MAX_CLARIFICATIONS` سؤال محدود پرسیده میشود؛ پاسخ به همان Experience متصل، نسخه جدید و audit ثبت میشود و سؤال تکراری دوباره پرسیده نمیشود.

---

## 10. نگهداری و بازیابی دانش

تأیید تنها توسط نقش `manager` ممکن است (`review_experience`). تأیید نسخه و audit جدید میسازد و در صورت رضایت، قطعات متن را embedding میکند. فقط تجربیات تأییدشده واجد شرایط دیتاستاند.

بازیابی ترکیبی با RRF (k=60): شباهت کسینوسی pgvector، جستجوی متنی `plainto_tsquery('simple', ...)` همراه ILIKE، و شباهت trigram. فقط تجربهٔ تأییدشده با رضایت جاری ذخیره‌سازی وارد نتایج می‌شود و بهترین chunk بازیابی‌شده به مدل داده می‌شود. پاسخ فقط وقتی پذیرفته می‌شود که به یکی از منابع بازیابی‌شده با `[DSH-xxxxxxxxxxxx]` استناد کند؛ در نبود مدرک یا citation معتبر، عبارت «دانش ثبت‌شدهٔ کافی برای پاسخ قطعی در اختیار ندارم.» برمی‌گردد.

---

## 11. مدیریت داخل ربات و پیگیری عملیات

پنل وب و مسیرهای `/admin/*` حذف شده‌اند؛ صفحه‌های Swagger و OpenAPI هم ارائه نمی‌شوند. مدیر در گفت‌وگوی خصوصی با ربات، دکمهٔ «🛠 پنل مدیریت» را می‌بیند؛ کنترل دسترسی با `ADMIN_USER_IDS` انجام می‌شود.

API روی `127.0.0.1:8000` منتشر می‌شود تا health و reverse proxy روی همان میزبان به آن دسترسی داشته باشند، ولی پورت خام برای اینترنت باز نباشد. اگر reverse proxy در میزبان دیگری است، `API_BIND_ADDRESS` را متناسب با شبکه تنظیم و دسترسی را با firewall به همان proxy محدود کنید.

دکمه‌های مدیر: نمای کلی پایگاه دانش، صف بازبینی و تأیید/رد تجربه، وضعیت jobها و خطاهای اخیر، trace پاسخ‌ها، دسته‌بندی‌ها، نقش کاربر (کاربر/کارشناس) و ساخت دیتاست. مدیران پیکربندی‌شده از طریق ربات قابل تنزل نقش نیستند.

رویدادهای API بله، دریافت فایل، ذخیره‌سازی، صف، تبدیل گفتار، استخراج دانش، بازیابی RAG و درخواست مدل به‌صورت JSON تک‌خطی و قابل جست‌وجو روی stdout سرویس ثبت می‌شوند. متن پیام، prompt، توکن بله، شناسهٔ فایل و محتوای صوتی در لاگ عملیاتی نوشته نمی‌شوند؛ طول/اندازه، مرحله، مدت، شناسهٔ update/job/trace و خطای پاک‌سازی‌شده ثبت می‌شود. trace پالایش‌شده از آغاز هر پرسش در دیتابیس ثبت می‌شود تا پرسش‌های stuck هم در پنل پاسخ‌ها دیده شوند. مدل embedding در cache مشترک هر سه سرویس نگه‌داری می‌شود.

هر خط شامل زمان UTC، سطح، نام سرویس، رویداد و فیلدهای مرتبط است؛ مثلاً رویدادهای `pipeline.stage.started`, `pipeline.stage.completed` و `pipeline.job.failed` نشان می‌دهند هر job در کدام مرحله بوده و چقدر طول کشیده است. برای دنبال‌کردن یک شناسه:

```bash
docker compose logs -f --timestamps api worker poller
docker compose logs --since=30m --timestamps poller worker
docker compose logs --since=30m worker | grep '"job_id":"transcribe-'
```

چرخش Docker برای هر سرویس روی ۵ فایل حداکثر ۲۰ مگابایتی تنظیم شده است. برای دنبال‌کردن یک پیام، `update_id` را در لاگ poller و `job_id` را در لاگ worker جست‌وجو کنید.

---

## 12. خروجی دیتاست برای Unsloth

دکمهٔ «ساخت دیتاست» داخل پنل ربات هفت فایل را در `var/datasets/<run-id>/` ایجاد می‌کند و شناسه، آمار و مسیر خروجی را گزارش می‌دهد.

| فایل | محتوا |
|---|---|
| `knowledge.jsonl` |تمام رکوردهای واجد شرایط |
| `train.jsonl` | ۸۰٪ — فرمت `instruction` / `input` / `output` |
| `validation.jsonl` | ۱۰٪ |
| `test.jsonl` | ۱۰٪ |
| `dataset_metadata.json` | شناسه run، زمان، تعدادها، `model_format` |
| `dataset_quality_report.json` | ردشدههای PII، تکراری یا بدون رضایت |
| `dataset_sources.jsonl` | نگاشت نمونه به شناسه منبع |

شرط ورود: وضعیت `approved`، رضایت ذخیره و دیتاست، و نبود PII در متن نهایی. تقسیم 80/10/10 با SHA-256 شناسه منبع است تا تمام نمونههای یک تجربه در یک قسمت بمانند. متن خام و فایل صوتی وارد دیتاست نمیشوند.

**ربات مدل را آموزش نمیدهد.** فایلها را دانلود کرده و با Unsloth دلخواه خود روی سرور گرافیکی تزریق کنید.

---

## 13. امنیت و حریم خصوصی

- رضایت ذخیره و رضایت استفاده در دیتاست دو رویداد جداگاند و `consents` فقط اضافه میشود. علاوه بر رضایت، وضعیت تجربه باید `approved` باشد.
- `redact_pii` با الگوهای متنی متداول شماره موبایل/تلفن (شامل ارقام فارسی/عربی)، IBAN، کارت، کد ملی، ایمیل و آدرس را می‌پوشاند؛ این تشخیص regex است و تضمین کشف همهٔ شکل‌های PII یا نام افراد نیست. فایل صوتی و متن خام خصوصی می‌مانند.
- traceهای پاسخ با PII پالایش‌شده ذخیره می‌شوند؛ جدول تاریخچهٔ گفتگو همچنان پرسش و پاسخ اصلی را نگه می‌دارد. لغو رضایت ذخیره‌سازی فوراً retrieval را متوقف می‌کند، ولی منبع/سوابق قبلی را حذف نمی‌کند و فایل دیتاستی که قبلاً صادر شده خودکار پس گرفته نمی‌شود.
- تمام تغییرات تجربه audit می‌شوند؛ webhook بدون `BALE_WEBHOOK_SECRET` با خطای 503 بسته می‌شود.
- آدرس مدل نمونه در تنظیمات از HTTP استفاده می‌کند؛ پیش از ارسال متن کاربران، endpoint را به TLS معتبر یا شبکهٔ خصوصی امن محدود کنید.
- مدیریت از داخل گفت‌وگوی خصوصی ربات انجام می‌شود و فقط شناسه‌های `ADMIN_USER_IDS` دسترسی دارند؛ این شناسه‌ها را محدود و محرمانه نگه دارید.

**هشدار:** کلید 9Router Proxy ارسالشده در گفتگو باید چرخانده (rotate) شود. در منبع ذخیره نشده و `.env.example` دارای مقدار خالی است؛ مقدار واقعی فقط در `.env` سرور باشد.

---

## 14. سختافزار و استقرار

محیط توسعه: Python 3.14.5، Docker CLI 29.6.1 بدون daemon، GPU AMD R5 M430 (~۲ GB) و Intel HD 520 (~۱ GB) بدون CUDA. تصویر Docker مبتنی بر Python 3.11-slim.

| مؤلفه | حداقل | توصیه |
|---|---|---|
| CPU | ۴ هسته | ۸ هسته |
| RAM | ۱۶ GB | ۳۲ GB |
| GPU برای STT | ۸ GB VRAM | ۱۲ GB |
| دیسک | ۱۰۰ GB SSD | ۲۰۰ GB + پشتیبان |
| Postgres | 4 vCPU / 8 GB | 8 vCPU / 16 GB |
| Redis | ۱ GB | ۲ GB |

مدل چت بر روی سرور جداگانه است و VRAM سرور ربات را مصرف نمیکند.

ترتیب استقرار: پر کردن `.env` → گرفتن توکن بله → `sudo bash scripts/deploy.sh` → بررسی `/health` → دادن نقش `manager` → آزمون `getMe` و سپس پیام متنی و ویس کوتاه. polling پیش‌فرض است؛ webhook نیاز به HTTPS پورت ۴۴۳ یا ۸۸ دارد. اسکریپت خودش داکر، Compose، پروکسی، بیلد، بکاپ و health را مدیریت می‌کند؛ اجرای دوباره برای آپدیت یا تعمیر بی‌خطر است.

---

## 15. آزمونها

| آزمون | فرمان | نتیجه در بررسی ۲۰۲۶-۱۱-۲۸ |
|---|---|---|
| تست واحد | `.venv/Scripts/python -m unittest discover -s tests -v` | OK — ۲۰ مورد |
| کامپایل منابع | `.venv/Scripts/python -m compileall -q app tests` | OK |
| کامپایل DDL مدل‌ها | SQLAlchemy PostgreSQL dialect | OK — ۱۶ جدول |
| ساختار Compose | `docker compose config --quiet` | اجرا نشد — Docker CLI در محیط موجود نبود |
| تست زنده مدل/Bale | `scripts/probe_models.py`, `scripts/smoke_gemma.py` | در این بررسی اجرا نشد |

پوشش واحد: تغییرناپذیری متن خام، PII و خطاهای حاوی credential، استخراج نقل‌قول‌محور، صف و retry و repair صوت تکراری، حذف chunkهای کهنه، dedupe در RRF، استفاده از chunk واقعی، citation و abstention، trace پاسخ، فیلتر فیلدهای دیتاست، و سناریوهای مستقیم/مفهومی/ترکیبی/بی‌ربط با retrieval stub.

نیازمند زیرساخت برای اثبات زنده: migration و queryهای PostgreSQL/pgvector، Redis/RQ، MinIO، UI پنل، اتصال Bale، Whisper و جریان کامل ویس تا تأیید و دیتاست. در shell بررسی، فرمان `docker` موجود نبود.

---

## 16. ساختار فایلها و وضعیت کارها

| مسیر | نقش |
|---|---|
| `app/config.py` | تنظیمات محیطی |
| `app/db.py`, `app/models.py`, `app/security.py` | دیتابیس، اسکریما، امنیت |
| `app/messaging/` | پورت پیامرسان و adapter بله |
| `app/bot/`, `app/main.py` | ورودیها |
| `app/audio/` | ذخیره، نرمالسازی، Whisper |
| `app/ai/` | مدل OpenAI-compatible، embedding، استخراج |
| `app/knowledge/`, `app/memory/`, `app/rag/` | چرخه عمر دانش و بازیابی |
| `app/admin/bot.py` | دکمه‌ها و عملیات مدیریتی در چت ربات |
| `app/observability.py` | لاگ JSON ساخت‌یافته و هم‌بستگی رخدادها |
| `app/worker/`, `worker.py` | صفها |
| `app/dataset/` | ساخت خروجی Unsloth |
| `scripts/`, `tests/` | آزمون مدل و تست واحد |
| `docker-compose.yml`, `Dockerfile`, `.env.example` | زیرساخت |

| ID | کار | وضعیت |
|---|---|---|
| P0-01 | بررسی محیط | DONE |
| P0-02 | بررسی API بله | DONE |
| P0-03 | اتصال زنده Gemma 4 | گزارش قبلی؛ در این بررسی تکرار نشد |
| P1-01 | اسکریما و ایندکسها | DONE |
| P1-02 | صفها و retry | منطق واحد تست شد؛ سرویس زنده UNTESTED |
| P1-03 | ذخیره فایلها | UNTESTED |
| P2-01 | adapter بله | UNTESTED |
| P2-02 | poller و منو | UNTESTED |
| P3-01 | اعتبارسنجی صوت | UNTESTED |
| P3-02 | Whisper و نسخههای متن | UNTESTED |
| P4-01 | استخراج ساختاریافته | منطق و اعتبارسنجی کد شده؛ مدل زنده UNTESTED |
| P4-02 | سؤال تکمیلی | UNTESTED |
| P5-01 | دانش و نسخهها | UNTESTED |
| P5-02 | حافظه گفتگو | UNTESTED |
| P6-01 | بازیابی ترکیبی | منطق و فیلترها کد شدند؛ PostgreSQL زنده UNTESTED |
| P6-02 | پاسخ مستند | سناریوهای آفلاین تست شدند؛ مدل/سرویس زنده UNTESTED |
| P7-01 | پنل مدیر | مدیریت داخل ربات پیاده‌سازی شد؛ UI زنده UNTESTED |
| P8-01 | خروجی دیتاست | UNTESTED |
| P9-01 | امنیت و PII | DONE |
| P9-02 | تستها | DONE |
| P9-03 | Compose و مستندات | Compose زنده UNTESTED؛ مستندات به‌روز |

`UNTESTED` یعنی کد وجود دارد ولی سرویس زندهای برای اثبات آن نبوده، نه اینکه قابلیت کار کند.

---

## 17. محدودیتها

- اتصال بله تنها از مستندات رسمی بررسی شده، نه با توکن واقعی.
- استقرار داکر، Whisper، pgvector، migration و پنل مدیر در این بررسی روی سرویس زنده آزمایش نشدند. migration افزایشی `0001` و rollback آن در `app/migrations/` وجود دارد و هنگام `init_schema()` برای PostgreSQL اعمال می‌شود.
- rate limiting و 2FA وجود ندارند.
- آموزش مدل عمداً از ربات حذف شد و توسط شما بهصورت دستی انجام میشود.
- کلید 9Router Proxy ارسالشده در گفتگو باید چرخانده شود.

---

## 18. نحوه اجرا

### الف) سرور لینوکسی با Docker Compose — توصیهشده

```bash
cd /path/to/ivan-knowledge
sudo bash scripts/deploy.sh --dry-run   # اختیاری: فقط نقشه‌ی کار را نشان می‌دهد
sudo bash scripts/deploy.sh             # نصب/آپدیت/تعمیر، دیتچ‌شده و لاگ‌دار
```

اگر `.env` وجود نداشته باشد، `deploy.sh` آن را از `.env.example` می‌سازد و رمز دیتابیس را ایجاد می‌کند. در `.env` موجود هم دو شناسهٔ مدیر اعلام‌شده را به `ADMIN_USER_IDS` اضافه می‌کند و شناسه‌های قبلی را نگه می‌دارد. `DATABASE_URL` باید همان رمز `POSTGRES_PASSWORD` را با هاست `postgres` داشته باشد؛ برای ذخیره‌سازی محلی `STORAGE_BACKEND=local` کافی است (کلیدهای MinIO لازم نیست).

```bash
# اولین نصب، هر آپدیت بعدی، یا تعمیر پس از یک اجرای نیمه‌کاره: همین یک فرمان
sudo bash scripts/deploy.sh
tail -f logs/deploy.log          # قطع SSH هیچ اثری روی اجرا ندارد
docker compose ps
curl http://localhost:8000/health
```

`deploy.sh` یک اسکریپت چرخه‌ی کامل است، نه فقط بیلد:

| وضعیت | رفتار |
|---|---|
| اولین اجرا | نصب داکر/Compose اگر نبود، ساخت `.env` با رمزهای تصادفی، بررسی مسیر مستقیم، انتخاب خودکار mirror ایرانی Docker Hub و در صورت نیاز proxy، ایمیج‌های پایه، بیلد، بکاپ، بالا آوردن سرویس‌ها و health |
| آپدیت کد | اثر انگشت فایل‌های سازندهٔ image (`Dockerfile`، `.dockerignore`، `requirements*`، `app/**`، `worker.py`) با اجرای قبلی مقایسه می‌شود؛ تغییرات صرفاً اجرایی Compose باعث build دوبارهٔ برنامه نمی‌شوند. بدون تغییر سورس، build رد می‌شود؛ با تغییر صرفاً کد نیز cache نصب وابستگی‌ها حفظ می‌شود. سرویس‌های API/worker/poller یک‌جا و موازی build می‌شوند |
| بکاپ دیتابیس | فقط پیش از migration جدید؛ برای بکاپ اجباری در هر استقرار از `--backup-always` استفاده کنید |
| اجرای نیمه‌کاره یا خراب | فقط گام ناقص تکرار می‌شود؛ ایمیج ناقص/قدیمی با `--rebuild` جایگزین می‌شود، داکر با `--repair-docker` تعمیر می‌شود، و `--fix-env` ناسازگاری `DATABASE_URL` را درست می‌کند |
| خطای بعد از استقرار | هر استقرار موفق با تگ `:last-good` ثبت می‌شود؛ `sudo bash scripts/deploy.sh --rollback` به آخرین ایمیج سالم برمی‌گردد |

ترتیب گام‌ها: preflight و دیسک → `.env` → داکر/Compose → مسیر مستقیم Docker Hub → mirrorهای ایرانی → proxy به‌عنوان fallback → ایمیج‌های پایه → `pg_dump` در صورت تغییر migration → انتخاب mirrorهای APT/PyPI هنگام نیاز به build → build با cache → `up --wait` → health check → بررسی سرویس‌ها و pgvector → ثبت release. mirrorهای Docker فقط وقتی manifest همهٔ imageهای لازم را بدهند در `/etc/docker/daemon.json` ثبت می‌شوند؛ تنظیم با SIGHUP اعمال می‌شود تا کانتینرهای درحال اجرا بی‌دلیل restart نشوند. هنگام build نیز mirrorهای APT و PyPI probe می‌شوند؛ انتخاب‌های موفق در `.deploy/package-mirrors` نگه‌داری و پیش از استفاده دوباره بررسی می‌شوند تا تغییر تصادفی آدرس mirror کلید cache را عوض نکند. APT فقط وقتی انتخاب می‌شود که metadata نسخهٔ Debian و مخزن امنیتی پاسخ‌گو باشد و امضای بسته‌ها همچنان با APT بررسی می‌شود. اگر manifest جواب دهد ولی دریافت layerها شکست بخورد، proxy به‌عنوان fallback امتحان می‌شود. هر گام در `logs/deploy-<timestamp>.log` و `logs/deploy.log` ثبت می‌شود و خود اسکریپت با `setsid nohup` جدا از SSH اجرا می‌شود.

زمان هر مرحله در لاگ با `[TIME]` ثبت می‌شود. برای آپدیت صرفاً کد، cache وابستگی‌ها حفظ می‌شود، سه سرویس در یک فراخوانی موازی build می‌شوند و بکاپ کامل دیتابیس فقط وقتی migration تغییر کرده باشد گرفته می‌شود. اولین build، تغییر requirements، migration بزرگ یا proxy کند طبیعتاً زمان بیشتری می‌برد.

گزینه‌های پرکاربرد:

```bash
sudo bash scripts/deploy.sh --dry-run       # فقط نشان بده چه کاری می‌کند
sudo bash scripts/deploy.sh --warm-models   # large-v3 و bge-m3 را از قبل دانلود کن
sudo bash scripts/deploy.sh --no-build      # فقط restart، بدون build
sudo bash scripts/deploy.sh --rebuild       # بیلد اجباری، حتی بدون تغییر سورس
sudo bash scripts/deploy.sh --no-cache      # بیلد از صفر، بدون کش BuildKit (کند)
sudo bash scripts/deploy.sh --skip-backup   # بدون pg_dump
sudo bash scripts/deploy.sh --backup-always # بکاپ حتی برای آپدیت کد صرف
sudo bash scripts/deploy.sh --no-proxy      # حذف پروکسی و اتصال مستقیم
```

اگر دسترسی مستقیم Docker Hub بسته باشد، `deploy.sh` mirrorهای ایرانی را پیش از استفاده از proxy روی imageهای موردنیاز پروژه امتحان می‌کند؛ فقط mirrorهایی که manifest همهٔ imageهای لازم را با HTTPS تحویل بدهند ثبت می‌شوند. proxy پیکربندی‌شده برای fallback حفظ می‌شود. آدرس‌های پیش‌فرض در خود اسکریپت هستند و می‌توان آن‌ها را با `DOCKER_MIRRORS` عوض کرد. برای نمونه:

```bash
sudo env DOCKER_MIRRORS="https://docker.arvancloud.ir https://docker.iranserver.com" bash scripts/deploy.sh
```

هنگام build، mirrorهای Debian و PyPI هم جداگانه بررسی می‌شوند؛ برای عوض‌کردن فهرست‌ها از `APT_MIRRORS` (ریشهٔ mirror دبیان، مثل `http://mirror.arvancloud.ir`) و `PIP_MIRRORS` (آدرس‌های index پایتون) استفاده کنید. mirror داکر فقط دریافت imageهای Docker Hub را پوشش می‌دهد؛ APT و PyPI در مرحلهٔ build از indexهای جدا استفاده می‌کنند.

اگر mirrorها جواب ندهند، اسکریپت proxyهای `scripts/proxies.txt` را موازی بررسی و بهترین گزینه را انتخاب می‌کند؛ برای proxyهای عمومی نیازی به credential نیست. اگر proxyها احراز هویت می‌خواهند، `PROXY_USER` و `PROXY_PASS` را به‌صورت متغیر محیطی بدهید. برای انتخاب اجباری proxy از `--proxy-refresh` یا `--host H` استفاده کنید.

مسیر عملیاتی واحد برای نصب، آپدیت، rebuild و rollback، `deploy.sh` است. برای گزارش read-only سرور از `bash scripts/audit.sh` استفاده کنید؛ انتخاب خودکار proxy بخشی از deploy است و اجرای جداگانهٔ proxy helper لازم نیست.

بیلد دستی (اگر به هر دلیل اسکریپت را نمی‌خواهید) همیشه باید دیتچ باشد، نه در پیش‌زمینه‌ی SSH:

```bash
export http_proxy="http://USER:PASS@PROXY_HOST:3128" https_proxy="$http_proxy"
setsid nohup docker compose build api worker poller >logs/build.log 2>&1 &
tail -f logs/build.log
```

ایمیج قدیمی `minio/minio` دیگر از Docker Hub قابل دریافت نیست. سرویس ذخیره‌سازی پیش‌فرض از SILO استفاده می‌کند که S3-compatible است و تنظیمات `MINIO_*` و قالب دادهٔ MinIO را حفظ می‌کند. برای تغییر release، مقدار `MINIO_IMAGE` را در `.env` تنظیم کنید. اگر نمی‌خواهید object storage جداگانه اجرا شود، `STORAGE_BACKEND=local` را در `.env` بگذارید و سرویس MinIO را بالا نیاورید:

```bash
docker compose up -d --build postgres redis api worker poller
```

در سرور دارای NVIDIA، تکه `deploy` مربوط به GPU را در `docker-compose.yml` برای سرویس `worker` آزاد کنید و NVIDIA Container Toolkit را نصب کنید. اگر رونویسی صوت روی CPU انجام شود، نیازی به GPU روی سرور ربات نیست.

شناسه‌های مدیر در `ADMIN_USER_IDS` قرار دارند. پس از به‌روزرسانی `.env`، سرویس‌های API، worker و poller را با deploy دوباره بالا بیاورید؛ مدیر پس از `/start` دکمهٔ «🛠 پنل مدیریت» را می‌بیند.

### ب) سیستم خودتان (Windows) بدون Compose کامل

Python 3.11 را توصیه میکنیم (تصویر Docker نیز از 3.11 استفاده میکند). ابتدا Docker Desktop را اجرا کنید تا فقط postgres، redis و minio بالا بیایند:

```powershell
cd D:\Amin\Projects\Programming\Bale\Bots\IvanAmiran\Ai\Training
docker compose up -d postgres redis minio
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-ml.txt
copy .env.example .env
notepad .env
```

در `.env` محلی تغییر دهید: هاست `DATABASE_URL` به `localhost:5432`, `REDIS_URL` به `redis://localhost:6379/0`, `MINIO_ENDPOINT` به `localhost:9000`. پیشفرض `STT_DEVICE=cpu` و `STT_COMPUTE_TYPE=int8` است؛ فقط با GPU محلی و NVIDIA Container Toolkit آنها را به `cuda` / `float16` تغییر دهید. توکن بله و کلید مدل را هم پر کنید.

چون کد تنها متغیر محیطی میخواند، در هر ترمینال قبل از اجرا این خط را بزنید:

```powershell
Get-Content .env | Where-Object {$_ -and $_ -notmatch '^#'} | ForEach-Object { $p = $_ -split '=', 2; [Environment]::SetEnvironmentVariable($p[0], $p[1]) }
```

سپس سه ترمینال جدا باز کنید و در هرکدام خط بالا را اجرا، سپس یکی از این فرمانها را بزنید:

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000     # API سلامت و وب‌هوک
python worker.py                                     # صفهای صوت و تحلیل
python -m app.bot.poller                             # دریافت پیامهای بله
```

آزمون:

```powershell
curl http://localhost:8000/health
python -m unittest discover -s tests -v
```

روی لینوکس بدون Compose هم میشود بههمان ترتیب عمل کرد: `python3.11 -m venv .venv`, سپس `source .venv/bin/activate`، سپس `set -a; . ./.env; set +a` و همان سه فرمان `uvicorn`، `python worker.py` و `python -m app.bot.poller`.

نکته: نخستین رونویسی صوت مدل `large-v3` مربوط به Whisper را دانلود میکند و روی CPU کند است. مصرف حافظه و سرعت را در بخش سختافزار بررسی کنید.
