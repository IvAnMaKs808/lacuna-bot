"""LACUNA Studio — FastAPI админ-панель.

Запускать: uvicorn admin.app:app --host 127.0.0.1 --port 8001

Переменные окружения:
  ADMIN_PASSWORD — пароль для входа (обязательно)
  SESSION_SECRET — секрет для подписи cookies (рекомендуется)
  DB_PATH        — путь к SQLite-файлу (общий с ботом)
"""
from __future__ import annotations

import calendar as cal
import logging
import os
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import db as adb

logging.basicConfig(level=logging.INFO, format="%(asctime)s · %(levelname)s · %(name)s · %(message)s")
log = logging.getLogger("lacuna.admin")

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    log.warning("ADMIN_PASSWORD is not set — admin panel will refuse all logins")
SESSION_SECRET = os.environ.get("SESSION_SECRET") or secrets.token_urlsafe(32)

BASE_DIR = Path(__file__).parent

app = FastAPI(title="LACUNA Admin", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, session_cookie="lacuna_admin")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
WEEKDAYS_FULL = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
MONTHS_GENITIVE = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]
MONTHS_NOMINATIVE = [
    "", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]

templates.env.globals["weekdays_short"] = WEEKDAYS_SHORT
templates.env.globals["months_nominative"] = MONTHS_NOMINATIVE
templates.env.globals["services"] = adb.SERVICES
templates.env.globals["today_date"] = lambda: date.today()


def fmt_date_human(d: date | str) -> str:
    if isinstance(d, str):
        d = datetime.fromisoformat(d).date()
    return f"{d.day} {MONTHS_GENITIVE[d.month]} {d.year}, {WEEKDAYS_FULL[d.weekday()].lower()}"


templates.env.filters["human_date"] = fmt_date_human


# --- Аутентификация --------------------------------------------------------

def is_authenticated(request: Request) -> bool:
    return bool(request.session.get("authed"))


def require_auth(request: Request):
    if not is_authenticated(request):
        raise HTTPException(status_code=303, headers={"Location": "/login"})


@app.on_event("startup")
async def on_startup():
    adb.db_init()
    log.info("Admin panel ready, DB=%s", adb.DB_PATH)


# --- Routes ----------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if not is_authenticated(request):
        return RedirectResponse("/login", status_code=303)
    today = date.today()
    return RedirectResponse(f"/calendar/{today.year}/{today.month}", status_code=303)


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, error: Optional[str] = None):
    if is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.post("/login")
async def login_submit(request: Request, password: str = Form(...)):
    if not ADMIN_PASSWORD or not secrets.compare_digest(password, ADMIN_PASSWORD):
        return RedirectResponse("/login?error=1", status_code=303)
    request.session["authed"] = True
    log.info("Admin logged in")
    return RedirectResponse("/", status_code=303)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --- Календарь -------------------------------------------------------------

@app.get("/calendar/{year}/{month}", response_class=HTMLResponse)
async def view_calendar(request: Request, year: int, month: int):
    if not is_authenticated(request):
        return RedirectResponse("/login", status_code=303)

    if not (1 <= month <= 12):
        raise HTTPException(status_code=400, detail="month out of range")

    today = date.today()

    # Build month grid (weeks starting Monday)
    cal.setfirstweekday(cal.MONDAY)
    month_weeks = cal.monthcalendar(year, month)

    bookings = adb.list_bookings_for_month(year, month)
    bookings_by_day: dict[str, list] = {}
    for b in bookings:
        if b["cancelled"]:
            continue
        bookings_by_day.setdefault(b["date"], []).append(b)

    offs = adb.list_day_offs(year, month)

    days_data = []
    for week in month_weeks:
        week_data = []
        for day in week:
            if day == 0:
                week_data.append(None)
                continue
            d = date(year, month, day)
            iso = d.isoformat()
            day_bookings = bookings_by_day.get(iso, [])
            week_data.append({
                "day": day,
                "iso": iso,
                "is_today": d == today,
                "is_past": d < today,
                "is_off": iso in offs,
                "is_sunday": d.weekday() == 6,
                "n_bookings": len(day_bookings),
            })
        days_data.append(week_data)

    # Prev/next month
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)

    return templates.TemplateResponse(request, "calendar.html", {
        "year": year,
        "month": month,
        "weeks": days_data,
        "prev_year": prev_year, "prev_month": prev_month,
        "next_year": next_year, "next_month": next_month,
        "title_label": f"{MONTHS_NOMINATIVE[month]} {year}",
    })


# --- День ------------------------------------------------------------------

@app.get("/day/{date_iso}", response_class=HTMLResponse)
async def view_day(request: Request, date_iso: str):
    if not is_authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        d = datetime.fromisoformat(date_iso).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad date")

    timeline = adb.day_timeline(date_iso)
    bookings = [r for r in adb.list_bookings_for_day(date_iso) if not r["cancelled"]]
    cancelled = [r for r in adb.list_bookings_for_day(date_iso) if r["cancelled"]]
    blocks = adb.list_time_blocks(date_iso)
    is_off = adb.is_day_off(date_iso)

    return templates.TemplateResponse(request, "day.html", {
        "date_iso": date_iso,
        "date": d,
        "human_date": fmt_date_human(d),
        "is_off": is_off,
        "is_sunday": d.weekday() == 6,
        "timeline": timeline,
        "bookings": [dict(r) for r in bookings],
        "cancelled": [dict(r) for r in cancelled],
        "blocks": [dict(r) for r in blocks],
        "back_year": d.year, "back_month": d.month,
    })


# --- Действия --------------------------------------------------------------

@app.post("/day/{date_iso}/toggle-off")
async def toggle_day_off(request: Request, date_iso: str, reason: str = Form("")):
    require_auth(request)
    if adb.is_day_off(date_iso):
        adb.unset_day_off(date_iso)
        log.info("Day %s -> WORK", date_iso)
    else:
        adb.set_day_off(date_iso, reason)
        log.info("Day %s -> OFF (reason=%s)", date_iso, reason)
    return RedirectResponse(f"/day/{date_iso}", status_code=303)


@app.post("/day/{date_iso}/block")
async def add_block(
    request: Request, date_iso: str,
    start_time: str = Form(...), end_time: str = Form(...),
    reason: str = Form(""),
):
    require_auth(request)
    # Validate
    try:
        sh, sm = (int(x) for x in start_time.split(":"))
        eh, em = (int(x) for x in end_time.split(":"))
        if (eh, em) <= (sh, sm):
            raise ValueError("end before start")
    except Exception:
        raise HTTPException(status_code=400, detail="неверное время")
    adb.add_time_block(date_iso, f"{sh:02d}:{sm:02d}", f"{eh:02d}:{em:02d}", reason)
    return RedirectResponse(f"/day/{date_iso}", status_code=303)


@app.post("/block/{block_id}/delete")
async def del_block(request: Request, block_id: int, date_iso: str = Form(...)):
    require_auth(request)
    adb.delete_time_block(block_id)
    return RedirectResponse(f"/day/{date_iso}", status_code=303)


@app.post("/booking/{booking_id}/cancel")
async def cancel_booking(request: Request, booking_id: int, date_iso: str = Form(...)):
    require_auth(request)
    adb.cancel_booking_admin(booking_id)
    return RedirectResponse(f"/day/{date_iso}", status_code=303)


@app.post("/day/{date_iso}/manual")
async def add_manual(
    request: Request, date_iso: str,
    time: str = Form(...),
    service_key: str = Form(...),
    name: str = Form(...),
    phone: str = Form(...),
):
    require_auth(request)
    if service_key not in adb.SERVICES:
        raise HTTPException(status_code=400, detail="нет такой услуги")
    # Normalize time
    try:
        h, m = (int(x) for x in time.split(":"))
        time = f"{h:02d}:{m:02d}"
    except Exception:
        raise HTTPException(status_code=400, detail="неверное время")
    duration = adb.SERVICES[service_key]["duration"]
    why = adb.slot_overlaps(date_iso, time, duration)
    if why:
        raise HTTPException(status_code=409, detail=f"слот занят: {why}")
    adb.insert_manual_booking(
        date_iso=date_iso, time_hhmm=time, service_key=service_key,
        name=name.strip(), phone=phone.strip(),
    )
    return RedirectResponse(f"/day/{date_iso}", status_code=303)


# --- Health (для мониторинга) ---------------------------------------------

@app.get("/healthz")
async def health():
    return {"ok": True}
