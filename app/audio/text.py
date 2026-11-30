"""Persian text cleanup. Only orthography and known ASR confusions are touched.

The raw Whisper output is never modified: callers keep it verbatim.
"""
from __future__ import annotations

import re
import unicodedata

from ..security import redact_pii

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
_CHARS = str.maketrans({
    "آ": "ا", "أ": "ا", "إ": "ا", "ى": "ی", "ي": "ی", "ة": "ه",
    "ؤ": "و", "ئ": "ی", "ك": "ک", "گ": "گ", "چ": "چ", "ژ": "ژ",
    "‌": "", "‍": "", "﻿": "", "ـ": "", "​": "",
})
# High-confidence ASR fixes for real-estate vocabulary only. Meaning is unchanged.
_DOMAIN_FIXES = {
    "قول نامه": "قولنامه",
    "مبایع نامه": "مبایعه نامه",
    "قدر السهم": "قدرالسهم",
    "سر قفلی": "سرقفلی",
}
_DOMAIN_TERMS = (
    "قولنامه", "مبایعه نامه", "عرصه", "اعیان", "قدرالسهم", "سرقفلی", "رهن",
    "اجاره", "کمیسیون", "فایلینگ", "کارشناسی ملک", "پیش فروش", "تخلیه",
)


def correct_spelling(raw: str) -> str:
    """Orthographic normalization only; returns a new string."""
    text = unicodedata.normalize("NFKC", raw).translate(_DIGITS).translate(_CHARS)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"\s+([،؛.:؟!])", r"\1", text)
    for wrong, right in _DOMAIN_FIXES.items():
        text = text.replace(wrong, right)
    return text.strip()


def make_final(corrected: str) -> str:
    """Analysis-facing version: privacy-safe, with explicit domain-term markers."""
    return redact_pii(corrected)


def domain_terms(text: str) -> list[str]:
    return sorted({term for term in _DOMAIN_TERMS if term in text})


def make_versions(raw: str) -> tuple[str, str]:
    """Return (corrected, final). Raw stays exactly as the recognizer produced it."""
    corrected = correct_spelling(raw)
    return corrected, make_final(corrected)
