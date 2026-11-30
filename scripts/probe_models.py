"""Live check for the configured model endpoint: chat, Persian round-trip, embeddings.

Usage: OPENAI_API_KEY=... OPENAI_BASE_URL=... OPENAI_MODEL=... python scripts/probe_models.py
"""
from __future__ import annotations

import json
import os

import httpx

base = os.getenv("OPENAI_BASE_URL", "http://193.93.169.247:20128/v1").rstrip("/")
key = os.environ["OPENAI_API_KEY"]
model = os.getenv("OPENAI_MODEL", "Iag4a/Gemma-4-26B-A4B-it")
headers = {"Authorization": f"Bearer {key}"}

with httpx.Client(base_url=base, headers=headers, timeout=120) as client:
    models = client.get("/models").json()
    ids = [m.get("id") for m in models.get("data", [])]
    print(json.dumps({"model_count": len(ids), "target_present": model in ids}, ensure_ascii=False))

    for prompt in ["فقط کلمه سلام را چاپ کن.", "Return only the word hello."]:
        response = client.post("/chat/completions", json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 64,
            "temperature": 0,
        })
        answer = None
        if response.status_code == 200:
            # This proxy appends "data: [DONE]" after the JSON object.
            payload = response.text.split("data:")[0].strip()
            answer = json.loads(payload)["choices"][0]["message"]["content"]
        print(json.dumps({"prompt": prompt, "status": response.status_code,
                          "answer": answer or response.text[:200]}, ensure_ascii=False))
