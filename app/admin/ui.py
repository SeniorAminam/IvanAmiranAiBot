"""Minimal server-rendered RTL panel. No JS framework, no CDN."""
from __future__ import annotations

from html import escape as e

NAV = ("<nav><a href='/admin'>داشبورد</a> · <a href='/admin/experiences'>تجربیات</a> · "
       "<a href='/admin/categories'>دستهها</a> · <a href='/admin/experts'>کارشناسان</a> · "
       "<a href='/admin/datasets'>دیتاست</a> · "
       "<form method='post' action='/admin/logout' style='display:inline'>"
       "<button>خروج</button></form></nav>")


def page(title: str, body: str) -> str:
    return f"""<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title>
<style>
body{{font-family:Tahoma,Arial,sans-serif;background:#f6f7f9;color:#222;margin:0;padding:1.5rem}}
nav a{{margin-left:1rem;color:#315a8a;text-decoration:none}}
.card{{background:#fff;border:1px solid #e2e5ea;border-radius:8px;padding:1rem;margin:1rem 0}}
table{{border-collapse:collapse;width:100%;background:#fff}}td,th{{border:1px solid #ddd;padding:.5rem;text-align:right}}
button,input,textarea{{font-family:inherit;padding:.4rem}}button{{cursor:pointer}}
pre{{white-space:pre-wrap;word-break:break-word;background:#f4f4f4;padding:.7rem}}
small{{color:#666}}
</style>
<h2>{e(title)}</h2>{NAV}{body}</html>"""


def table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def link(href: str, label: str) -> str:
    return f'<a href="{e(href)}">{e(label)}</a>'
