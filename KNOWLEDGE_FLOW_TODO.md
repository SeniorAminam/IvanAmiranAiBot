# کارهای چرخهٔ دانش تا پاسخ

## ممیزی و اصلاح کد

- [x] استخراج معماری واقعی ingestion تا پاسخ از کد
- [x] ثبت شواهد و علت‌های اولیه در `KNOWLEDGE_FLOW_AUDIT.md`
- [x] افزودن trace پایدار و پالایش اطلاعات حساس
- [x] instrument کردن بازیابی chunk، scoreها و زمان مرحله‌ها
- [x] جلوگیری از retrieval دانش بدون رضایت جاری
- [x] الزام citation و abstention بدون استناد معتبر
- [x] درست کردن ingestion job state، retry و update acknowledgment
- [x] افزودن نمای وضعیت jobها و خطاهای ingestion در پنل داخل ربات
- [x] افزودن history و جزئیات trace پرسش/پاسخ در پنل داخل ربات
- [x] افزودن migration افزایشی و downgrade مستند
- [x] ثبت نتایج واقعی و محدودیت اجرای سرویس در `KNOWLEDGE_FLOW_AUDIT.md`

## آزمون

- [x] تست‌های واحد برای پردازش، منطق retrieval، citation، PII و trace — ۲۰ تست OK
- [x] تست مستقیم دانش با retrieval شبیه‌سازی‌شده
- [x] تست مفهومی، ترکیبی و پرسش بی‌ربط/abstention با retrieval شبیه‌سازی‌شده
- [ ] تست سرویس‌های PostgreSQL/pgvector و Redis در صورت فراهم بودن زیرساخت
- [ ] تست end-to-end بله و مدل خارجی در صورت وجود credential و دسترسی

کامپایل Python برای `app` و `tests` موفق شد. Docker CLI در محیط حاضر نبود؛ بنابراین موارد انتهابه‌انتها عمداً به‌عنوان تست زندهٔ موفق گزارش نشده‌اند.
