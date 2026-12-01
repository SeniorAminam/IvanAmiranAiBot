# استقرار و نگهداری

## دیپلوی معمولی

```bash
cd /home/Senior/IvanAmiran/Bots/Bale/Ai/Training
git pull --ff-only origin main
sudo bash scripts/deploy.sh --no-proxy
```

اسکریپت خودش `.env` را کامل می‌کند (فقط کلیدهای غایب)، بکاپ دیتابیس می‌گیرد، ایمیج‌ها را می‌سازد، سرویس‌ها را با health gate بالا می‌آورد و در صورت شکست به نسخهٔ قبلی برمی‌گردد.

| دستور | کار |
|---|---|
| `--sync-env` | فقط `.env` را با `.env.example` هم‌سطح می‌کند و خارج می‌شود |
| `--dry-run` | نقشهٔ کار را چاپ می‌کند بدون تغییر چیزی |
| `--rebuild` / `--no-cache` | ایمیج را دوباره بساز (کامل از صفر) |
| `--rollback` | بازگشت به آخرین ایمیج سالم |
| `--warm-models` | دانلود یک‌بارهٔ Whisper و bge-m3 |
| `--gpu` | افزودن `docker-compose.gpu.yml` برای اجرای Whisper روی GPU |

## وابستگی‌ها و آینه‌ها

- بسته‌های pip از آینهٔ PyPI ایرانی نصب می‌شوند، ولی `torch` جدا و از یک منبع چرخ CPU می‌آید. چرخ `torch` روی PyPI حدود ۱٫۲ گیگ وابستگی CUDA 13 (`cuda-toolkit`، `cudnn-cu13`، `nccl`، `cuda-cusparselt`، `triton`) با خودش می‌آورد که این ایمیج لازمشان ندارد: Whisper روی CTranslate2 اجرا می‌شود و bge-m3 روی CPU.
- `deploy.sh` پیش از بیلد این منابع را به ترتیب امتحان می‌کند و اولین منبعی که واقعاً چرخ `torch` را سرو کند به بیلد می‌دهد: `TORCH_INDEX_URL` (فهرست PEP 503)، سپس `TORCH_FIND_LINKS` (پوشهٔ چرخ‌های تخت)، و در آخر فهرست‌های پیش‌فرض `TORCH_INDEXES` و `TORCH_LINKS`. پیش‌فرض‌ها: `download.pytorch.org/whl/cpu` (از این سرور فیلتر است)، `mirror.nju.edu.cn/pytorch/whl/cpu`، `mirrors.aliyun.com/pytorch-wheels/cpu` و `mirror.sjtu.edu.cn/pytorch-wheels/cpu`.
- اگر هیچ منبعی جواب ندهد، بیلد عمداً در همان لایهٔ `torch` با پیام `ERROR: torch CPU wheels are unreachable ...` می‌ایستد تا ۲۰ گیگ دیسک صرف دانلود CUDA نشود. برای پذیرش عمدی همان مسیر سنگین: `ALLOW_CUDA_TORCH=1` در `.env`.
- در لاگ بیلد، خط `torch CPU wheels: <url> (PEP 503 index|wheel directory)` و سپس `torch <version> cuda_build <None|cuda>` نشان می‌دهد کدام منبع و کدام نسخه استفاده شده است.

## اجرای Whisper روی GPU

پیش‌نیاز روی میزبان: درایور NVIDIA + `nvidia-container-toolkit` (`nvidia-ctk runtime configure --runtime=docker` و ری‌استارت docker).

```bash
sudo bash scripts/deploy.sh --no-proxy --gpu   # در پایان، preflight را خودش اجرا و در لاگ ثبت می‌کند
docker compose exec -T worker python scripts/gpu_preflight.py   # اجرای دستی همین چک
```

- `--gpu` سه کار می‌کند: ایمیج را با `WITH_CUDA=1` می‌سازد (cuBLAS 12 + cuDNN 9 داخل ایمیج)، `STT_DEVICE=cuda` و `STT_COMPUTE_TYPE=float16` را به `worker` می‌دهد، و یک GPU به آن رزرو می‌کند.
- برای دائمی شدن، `GPU=1` را در `.env` بگذارید؛ برای برگشت، آن را حذف کنید و بدون `--gpu` دیپلوی کنید.
- اگر کتابخانه‌های CUDA لود نشوند، `app/audio/transcribe.py` به‌جای شکست job، به `cpu/int8` برمی‌گردد و `stt.device.fallback` را با دلیل لاگ می‌کند.
- میزان VRAM: Whisper medium در float16 حدود ۱.۵GB. امبدینگ bge-m3 روی CPU می‌ماند تا ۳ تا ۴ گیگ خالی کارت برای کارهای دیگر بماند.
- اگر GPU مشغول باشد و حافظه کافی نباشد، `cuda` استثنا می‌دهد و همان fallback فعال می‌شود؛ چیزی از دست نمی‌رود، فقط کندتر است.

## پاک‌سازی پروژه روی سرور

هدف: حذف هر چیزی که در گیت نیست، ولی دادهٔ عملیاتی و رازها سالم بمانند.

```bash
bash scripts/clean_server.sh              # فقط نمایش (dry-run)
sudo bash scripts/clean_server.sh --apply # حذف واقعی
```

اسکریپت این‌ها را **هرگز** حذف نمی‌کند: `.env`، `model-cache/`، `var/` (صدا، دیتاست، لاگ)، `logs/`، `.deploy/`، `backups/`، `.venv/`. قبل از حذف، همان لیست را چاپ می‌کند تا ببینید چه چیزی می‌رود.

## بررسی سلامت

```bash
curl -s http://127.0.0.1:8000/health
docker compose ps
bash scripts/check_server.sh
```

## بکاپ

`deploy.sh` پیش از هر تغییر دیتابیس یک `pg_dump -Fc` در `backups/` می‌گذارد (`--skip-backup` برای رد کردن). فایل‌های صوتی در volume مین‌آیو هستند و جدا باید بکاپ شوند.
