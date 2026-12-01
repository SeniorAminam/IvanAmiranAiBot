# IVAN KNOWLEDGE — دستیار متنی و صوتی دانش املاک ایوان امیران

ربات بله برای جمع‌آوری تجربه‌های واقعی کارشناسان املاک (متن یا ویس)، تبدیل آن‌ها به دانش ساختاریافته و تأییدشده، پاسخ‌دهی مستند به پرسش‌های املاک، و ساخت دیتاست آموزش برای fine-tuning مدل Gemma روی Unsloth.

هیچ متن یا صدایی بدون رضایت صریح کارشناس ذخیره نمی‌شود و هیچ دانشی بدون تأیید مدیر قابل جست‌وجو نیست.

---

## مسیر کامل یک تجربه

```
کاربر (بله)
  │  ویس / متن
  ▼
api یا poller ──► رضایت؟ ──► دانلود فایل از بله (حداکثر ۲۰MB)
  │                          │
  │  متن                     └─► MinIO/S3 (اصل فایل، تغییرناپذیر)
  ▼                              │
ذخیره متن خام ───────────────────┤
                                 ▼
                     صف RQ «audio» → faster-whisper
                     سه نسخه: raw (دست‌نخورده) / corrected / final(بدون PII)
                                 │
                                 ▼
                     صف RQ «ai» → استخراج با Gemma 4 (JSON mode)
                     هر نکته باید «نقل‌قول عین متن» داشته باشد، وگرنه حذف می‌شود
                                 │
                                 ▼
                     Experience با وضعیت pending_review
                     (در صورت ابهام: needs_clarification + سؤال تکمیلی)
                                 │
                     تأیید مدیر (ربات یا پنل وب)
                                 ▼
                     embedding با bge-m3 → knowledge_chunks
                     (pgvector + tsvector + pg_trgm)
                                 │
پرسش کاربر ──► hybrid retrieval + RRF ──► Gemma با ارجاع [DSH-...]
                                          اگر شاهدی نبود: «دانش کافی ندارم»
```

تجربه‌های تأییدشده + دو رضایت (ذخیره دانش، استفاده آموزشی) + بدون PII وارد دیتاست آموزش می‌شوند.

## سرویس‌ها

| سرویس | نقش |
|---|---|
| `postgres` (pgvector/pg16) | داده اصلی، `vector`، `pg_trgm`، لاگ‌های trace |
| `redis` | صف RQ، وضعیت مکالمه/مرحله کاربر |
| `minio` | فایل صوتی و متن اصل (S3-compatible) |
| `api` | `uvicorn` — `/health`، `/webhook/bale`، پنل `/admin` |
| `worker` | `rq` روی صف‌های `audio` (Whisper) و `ai` (استخراج) |
| `poller` | `getUpdates` بله (حالت پیش‌فرض ورودی) |

## راه‌اندازی

```bash
sudo bash scripts/deploy.sh          # نصب/به‌روزرسانی/ترمیم
sudo bash scripts/deploy.sh --warm-models   # دانلود یک‌باره Whisper + bge-m3
sudo bash scripts/deploy.sh --rollback      # بازگشت به آخرین نسخه سالم
sudo bash scripts/deploy.sh --sync-env      # افزودن کلیدهای تازه .env.example به .env
sudo bash scripts/deploy.sh --gpu           # اجرای Whisper روی GPU (نیازمند NVIDIA Container Toolkit)
bash scripts/fetch_models.sh         # دانلود/ترمیم مدل‌ها (خودش با sudo ادامه می‌دهد)
bash scripts/check_server.sh         # بررسی فقط-خواندنی سرور
bash scripts/clean_server.sh         # نمایش فایل‌های خارج از گیت (dry-run)
```

پیش‌نیاز: Docker + Docker Compose، دست‌کم ۱۲GB فضای آزاد، دسترسی به Docker Hub (اسکریپت خودش پروکسی/میرور ایرانی را امتحان می‌کند).

سلامت سرویس: `curl -s http://127.0.0.1:8000/health` باید همه مقادیر `ok` باشند (postgres، redis، config).

### متغیرهای محیطی

`.env` از `.env.example` ساخته می‌شود و هرگز کامیت نمی‌شود. هر کلیدی که بعداً به `.env.example` اضافه شود، هر دیپلوی (و دستور `--sync-env`) آن را به `.env` اضافه می‌کند؛ مقادیری که از قبل وجود دارند هرگز بازنویسی نمی‌شوند. کلیدهای ضروری:

| کلید | توضیح |
|---|---|
| `BALE_TOKEN` | توکن ربات بله |
| `BALE_API_BASE` | پیش‌فرض `https://tapi.bale.ai` |
| `BALE_WEBHOOK_SECRET` | خالی = حالت poller؛ پرشده = حالت webhook |
| `OPENAI_BASE_URL` / `OPENAI_MODEL` / `OPENAI_API_KEY` | سرور Gemma 4 سازگار با OpenAI |
| `EMBEDDING_MODEL` / `EMBEDDING_DIM` | پیش‌فرض `BAAI/bge-m3` / `1024` (باید هم‌خوان باشد). اگر اسکریپت مدل را از ModelScope بیاورد، مقدارش مسیر محلی `/root/.cache/huggingface/bge-m3` می‌شود |
| `STT_MODEL` / `STT_DEVICE` / `STT_COMPUTE_TYPE` | Whisper؛ روی CPU `small`/`medium` با `int8` واقع‌بینانه‌تر است. روی میزبان GPU، `deploy.sh --gpu` این دو را به `cuda`/`float16` تغییر می‌دهد |
| `GPU` | `1` = افزودن دائمی `docker-compose.gpu.yml` در هر دیپلوی |
| `HF_ENDPOINT` / `HF_HUB_DISABLE_XET` | آینه دانلود مدل. روی سرورهای ایران `huggingface.co` باز است ولی CDN فایل‌ها نه؛ `bash scripts/fetch_models.sh` اول آینه‌های HF را با دانلود واقعی وزنه تست می‌کند و اگر هیچ‌کدام جواب نداد، همان فایل‌ها را از `modelscope.cn` در `./model-cache` می‌نشاند و `EMBEDDING_MODEL`/`STT_MODEL` را به مسیر محلی تغییر می‌دهد |
| `STORAGE_BACKEND` / `MINIO_*` | `minio` (پیش‌فرض تولید) یا `local` |
| `ADMIN_USER_IDS` | شناسه عددی مدیران بله؛ **بدون آن هیچ دانشی تأیید نمی‌شود** |
| `ADMIN_PASSWORD_HASH` / `ADMIN_SESSION_SECRET` | ورود پنل وب `/admin` |
| `RAG_TOP_K` / `RAG_MIN_SCORE` | تعداد شاهد و کف امتیاز معنایی |
| `MAX_CLARIFICATIONS` / `MAX_HISTORY_TURNS` | سقف سؤال تکمیلی و تاریخچه گفتگو |
| `MAX_AUDIO_MB` | سقف فایل صوتی (سقف بله در `getFile` برابر ۲۰MB است) |

مدل‌هایی که سرویس‌های محلی استفاده می‌کنند (مدل چت روی همین سرور نیست، از `OPENAI_BASE_URL` می‌آید):

| نقش | مدل | مسیر در کانتینر | حجم تقریبی |
|---|---|---|---|
| امبدینگ (RAG) | `BAAI/bge-m3` (۱۰۲۴ بعد، CLS pooling) | `/root/.cache/huggingface/bge-m3` | ۲.۲GB |
| رونویسی گفتار | `Systran/faster-whisper-medium` (CTranslate2) | `/root/.cache/huggingface/faster-whisper-medium` | ۱.۵GB |
| پاسخ‌دهی | `Iag4a/Gemma-4-26B-A4B-it` روی سرور GPU جدا | — | — |

ساخت هش گذرواژه پنل:

```bash
python -c "from app.security import hash_password; print(hash_password('رمز-دلخواه'))"
```

## استفاده از ربات

- `/start` → منو؛ «✍️ ثبت تجربه متنی» یا «🎙 ثبت تجربه با ویس».
- پیش از اولین ثبت، در «🔐 تنظیمات حریم خصوصی» باید «✅ ذخیره دانش» فعال شود؛ «✅ استفاده آموزشی» جداگانه است.
- «🧠 گفتگو با هوش مصنوعی» فقط از دانش تأییدشده پاسخ می‌دهد و منبع هر جمله را با `[DSH-...]` نشان می‌دهد.
- «📚 تجربیات من» و «📊 آمار مشارکت» وضعیت را نشان می‌دهند.

## پنل مدیریت

- **درون ربات:** دکمه «🛠 پنل مدیریت» برای `ADMIN_USER_IDS`؛ بازبینی/تأیید/رد تجربه، وضعیت پردازش‌ها، trace پاسخ‌ها، دسته‌بندی‌ها، نقش کاربران، ساخت دیتاست.
- **وب:** `http://127.0.0.1:8000/admin` با گذرواژه `ADMIN_PASSWORD_HASH`؛ جلسه با `ADMIN_SESSION_SECRET` امضا می‌شود و پس از `ADMIN_SESSION_TTL_SEC` منقضی می‌گردد.

تأیید یک تجربه همان لحظه آن را embedding و ایندکس می‌کند؛ اگر رضایت ذخیره‌سازی لغو شده باشد، تجربه تأیید می‌شود ولی وارد جست‌وجو نمی‌شود و از پاسخ‌ها حذف می‌گردد.

## دیتاست آموزش (Unsloth)

از پنل مدیریت → «ساخت دیتاست». خروجی در `DATASET_DIR`:

| فایل | قالب |
|---|---|
| `train.jsonl` / `validation.jsonl` / `test.jsonl` | Alpaca: `instruction`/`input`/`output` |
| `train.chat.jsonl` / `validation.chat.jsonl` / `test.chat.jsonl` | `messages` (ورودی مستقیم Unsloth برای Gemma) |
| `knowledge.jsonl` | همه رکوردها با برچسب split |
| `dataset_metadata.json` / `dataset_quality_report.json` | آمار، سیاست تقسیم ۸۰/۱۰/۱۰ بر پایه `sha256(source_id)`، تعداد ردشده‌ها |
| `dataset_sources.jsonl` | شناسه منابع |

هیچ منبعی در دو split نمی‌افتد، رکوردهای تکراری حذف می‌شوند و هر رکوردی که PII داشته باشد کنار گذاشته می‌شود.

## لاگ‌ها و ردگیری

هر سرویس همان لاگ JSON را هم به `stdout` (برای `docker compose logs`) و هم به یک فایل چرخشی روی هاست می‌نویسد:

| فایل | سرویس | چه چیزی دارد |
|---|---|---|
| `./var/logs/api.log` | `api` | درخواست‌های webhook، health، خطاهای HTTP، پاسخ‌های RAG در سمت API |
| `./var/logs/worker.log` | `worker` | رونویسی، استخراج دانش، ایندکس، شکست jobها با نام مرحله |
| `./var/logs/poller.log` | `poller` | هر update بله، هر کنش کاربر/مدیر در ربات، ارسال پیام‌ها، پاسخ‌های چت |

- چرخش فایل با `LOG_MAX_MB` (پیش‌فرض ۲۰ مگابایت) و `LOG_BACKUP_COUNT` (پیش‌فرض ۱۰ نسخه)؛ برای خاموش کردن فایل‌ها `LOG_DIR=off`.
- رخدادهای کلیدی: `bot.user.action` (دکمه‌های منو)، `bot.user.text` (متن کاربر با پیش‌نمایش ۲۰۰ نویسه‌ایِ PII‌پاک‌شده)، `bot.user.audio`، `bale.api.response` (پیام ارسالی ربات با پیش‌نمایش)، `consent.updated`، `admin.action.started`، `admin.experience.reviewed` (با `indexed_chunks`)، `pipeline.stage.*`، `rag.retrieval.completed`، `chat.answer.trace_saved`.
- توکن بله، رمزها و کلیدها هرگز نوشته نمی‌شوند و فیلدهای حساس (`prompt`, `transcript`, `token`, …) به‌صورت `[omitted]` درمی‌آیند.

```bash
```bash
tail -f var/logs/worker.log              # رونویسی، استخراج، ایندکس
```

فهرست کامل رخدادها، فیلدها و دستورهای جست‌وجو در [`docs/LOGGING.md`](docs/LOGGING.md) است.

## ساختار کد

```
app/
  main.py            FastAPI: health، webhook بله، mount پنل
  bot/               ماشین وضعیت فارسی + poller؛ texts.py = همهٔ متن‌های کاربر
  messaging/         پورت پیام‌رسان + آداپتر بله
  audio/             Whisper، پاک‌سازی متن فارسی، storage
  ai/                آداپتر Gemma (OpenAI-compatible)، embedding، استخراج JSON
  knowledge/service  چرخه عمر دانش، نسخه‌ها، ایندکس
  rag/               بازیابی ترکیبی + پاسخ‌دهی با ارجاع اجباری
  memory/            وضعیت Redis + نوبت‌های گفتگو در Postgres
  admin/             پنل ربات و پنل وب
  dataset/           سازنده دیتاست
  worker/            صف RQ و pipeline
  migrations/        مهاجرت‌های افزایشی
  security.py        رضایت، PII، هش گذرواژه، جلسه پنل
  observability.py   لاگ JSON بدون راز و PII، هم روی stdout و هم فایل چرخشی
docs/                ARCHITECTURE / LOGGING / DEPLOY
scripts/             deploy / rebuild / check_server / fetch_models / clean_server
                     gpu_preflight.py / best_proxy / probe_models
tests/               unittest برای منطق حساس

docker-compose.yml        استک اصلی
docker-compose.gpu.yml    override اختیاری GPU (با --gpu یا GPU=1)
requirements.txt          وب و داده
requirements-ml.txt       Whisper + embedding + torch
requirements-gpu.txt      cuBLAS/cuDNN برای GPU (فقط با WITH_CUDA=1)
```

## تست

```bash
DATABASE_URL="sqlite://" python -m unittest tests.test_core -v
```

تست‌ها فقط منطق خالص را پوشش می‌دهند (استخراج، PII، RAG، صف، پارس بله، دیتاست). مسیرهای وابسته به Postgres/Redis/MinIO/بله در تست خودکار پوشش ندارند و باید روی سرور با `check_server.sh` و `/health` بررسی شوند.

## اجرای Whisper روی GPU

```bash
sudo bash scripts/deploy.sh --no-proxy --gpu     # خود دیپلوی هم preflight را اجرا می‌کند
docker compose exec -T worker python scripts/gpu_preflight.py   # اجرای دستی
```

`--gpu` ایمیج را با کتابخانه‌های CUDA می‌سازد، `worker` را به GPU وصل می‌کند و Whisper را در `float16` اجرا می‌کند؛ اگر کتابخانه‌ها لود نشوند، خود کد به CPU برمی‌گردد و `stt.device.fallback` را لاگ می‌کند. جزئیات و راه برگشت در [`docs/DEPLOY.md`](docs/DEPLOY.md).

## پاک‌سازی و نگهداری

```bash
bash scripts/clean_server.sh              # فقط نمایش فایل‌های خارج از گیت
sudo bash scripts/clean_server.sh --apply # حذف واقعی، با نگه‌داشتن .env و داده‌ها
```

`.env`، `model-cache/`، `var/` (صدا/دیتاست/لاگ)، `logs/`، `backups/` و `.venv/` هرگز حذف نمی‌شوند.

## محدودیت‌ها و نکات عملیاتی

- **Whisper روی CPU:** `large-v3` با `int8` چند برابر زمان واقعی طول می‌کشد؛ برای فایل‌های بلند `small`/`medium` بگذارید یا روی میزبان GPU، `STT_DEVICE=cuda` و `STT_COMPUTE_TYPE=float16` استفاده کنید. سقف زمان هر job در صف ۹۰۰ ثانیه است.
- **اولین اجرا:** مدل‌های Whisper و bge-m3 باید یک‌بار دانلود شوند (`--warm-models`)؛ بدون دسترسی به HuggingFace، ایندکس و تبدیل ویس شکست می‌خورد.
- **تأیید مدیر الزامی است:** تا تجربه‌ای تأیید نشود، پاسخ‌ها «دانش کافی ندارم» هستند.
- **پاسخ‌دهی همگام:** پرسش‌ها در همان درخواست webhook/poller پردازش می‌شوند؛ با `LLM_TIMEOUT_SEC=300` یک پرسش می‌تواند صف poller را کند کند.
- `LLM_CONCURRENCY` و `STT_CONCURRENCY` فعلاً در کد استفاده نمی‌شوند (یک worker، یک صف).
- مسیر جست‌وجوی trigram برای متن‌های بلند بازده کمی دارد؛ کیفیت اصلی از embedding + جست‌وجوی متنی می‌آید.
- پنل `/admin` به‌صورت پیش‌فرض روی `127.0.0.1` bind می‌شود؛ CSRF و rate-limit ندارد، آن را پشت دسترسی محدود (VPN/IP مجاز) نگه دارید.
- رکورد کوتاه و PII زیاد، دیتاست آموزش را ضعیف می‌کند؛ کیفیت مدل نهایی به حجم تجربه‌های تأییدشده بستگی دارد.

## مجوز

MIT — فایل [LICENSE](LICENSE).
