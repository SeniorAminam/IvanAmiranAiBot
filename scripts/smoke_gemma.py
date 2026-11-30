"""Live extraction check against the configured chat endpoint."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai import get_llm
from app.ai.extraction import extract_knowledge

SAMPLE = (
    "در معامله خرید آپارتمان، اول نیاز مشتری را میپرسم مثلاً مصرفی است یا سرمایهگذاری. "
    "برای مالکی که قیمت بالا داده، ابتدا معاملات مشابه محله را جمعآوری میکنم و با ارقام مشخص "
    "صحبت میکنم. تجربه من این است که نباید مستقیم بگوییم قیمتتان بالاست. "
    "یک بار مشتری مصرفی داشتیم که بودجهاش محدود بود و با همین روش توافق کردیم."
)

result = extract_knowledge(
    get_llm(), SAMPLE, ["مذاکره", "قیمتگذاری", "شناخت نیاز مشتری"]
)
print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
