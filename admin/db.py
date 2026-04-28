"""Доступ к SQLite-базе. Те же таблицы, что использует bot.py.

Модуль читает DB_PATH из окружения (как и сам бот) и делает запросы напрямую,
без зависимости от bot.py — чтобы админка могла стартовать без импорта aiogram.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from typing import Iterable, Optional


DB_PATH = Path(os.getenv("DB_PATH", "/var/lib/lacuna-bot/data.db"))
if not DB_PATH.parent.exists():
    DB_PATH = Path("data.db")


# Должно совпадать со списком в bot.py. Дублируем, чтобы избегать импорта aiogram.
SERVICES: dict[str, dict] = {
    "classic":  {"title": "Классический маникюр",   "price": 1200, "duration": 60,  "emoji": "🤍"},
    "gel":      {"title": "Маникюр + гель-лак",      "price": 2200, "duration": 120, "emoji": "💅"},
    "strong":   {"title": "Маникюр + укрепление",    "price": 2800, "duration": 120, "emoji": "✨"},
    "shape":    {"title": "Моделирование на формах", "price": 3400, "duration": 150, "emoji": "💎"},
    "pedicure": {"title": "Аппаратный педикюр",      "price": 2600, "duration": 90,  "emoji": "🦶"},
    "pedi_gel": {"title": "Педикюр + гель-лак",      "price": 3400, "duration": 120, "emoji": "🌸"},
}

WORK_OPEN = dtime(10, 0)
WORK_CLOSE = dtime(20, 0)
SLOT_MINUTES = 30


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def db_init() -> None:
    """Гарантирует наличие таблиц. Бот тоже их создаёт — здесь дубль на случай,
    если админка стартует первой."""
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                user_name    TEXT NOT NULL,
                user_phone   TEXT NOT NULL,
                service_key  TEXT NOT NULL,
                date         TEXT NOT NULL,
                time         TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                cancelled    INTEGER NOT NULL DEFAULT 0,
                reminded     INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS day_offs (
                date       TEXT PRIMARY KEY,
                reason     TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS time_blocks (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time   TEXT NOT NULL,
                reason     TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_time_blocks_date ON time_blocks(date)"
        )


# --- Бронирования -----------------------------------------------------------

def list_bookings_for_month(year: int, month: int) -> list[sqlite3.Row]:
    start = datetime(year, month, 1).date().isoformat()
    end_year, end_month = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime(end_year, end_month, 1).date().isoformat()
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM bookings WHERE date>=? AND date<? ORDER BY date,time",
            (start, end),
        ).fetchall())


def list_bookings_for_day(date_iso: str) -> list[sqlite3.Row]:
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM bookings WHERE date=? ORDER BY time", (date_iso,)
        ).fetchall())


def cancel_booking_admin(booking_id: int) -> bool:
    with db() as conn:
        cur = conn.execute(
            "UPDATE bookings SET cancelled=1 WHERE id=?", (booking_id,)
        )
        return cur.rowcount > 0


def insert_manual_booking(
    *, date_iso: str, time_hhmm: str, service_key: str,
    name: str, phone: str,
) -> int:
    """Админ добавляет запись от лица клиента. user_id=0 — маркер ручной записи."""
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO bookings(user_id,user_name,user_phone,service_key,date,time,created_at)
               VALUES (0,?,?,?,?,?,?)""",
            (name, phone, service_key, date_iso, time_hhmm,
             datetime.utcnow().isoformat()),
        )
        return cur.lastrowid


# --- Выходные дни -----------------------------------------------------------

def is_day_off(date_iso: str) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM day_offs WHERE date=?", (date_iso,)
        ).fetchone()
    return row is not None


def list_day_offs(year: int, month: int) -> set[str]:
    start = datetime(year, month, 1).date().isoformat()
    end_year, end_month = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime(end_year, end_month, 1).date().isoformat()
    with db() as conn:
        rows = conn.execute(
            "SELECT date FROM day_offs WHERE date>=? AND date<?", (start, end)
        ).fetchall()
    return {r["date"] for r in rows}


def set_day_off(date_iso: str, reason: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO day_offs(date,reason,created_at) VALUES (?,?,?)",
            (date_iso, reason, datetime.utcnow().isoformat()),
        )


def unset_day_off(date_iso: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM day_offs WHERE date=?", (date_iso,))


# --- Time-blocks ------------------------------------------------------------

def list_time_blocks(date_iso: str) -> list[sqlite3.Row]:
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM time_blocks WHERE date=? ORDER BY start_time",
            (date_iso,),
        ).fetchall())


def add_time_block(date_iso: str, start_hhmm: str, end_hhmm: str, reason: str = "") -> int:
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO time_blocks(date,start_time,end_time,reason,created_at)
               VALUES (?,?,?,?,?)""",
            (date_iso, start_hhmm, end_hhmm, reason, datetime.utcnow().isoformat()),
        )
        return cur.lastrowid


def delete_time_block(block_id: int) -> bool:
    with db() as conn:
        cur = conn.execute("DELETE FROM time_blocks WHERE id=?", (block_id,))
        return cur.rowcount > 0


# --- Логика занятости (для проверки админских действий) ---------------------

def slot_overlaps(date_iso: str, time_hhmm: str, duration_min: int) -> Optional[str]:
    """Возвращает строку-причину, если слот занят, иначе None.

    Используется при ручном создании записи: админу важно знать почему нельзя.
    """
    new_start = datetime.fromisoformat(f"{date_iso}T{time_hhmm}:00")
    new_end = new_start + timedelta(minutes=duration_min)

    if is_day_off(date_iso):
        return "день помечен как выходной"

    # time_blocks
    base = datetime.fromisoformat(date_iso).date()
    for r in list_time_blocks(date_iso):
        bh, bm = (int(x) for x in r["start_time"].split(":"))
        eh, em = (int(x) for x in r["end_time"].split(":"))
        b_start = datetime.combine(base, dtime(bh, bm))
        b_end = datetime.combine(base, dtime(eh, em))
        if b_start < new_end and new_start < b_end:
            return f"пересекает блок {r['start_time']}–{r['end_time']}"

    # other bookings
    for r in list_bookings_for_day(date_iso):
        if r["cancelled"]:
            continue
        s = SERVICES.get(r["service_key"])
        if not s:
            continue
        es = datetime.fromisoformat(f"{r['date']}T{r['time']}:00")
        ee = es + timedelta(minutes=s["duration"])
        if es < new_end and new_start < ee:
            return f"пересекает запись клиента {r['user_name']} в {r['time']}"

    return None


def day_timeline(date_iso: str) -> list[dict]:
    """Возвращает разметку дня по 30-минутным слотам с тэгами:
    free / booked / blocked / off / closed (вне рабочих часов).
    """
    base = datetime.fromisoformat(date_iso).date()
    if is_day_off(date_iso):
        return [{"time": "—", "status": "off", "label": "Выходной", "data": None}]

    bookings = [r for r in list_bookings_for_day(date_iso) if not r["cancelled"]]
    blocks = list_time_blocks(date_iso)
    timeline = []
    cur = datetime.combine(base, WORK_OPEN)
    end = datetime.combine(base, WORK_CLOSE)

    while cur < end:
        slot_label = cur.strftime("%H:%M")
        nxt = cur + timedelta(minutes=SLOT_MINUTES)
        item = {"time": slot_label, "status": "free", "label": "Свободно", "data": None}

        # bookings (use service duration)
        for b in bookings:
            s = SERVICES.get(b["service_key"], {"duration": 60, "title": b["service_key"]})
            bs = datetime.combine(base, dtime(*(int(x) for x in b["time"].split(":"))))
            be = bs + timedelta(minutes=s["duration"])
            if bs <= cur < be:
                item = {
                    "time": slot_label,
                    "status": "booked",
                    "label": f"{s.get('title')} · {b['user_name']}",
                    "data": dict(b),
                }
                break

        if item["status"] == "free":
            for blk in blocks:
                bs = datetime.combine(base, dtime(*(int(x) for x in blk["start_time"].split(":"))))
                be = datetime.combine(base, dtime(*(int(x) for x in blk["end_time"].split(":"))))
                if bs <= cur < be:
                    item = {
                        "time": slot_label,
                        "status": "blocked",
                        "label": f"Блок: {blk['reason'] or '—'}",
                        "data": {"id": blk["id"], "start_time": blk["start_time"], "end_time": blk["end_time"]},
                    }
                    break

        timeline.append(item)
        cur = nxt

    return timeline
