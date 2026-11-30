# ممیزی چرخهٔ دانش تا پاسخ

## محدوده و وضعیت اولیه

این بخش معماری و یافته‌های قبل از اصلاح را ثبت می‌کند. فایل `RTK.md` و پوشهٔ `.git` در workspace موجود نبودند؛ بنابراین دستورالعمل ارجاع‌شده و تاریخچهٔ Git قابل بررسی نبود. Docker CLI نیز در محیط بررسی موجود نبود؛ از این رو سرویس زندهٔ Bale، PostgreSQL/pgvector، Redis، MinIO و مدل خارجی در این نوبت اجرا نشدند.

## معماری واقعی فعلی

### ورود دانش

1. `app/bot/poller.py::run_poller` از Bale به‌صورت long polling update می‌گیرد و `app/bot/handlers.py::handle_message` پیام را مسیریابی می‌کند. مسیر HTTP وب‌هوک نیز در `app/main.py::bale_webhook` به همان handler می‌رسد.
2. متن تجربه در `app/worker/jobs.py::save_text_media` به‌عنوان `MediaFile` از نوع `document` ثبت می‌شود. صوت/فایل صوتی در handler دانلود و در `MediaFile` ذخیره می‌شود.
3. برای صوت، job صف `audio` تابع `transcribe_media` را اجرا می‌کند. `app/audio/transcribe.py::transcribe` با faster-whisper متن خام را می‌سازد؛ `app/audio/text.py::make_versions` نسخهٔ اصلاح‌شده و نسخهٔ PII-redacted می‌سازد و `Transcript` ثبت می‌شود.
4. job صف `ai` تابع `analyze_media` را اجرا می‌کند. `app/ai/extraction.py::extract_knowledge` پاسخ JSON مدل را با Pydantic اعتبارسنجی و نکته‌های فاقد نقل‌قول منطبق را حذف می‌کند. `app/knowledge/service.py::create_experience` تجربه، نسخه و audit را ثبت می‌کند. سؤال تکمیلی در `Clarification` ذخیره می‌شود.
5. مدیر از پنل داخل ربات تجربه را تأیید می‌کند. `review_experience` در صورت رضایت ذخیره‌سازی، `index_experience` را صدا می‌زند. متن پاک‌سازی‌شده به قطعات ۹۰۰ نویسه‌ای با هم‌پوشانی ۱۲۰ نویسه تقسیم و با embedder محلی BAAI/bge-m3 بردارسازی می‌شود؛ `KnowledgeChunk` شامل متن، `Vector(DIM)` و `tsvector` در PostgreSQL/pgvector ذخیره می‌شود.

### پرسش تا پاسخ

1. سؤال متنی در `handle_message` به `_answer_chat` می‌رسد. تاریخچه از PostgreSQL خوانده می‌شود.
2. `app/rag/retriever.py::retrieve` سؤال را با همان `SentenceTransformerEmbedder` بردارسازی می‌کند و جست‌وجوی pgvector، `tsvector` و trigram را با RRF ترکیب می‌کند. سپس فقط تجربه‌های `approved` را برمی‌گرداند.
3. `app/rag/answerer.py::answer_question` context می‌سازد و `OpenAICompatibleChat.chat` را صدا می‌زند. ارجاع‌های نامعتبر حذف می‌شوند و در نبود hit پاسخ abstention برمی‌گردد.
4. `_answer_chat` پرسش/پاسخ را در `messages` نگه می‌دارد و متن را با adapter بله ارسال می‌کند.

### مدل‌ها و ذخیره‌سازی

- مدل مکالمه: `OPENAI_MODEL` از طریق endpoint سازگار با OpenAI.
- مدل embedding برای ingestion و query یکسان است: `EMBEDDING_MODEL`؛ بعد بردار از `EMBEDDING_DIM` هنگام import مدل دیتابیس گرفته می‌شود.
- وضعیت jobها در `processing_jobs` و صف در Redis/RQ است؛ جدول وضعیت پایدار ingestion مستقل از job وجود ندارد.
- منابع: `media_files`, `transcripts`, `experiences`, `experience_versions`, `knowledge_chunks`, `processing_jobs`, `messages` و `dataset_runs`.

## مشکلات و شواهد اولیه

| مشکل | شاهد در کد | علت و اثر |
|---|---|---|
| برای هر پرسش گزارش اجرای پایدار وجود ندارد | `app/bot/handlers.py::_answer_chat`, `app/rag/answerer.py::answer_question` | retrievalها، context واقعی، مدل، زمان‌ها و خطاها فقط در متغیرهای محلی‌اند؛ مدیر نمی‌تواند علت پاسخ یا عدم پاسخ را بازبینی کند. |
| برای هر منبع، نمای یکپارچهٔ ingestion وجود ندارد | `MediaFile`, `ProcessingJob`, `Transcript`, `KnowledgeChunk`؛ وضعیت در پنل داخل ربات | داده‌ها قابل join هستند اما صفحه‌ای برای وضعیت مراحل، تعداد chunk و خطاها وجود ندارد. `ProcessingJob.attempts` نیز به‌روزرسانی نمی‌شود. |
| chunk بازیابی‌شده معمولاً به مدل نمی‌رسد | `app/rag/answerer.py` خط ساخت `lines` | اگر `summary` موجود باشد، prompt از `summary` استفاده می‌کند و `Hit.excerpt` بازیابی‌شده کنار گذاشته می‌شود؛ بنابراین جزئیات مرتبط ممکن است گم شوند. |
| چند chunk یک تجربه می‌توانند در RRF چندبار رأی بدهند | `app/rag/retriever.py::rrf` و سه query روی `knowledge_chunks` | RRF با `experience_id` کلید می‌زند اما هر query ردیف‌های chunk را برمی‌گرداند؛ chunkهای متعدد یک تجربه می‌توانند رتبه را بیش از حد تقویت کنند. |
| فیلتر تأیید پس از محدودکردن نتایج اعمال می‌شود | `app/rag/retriever.py::retrieve` | draft/rejectedها ممکن است top-k جست‌وجوی اولیه را پر کنند و بعد حذف شوند؛ نتیجه، recall کمتر از حد انتظار است. |
| لغو رضایت ذخیره‌سازی retrieval را خاموش نمی‌کند | `app/knowledge/service.py::review_experience`, `app/rag/retriever.py` | فقط هنگام index رضایت بررسی می‌شود؛ query وضعیت فعلی رضایت را بررسی نمی‌کند و chunk قبلی باقی می‌ماند. |
| رضایت در ingestion شرط ورود نیست | `app/bot/handlers.py`, `app/worker/jobs.py::save_text_media` | متن/صوت قبل از بررسی رضایت در storage و DB ثبت می‌شود. |
| وضعیت و error job برای retry/نظارت کافی نیست | `app/worker/queue.py::enqueue`, `app/worker/jobs.py::_mark` | DB قبل از enqueue commit می‌شود؛ شکست Redis job را `queued` جا می‌گذارد و dedupe مانع enqueue دوباره می‌شود. زمان شروع/پایان و تعداد تلاش ثبت مؤثر ندارند. |
| پاسخِ failed می‌تواند از مدل knowledge عمومی بی‌ارجاع برگردد | `app/rag/answerer.py::answer_question` | ارجاع معتبر حذف/جمع‌آوری می‌شود اما پاسخ بدون citation معتبر همچنان پذیرفته می‌شود. |
| متن تکمیلی در index و dataset مصرف نمی‌شود | `app/knowledge/service.py::answer_clarification`, `index_experience`, `app/dataset/builder.py` | جواب داخل لیست تو‌در‌تو `structured["clarifications"]` می‌ماند؛ index فقط رشته‌های سطح بالا را لحاظ می‌کند و dataset آن را نمی‌خواند. |
| Dataset PII را در همهٔ فیلدها نمی‌سنجد | `app/dataset/builder.py::_record`, `build_dataset` | بررسی فقط `raw_answer` را می‌بیند؛ عنوان، topic و tagها قبل از صدور بررسی/رداکت نمی‌شوند. |
| وب‌هوک بدون secret fail-open است | `app/main.py::bale_webhook` | اگر `BALE_WEBHOOK_SECRET` خالی باشد، هیچ احراز هویتی اعمال نمی‌شود. |
| Poller update ناموفق را تأیید می‌کند | `app/bot/poller.py::run_poller` | `confirm_update` در `finally` است؛ update پس از exception از دست می‌رود. |

## اصلاحات مصوب در همین مأموریت

- افزودن گزارش پایدار `AnswerTrace` با سؤال پالایش‌شده، مدل‌ها، timing هر مرحله، نتایج chunk، scoreهای vector/lexical/trigram/RRF، context و prompt نهایی پالایش‌شده، پاسخ و خطای امن.
- ساخت مسیر بازیابی که هر chunk را یکتا رتبه‌بندی کند، نتیجه را به تجربه تجمیع کند، فیلتر `approved` و رضایت جاری را در خود query اعمال کند، و متن chunk واقعی را به مدل بدهد.
- الزام citation معتبر برای پذیرش پاسخ؛ در غیر این صورت abstention.
- ثبت زمان/تعداد تلاش job، مدیریت enqueue تکرارپذیر، و جلوگیری از تأیید update پیش از موفقیت پردازش.
- افزودن دکمه‌های مدیر در ربات برای وضعیت ingestion، خطاها، گزارش پاسخ‌ها و آمار کلی.
- افزودن migration افزایشی و قابل rollback؛ بدون حذف دادهٔ اصلی.
- افزودن تست واحد و یک تست انتهابه‌انتها با PostgreSQL/pgvector واقعی، در صورت وجود سرویس. تست زنده Bale/مدل خارجی فقط در صورت دسترسی واقعی اجرا می‌شود.

## محدودیت‌های اثبات

تست واحد می‌تواند منطق RAG، citation، رداکشن، ثبت trace و مراحل handler را با doubles بررسی کند. اثبات واقعی ذخیره و جست‌وجوی pgvector نیازمند PostgreSQL دارای extension `vector` است؛ مسیر شبکهٔ Bale و مدل خارجی هم بدون credential و سرویس در دسترس قابل ادعای موفقیت نیستند.

## نتیجهٔ اجرا پس از اصلاح

| مورد | وضعیت نهایی |
|---|---|
| trace پایدار پاسخ، timing، مدل، chunkها، context و prompt پالایش‌شده | پیاده‌سازی شد؛ از دکمهٔ «پاسخ‌های اخیر» در پنل داخل ربات قابل بازبینی است |
| وضعیت ingestion و جزئیات job و خطاها | پیاده‌سازی شد؛ از دکمهٔ «عملیات و خطاها» در پنل داخل ربات قابل بازبینی است |
| فیلتر وضعیت approved و آخرین رضایت ذخیره‌سازی پیش از LIMIT | پیاده‌سازی شد در هر سه مسیر vector/text/trigram |
| RRF بدون رأی چندبارهٔ یک تجربه در یک مسیر | پیاده‌سازی شد؛ بهترین chunk هر تجربه در هر مسیر نگه داشته می‌شود |
| تحویل chunk واقعی و الزام citation معتبر | پیاده‌سازی شد؛ بدون شاهد یا citation معتبر پاسخ abstention می‌شود |
| ingest، retry و polling | رضایت پیش از ثبت، retry با `Retry(max=3, interval=[30,120,600])`، timeout برابر ۹۰۰ ثانیه، repair enqueue برای متن و تحویل مجدد صوت، و تأیید update فقط پس از موفقیت |
| توضیح تکمیلی و index مجدد | پاسخ clarification وارد index و dataset می‌شود؛ ویرایش تجربهٔ تأییدشده embedding را تازه می‌کند |
| migration | `0001_knowledge_flow_observability.sql` افزایشی و فایل `.down.sql` اضافه شد؛ اجرای live انجام نشد |
| تست‌ها و کامپایل | ۲۰ تست واحد OK؛ `compileall -q app tests` OK؛ DDL مدل‌ها با dialect PostgreSQL کامپایل شد |
| سناریوهای پاسخ | مستقیم، مفهومی، ترکیبی و بی‌ربط با retrieval شبیه‌سازی‌شده تست شدند؛ این جایگزین آزمون pgvector واقعی نیست |
| اجراهای خارجی | Docker CLI موجود نبود؛ migration زنده، Postgres/Redis/MinIO، Bale، Whisper، UI و مدل خارجی این نوبت تست نشدند |

### نکات باقی‌مانده

- `redact_pii` مبتنی بر regex است و کشف همهٔ نام‌ها یا شکل‌های نوشتاری PII را تضمین نمی‌کند.
- جدول `messages` متن اصلی مکالمه را مانند طراحی قبلی نگه می‌دارد؛ traceهای جدید پالایش می‌شوند.
- لغو رضایت retrieval بعدی را متوقف می‌کند اما دادهٔ منبع/سوابق و datasetهای قبلاً صادرشده را حذف یا پس نمی‌گیرد.
- آدرس مدل موجود در تنظیمات نمونه HTTP است؛ استقرار باید TLS معتبر یا شبکهٔ خصوصی امن داشته باشد.
- اجرای rollback migration فقط روی محیط نسخه‌پشتیبان‌گرفته‌شده انجام شود؛ downgrade سوابق observability را حذف می‌کند و دادهٔ اصلی دانش را نگه می‌دارد.
