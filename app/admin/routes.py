"""Manager-only web panel: review, edits, versions, categories, datasets."""
from __future__ import annotations

import json
import mimetypes
import uuid
from html import escape as esc
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ai import get_embedder
from ..audio.storage import get_storage
from ..config import Settings
from ..dataset.builder import build_dataset
from ..db import get_db
from ..knowledge.service import (
    create_category, find_similar, list_categories, relate, review_experience, update_experience,
)
from ..models import (
    AuditLog, Category, DatasetRun, Experience, ExperienceStatus, MediaFile,
    RelationKind, Role, Transcript, User,
)
from ..security import hash_password, is_manager, make_session, read_session, verify_password
from .ui import link, page, table

router = APIRouter(prefix="/admin")
COOKIE = "ivan_admin"


def current_manager(request: Request, db: Session = Depends(get_db)) -> User:
    uid = read_session(request.cookies.get(COOKIE))
    user = db.get(User, uid) if uid else None
    if user is None or not is_manager(db, user.id):
        raise HTTPException(status_code=401, detail="manager login required")
    return user


@router.get("/login", response_class=HTMLResponse)
def login_form() -> str:
    return page("ورود مدیر", """<div class='card'><form method='post' action='/admin/login'>
    <label>گذرواژه: <input type='password' name='password' required></label>
    <button type='submit'>ورود</button></form></div>""")


@router.post("/login")
def login(password: str = Form(...), db: Session = Depends(get_db)) -> Response:
    settings = Settings()
    if not settings.admin_password_hash or not settings.admin_session_secret:
        raise HTTPException(status_code=503, detail="admin credentials not configured")
    if not verify_password(password, settings.admin_password_hash):
        raise HTTPException(status_code=401, detail="wrong password")
    # Single-user panel: the session is bound to the first manager account.
    manager = db.execute(select(User).where(User.role == Role.manager)).scalars().first()
    if manager is None:
        raise HTTPException(status_code=503, detail="no manager user in database")
    response = RedirectResponse("/admin", status_code=303)
    response.set_cookie(COOKIE, make_session(manager.id), httponly=True, samesite="lax")
    return response


@router.post("/logout")
def logout() -> Response:
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie(COOKIE)
    return response


@router.get("", response_class=HTMLResponse)
def dashboard(db: Session = Depends(get_db), _: User = Depends(current_manager)) -> str:
    counts = {s.value: db.scalar(select(func.count()).select_from(Experience).where(Experience.status == s))
              for s in ExperienceStatus}
    rows = [[esc(k), str(v)] for k, v in counts.items()]
    return page("داشبورد", "<div class='card'>" + table(["وضعیت", "تعداد"], rows) + "</div>")


@router.get("/experiences", response_class=HTMLResponse)
def experiences(q: str = "", status: str = "", db: Session = Depends(get_db),
                _: User = Depends(current_manager)) -> str:
    query = select(Experience)
    if q:
        query = query.where(Experience.title.ilike(f"%{q}%") | Experience.summary.ilike(f"%{q}%"))
    if status:
        try:
            query = query.where(Experience.status == ExperienceStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail="unknown status") from None
    rows = []
    for exp in db.execute(query.order_by(Experience.created_at.desc()).limit(100)).scalars():
        rows.append([
            link(f"/admin/experiences/{exp.id}", exp.title),
            exp.status.value,
            str(exp.version),
            exp.created_at.strftime("%Y-%m-%d %H:%M"),
        ])
    return page("تجربیات", "<div class='card'><form method='get'>"
                "<input name='q' placeholder='جستجو' value='" + esc(q) + "'>"
                "<button>جستجو</button></form></div><div class='card'>" +
                table(["عنوان", "وضعیت", "نسخه", "تاریخ"], rows) + "</div>")


@router.get("/experiences/{exp_id}", response_class=HTMLResponse)
def experience_detail(exp_id: uuid.UUID, db: Session = Depends(get_db),
                      _: User = Depends(current_manager)) -> str:
    exp = db.get(Experience, exp_id)
    if exp is None:
        raise HTTPException(status_code=404)
    transcript = db.execute(
        select(Transcript).where(Transcript.media_id == exp.media_id)
    ).scalar_one_or_none() if exp.media_id else None
    audio = ""
    if exp.media_id:
        media = db.get(MediaFile, exp.media_id)
        audio = (f"<audio controls src='/admin/audio/{media.storage_key if media else ''}'></audio>"
                 f"<pre>خام: {esc(transcript.raw_text if transcript else '')}</pre>"
                 f"<pre>اصلاحشده: {esc(transcript.corrected_text if transcript else '')}</pre>")
    history = db.execute(
        select(AuditLog).where(AuditLog.entity_type == "experience",
                               AuditLog.entity_id == str(exp.id))
        .order_by(AuditLog.created_at.desc())
    ).scalars().all()
    similar = ""
    try:
        hits = find_similar(db, exp, get_embedder())
        similar = "<ul>" + "".join(f"<li>{link(f'/admin/experiences/{e.id}', e.title)} — {score:.3f}</li>"
                                     for e, score in hits) + "</ul>"
    except Exception as exc:
        similar = f"<small>شباهت در دسترس نیست: {esc(str(exc))}</small>"
    return page(exp.title, f"""
    <div class='card'><b>وضعیت:</b> {exp.status.value} · <b>نسخه:</b> {exp.version}
    <p>{esc(exp.summary)}</p><pre>{esc(json.dumps(exp.structured, ensure_ascii=False, indent=2))}</pre>
    {audio}</div>
    <div class='card'><form method='post' action='/admin/experiences/{exp.id}/edit'>
    عنوان: <input name='title' value='{esc(exp.title)}'><br>
    خلاصه: <textarea name='summary' rows='4'>{esc(exp.summary)}</textarea><br>
    نکات کلیدی (هر خط یک نکته): <textarea name='key_points' rows='4'>
{esc(chr(10).join(exp.key_points or []))}</textarea><br>
    <button>ذخیره ویرایش</button></form></div>
    <div class='card'><form method='post' action='/admin/experiences/{exp.id}/review'>
    یادداشت: <input name='note'><button name='decision' value='approve'>تأیید</button>
    <button name='decision' value='reject'>رد</button></form></div>
    <div class='card'><form method='post' action='/admin/relations'>
    مرتبط با شناسه: <input name='b_id' required>
    <select name='kind'><option value='similar'>مشابه</option>
    <option value='contradicts'>متناقض</option><option value='related'>مرتبط</option></select>
    <input type='hidden' name='a_id' value='{exp.id}'><button>ثبت رابطه</button></form>
    <b>پیشنهاد شباهت:</b>{similar}</div>
    <div class='card'><b>تاریخچه:</b><ul>""" + "".join(
        f"<li>{esc(a.action)} — {a.created_at.strftime('%Y-%m-%d %H:%M')}</li>" for a in history
    ) + "</ul></div>")


@router.post("/experiences/{exp_id}/review")
def review(exp_id: uuid.UUID, decision: str = Form(...), note: str = Form(""),
           db: Session = Depends(get_db), manager: User = Depends(current_manager)) -> Response:
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=400)
    exp = db.get(Experience, exp_id)
    if exp is None:
        raise HTTPException(status_code=404)
    review_experience(db, exp, manager.id, approve=decision == "approve",
                      llm=get_embedder(), note=note)
    return RedirectResponse(f"/admin/experiences/{exp_id}", status_code=303)


@router.post("/experiences/{exp_id}/edit")
def edit(exp_id: uuid.UUID, title: str = Form(...), summary: str = Form(""),
         key_points: str = Form(""), db: Session = Depends(get_db),
         manager: User = Depends(current_manager)) -> Response:
    exp = db.get(Experience, exp_id)
    if exp is None:
        raise HTTPException(status_code=404)
    update_experience(db, exp, {
        "title": title, "summary": summary,
        "key_points": [line.strip() for line in key_points.splitlines() if line.strip()],
    }, manager.id, "ویرایش توسط مدیر")
    return RedirectResponse(f"/admin/experiences/{exp_id}", status_code=303)


@router.get("/categories", response_class=HTMLResponse)
def categories(db: Session = Depends(get_db), _: User = Depends(current_manager)) -> str:
    rows = [[esc(c.name), c.parent_id or "—", "فعال" if c.active else "غیرفعال"]
            for c in list_categories(db)]
    return page("دستهها", "<div class='card'>" + table(["نام", "والد", "وضعیت"], rows) + "</div>"
                "<div class='card'><form method='post'><input name='name' placeholder='دسته جدید'>"
                "<button>افزودن</button></form></div>")


@router.post("/categories")
def add_category(name: str = Form(...), db: Session = Depends(get_db),
                 manager: User = Depends(current_manager)) -> Response:
    create_category(db, name.strip(), actor_id=manager.id)
    return RedirectResponse("/admin/categories", status_code=303)


@router.get("/experts", response_class=HTMLResponse)
def experts(db: Session = Depends(get_db), _: User = Depends(current_manager)) -> str:
    rows = []
    for user in db.execute(select(User).order_by(User.created_at.desc()).limit(200)).scalars():
        rows.append([esc(user.bale_user_id), esc(user.full_name or "—"), user.role.value,
                     "<form method='post' action='/admin/experts/" + str(user.id) + "/role'>"
                     "<select name='role'>" + "".join(
                         f"<option value='{r.value}' {'selected' if r == user.role else ''}>{r.value}</option>"
                         for r in Role) + "</select><button>تغییر</button></form>"])
    return page("کارشناسان", table(["شناسه بله", "نام", "نقش", "تغییر نقش"], rows))


@router.post("/experts/{user_id}/role")
def change_role(user_id: uuid.UUID, role: str = Form(...), db: Session = Depends(get_db),
                _: User = Depends(current_manager)) -> Response:
    user = db.get(User, user_id)
    if user is None or role not in {r.value for r in Role}:
        raise HTTPException(status_code=404)
    user.role = Role(role)
    db.commit()
    return RedirectResponse("/admin/experts", status_code=303)


@router.post("/relations")
def add_relation(a_id: uuid.UUID = Form(...), b_id: uuid.UUID = Form(...),
                 kind: str = Form(...), db: Session = Depends(get_db),
                 manager: User = Depends(current_manager)) -> Response:
    if kind not in {k.value for k in RelationKind}:
        raise HTTPException(status_code=400)
    relate(db, a_id, b_id, RelationKind(kind), manager.id)
    return RedirectResponse(f"/admin/experiences/{a_id}", status_code=303)


DATASET_FILES = (
    "knowledge.jsonl", "train.jsonl", "validation.jsonl", "test.jsonl",
    "train.chat.jsonl", "validation.chat.jsonl", "test.chat.jsonl",
    "dataset_metadata.json", "dataset_quality_report.json", "dataset_sources.jsonl",
)


@router.get("/datasets", response_class=HTMLResponse)
def datasets(db: Session = Depends(get_db), _: User = Depends(current_manager)) -> str:
    rows = []
    for r in db.execute(select(DatasetRun).order_by(DatasetRun.created_at.desc())).scalars():
        files = " · ".join(link(f"/admin/datasets/{r.id}/{name}", name) for name in DATASET_FILES)
        rows.append([str(r.id), r.status, str(r.counts), files])
    return page("دیتاستها", table(["شناسه", "وضعیت", "آمار", "فایلها"], rows) +
                "<div class='card'><form method='post'><button>ساخت دیتاست جدید</button></form></div>")


@router.post("/datasets")
def create_dataset(db: Session = Depends(get_db), manager: User = Depends(current_manager)) -> Response:
    run = build_dataset(db, created_by=manager.id)
    return RedirectResponse("/admin/datasets", status_code=303)


@router.get("/datasets/{run_id}/{name}")
def download_dataset(run_id: uuid.UUID, name: str, db: Session = Depends(get_db),
                     _: User = Depends(current_manager)) -> Response:
    if name not in DATASET_FILES:
        raise HTTPException(status_code=404)
    run = db.get(DatasetRun, run_id)
    if run is None or not run.artifact_path:
        raise HTTPException(status_code=404)
    path = Path(run.artifact_path) / name
    if not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(path, filename=f"{run_id}-{name}")


@router.get("/audio/{key:path}")
def audio(key: str, _: User = Depends(current_manager)) -> Response:
    if ".." in key or key.startswith("/"):
        raise HTTPException(status_code=400)
    data = get_storage().get(key)
    media_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
    return Response(content=data, media_type=media_type)
