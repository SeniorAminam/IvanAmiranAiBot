# لاگ‌ها و ردگیری

هر لاگ یک خط JSON است، هم روی `stdout` و هم در فایل چرخشی روی هاست. هدف این است که بتوان یک پیام کاربر را از لحظهٔ ورود تا پاسخ نهایی ردیابی کرد، بدون آنکه متن خام یا رازها ذخیره شوند.

## فایل‌ها

| فایل | سرویس | محتوا |
|---|---|---|
| `var/logs/poller.log` | `poller` | updateهای بله، کنش کاربر/مدیر، پیام‌های ارسالی، پاسخ چت |
| `var/logs/worker.log` | `worker` | رونویسی، استخراج، ایندکس، شکست job با نام مرحله |
| `var/logs/api.log` | `api` | webhook، health، خطاهای HTTP، trace سمت API |

`LOG_DIR=off` فایل‌ها را خاموش می‌کند. چرخش با `LOG_MAX_MB` (پیش‌فرض ۲۰) و `LOG_BACKUP_COUNT` (پیش‌فرض ۱۰).

## قراردادها

- نام رخداد همیشه `domain.subject.state` است: `pipeline.stage.started`، `rag.answer.completed`، `admin.experience.reviewed`.
- سطوح: `INFO` برای مسیر موفق، `WARNING` برای چیزی که کار را متوقف نکرد، `ERROR` برای شکست job یا پاسخ.
- کلیدهای هویتی ثابت: `update_id`، `user_id`، `media_id`، `experience_id`، `job_id`، `trace_id`، `chunk_id`.
- هیچ رخدادی راز یا متن خام ندارد؛ فیلدهای حساس (`prompt`, `transcript`, `token`, `answer`, `context`, …) به `[omitted]` تبدیل می‌شوند و پیام خطا با `safe_error` پاک می‌شود. پیش‌نمایش متن کاربر حداکثر ۲۰۰ نویسه و پس از `redact_pii` است.

## رخدادهای کلیدی

| رخداد | چه می‌گوید |
|---|---|
| `bot.update.received` / `bot.update.processed` | یک update آمد و با چه مدت پردازش شد |
| `bot.handler.failed` | ماشین وضعیت خطا داد (با `error` پاک‌شده) |
| `bot.user.action` | دکمهٔ منو با نام پایدار (`experience_voice`, `chat`, …) |
| `bot.user.text` | متنی که کاربر فرستاد؛ فقط طول و پیش‌نمایش پاک‌شده |
| `bot.user.audio` | فایل صوتی؛ حجم و MIME |
| `bale.api.response` | هر پیام ارسالی ربات: `preview`، تعداد دکمه‌ها، وضعیت HTTP، تاخیر |
| `consent.updated` | تغییر رضایت ذخیره/آموزش |
| `knowledge.audio.queued` / `knowledge.audio.rejected` | ثبت یا رد فایل با دلیل |
| `pipeline.stage.started` / `pipeline.stage.completed` | مرحلهٔ جاری worker و مدت آن |
| `stt.model.loaded` / `stt.device.fallback` | دستگاه واقعی رونویسی؛ مهم بعد از فعال‌سازی GPU |
| `stt.transcribe.completed` | مدت رونویسی و طول متن |
| `llm.chat.request` / `llm.chat.response` | مدل، میزبان endpoint، توکن‌های مصرفی (`usage_reported`) |
| `rag.retrieval.completed` | تعداد کاندیدها، شاهدهای برگشتی، زمان هر جست‌وجو |
| `rag.answer.completed` | وضعیت `answered`/`abstained`/`uncited`، تعداد ارجاع |
| `chat.answer.failed` | شکست مسیر پاسخ با متن امن خطا |
| `admin.experience.reviewed` | تأیید/رد مدیر و تعداد chunk ایندکس‌شده |
| `dataset.build.completed` | ساخت دیتاست Unsloth و آمار splitها |

## دستورهای پرکاربرد

```bash
# رفتار یک کاربر در یک نشست
grep '"update_id":120' var/logs/*.log

# همهٔ کنش‌های مدیر
grep '"is_admin":true' var/logs/poller.log

# عبور از رونویسی تا ایندکس برای یک فایل
grep '"media_id":"<uuid>"' var/logs/worker.log

# مصرف توکن مدل و میزبان واقعی
grep '"event":"llm.chat.response"' var/logs/poller.log
grep '"event":"llm.chat.request"' var/logs/poller.log

# خطاهای ۲۴ ساعت گذشته (بدون نیاز به postgres)
grep -E '"level":"ERROR"' var/logs/*.log

# استخراج یک فیلد با python (jq لازم نیست)
python3 -c "import json,sys;[print(json.loads(l).get('event')) for l in open('var/logs/poller.log')]"
```

## چرا پاسخ‌ها همیشه به مدل نمی‌رسند

`rag.answer.abstained` با `reason=no_approved_evidence` یعنی بازیابی شاهدی پیدا نکرد و مدل صدا زده نشد؛ بنابراین در داشبورد سرویس مدل هم درخواستی ثبت نمی‌شود. برای دیدن درخواست‌ها باید دانش تأییدشده وجود داشته باشد.

## حریم خصوصی

لاگ‌ها متن تجربه را ذخیره نمی‌کنند، اما `user_id` و `bale_user_id` را دارند. دسترسی به `var/logs` را محدود نگه دارید و در بکاپ‌ها همان‌قدر محتاط باشید که با خود دیتابیس هستید.
