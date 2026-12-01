# معماری IVAN KNOWLEDGE

چهار مسیر اصلی در سیستم وجود دارد: ورود پیام از بله، ثبت و تحلیل تجربه، پاسخ‌دهی مستند، و ساخت دیتاست. همهٔ آن‌ها از `app/` شروع می‌شوند و هیچ منطقی در `docker-compose.yml` نیست.

## سرویس‌ها

| سرویس | فایل ورودی | نقش |
|---|---|---|
| `poller` | `app/bot/poller.py` | `getUpdates` بله، ساخت کاربر، اجرای ماشین وضعیت |
| `worker` | `worker.py` | صف‌های RQ `audio` (رونویسی) و `ai` (استخراج دانش) |
| `api` | `app/main.py` | `/health`، `/webhook/bale`، پنل وب `/admin` |
| `postgres` | `app/migrations/*.sql` | داده، `pgvector`، `pg_trgm`، trace پاسخ‌ها |
| `redis` | — | صف RQ، وضعیت و مرحلهٔ مکالمه |
| `minio` | — | فایل صوتی و متن اصل (S3-compatible) |

## مسیر یک تجربه

```
ویس/متن کاربر
  ├─ handlers._ingest_audio / _handle_message(text)
  │    • رضایت و سقف حجم → MinIO → MediaFile (sha256 برای دئوپلیکیشن)
  │    • enqueue("transcribe", queue="audio")
  ▼
worker.transcribe_media
  • Whisper (faster-whisper) → Transcript
  • enqueue("analyze", queue="ai")
  ▼
worker.analyze_media
  • Gemma 4 (OpenAI-compatible) با خروجی JSON → Extraction
  • اگر ابهام باشد: Clarification + اعلان «❓ سؤال تکمیلی»
  • وگرنه: Experience(status=pending_review) + اعلان به کارشناس
  ▼
مدیر در «📥 بازبینی دانش» تأیید می‌کند
  • chunking → embedding (bge-m3) → knowledge_chunks
  • فقط تجربه‌های approved + رضایت فعال در جست‌وجو دیده می‌شوند
```

## مسیر یک پاسخ

```
سؤال کاربر
  → poller._answer_chat (پیام «🔎 در حال بررسی…»)
  → rag.retrieve: vector (pgvector) + FTS + trigram، ادغام با RRF
  → اگر شاهدی نبود: پاسخ ثابت «دانش ثبت‌شده کافی…» بدون صدا زدن مدل
  → وگرنه: Gemma با شواهد شماره‌دار [DSH-…]
  → فیلتر citations: هر ارجاعی که در شواهد نباشد حذف می‌شود
  → بی‌ارجاع = پاسخ رد می‌شود و به abstention تبدیل می‌گردد
  → AnswerTrace (پرامپت، شواهد، زمان‌بندی، وضعیت) در Postgres
```

نکتهٔ مهم: هر سؤالی که به دانش تأییدشده نزدیک نباشد، **به مدل نمی‌رسد**. این تنها دلیل رایج «در ۹روتر درخواستی نمی‌بینم» است.

## آداپترهای قابل تعویض

| پورت | پیاده‌سازی پیش‌فرض | جایگزینی |
|---|---|---|
| `ai.LLM` | `OpenAICompatibleChat` | هر endpoint سازگار با OpenAI |
| `ai.Embedder` | `SentenceTransformerEmbedder` (bge-m3، ۱۰۲۴ بعد) | مدل محلی دیگر با `EMBEDDING_DIM` هم‌خوان |
| `messaging.MessagingPort` | `BaleMessenger` | `app/messaging/registry.py` |

## چرخهٔ وضعیت تجربه

`draft` → `needs_clarification` → `pending_review` → `approved` / `rejected`

نسخه‌بندی محتوا (`ExperienceVersion`) و chunkها جدا نگه داشته می‌شوند تا تأیید مجدد، ایندکس قدیمی را جایگزین کند و بی‌سر و صدا تکرار نشود.
