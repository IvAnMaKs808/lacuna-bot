"""
LACUNA Studio — бот записи к мастеру маникюра.

Демо-проект для портфолио https://makstheonly.ru/portfolio/3

Что делает:
  1. Главное меню: записаться · мои записи · услуги · адрес/часы
  2. Воронка записи: услуга → день → время → имя → телефон → подтверждение
  3. Уведомление админу о новой заявке (TG-чат владельца)
  4. Напоминание клиенту за 24 часа до визита
  5. Команды /start, /отменить, /admin <secret>

Особенности под LACUNA:
  — один мастер (Анна Соколова), шаг «выбор мастера» отсутствует
  — 6 услуг с разной длительностью (от 60 до 150 минут)
  — рабочие часы Пн–Сб 10:00–20:00, Вс по предзаписи
  — слоты автоматически адаптируются под длительность услуги

Хранение: SQLite в файле data.db (на Fly.io — на персистентном volume).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# -----------------------------------------------------------------------------
# Конфигурация
# -----------------------------------------------------------------------------

# Read at runtime, not at import — so the module can be imported during builds.
def _bot_token() -> str:
    tok = os.getenv("BOT_TOKEN") or os.getenv("LACUNA_BOT_TOKEN")
    if not tok:
        raise RuntimeError("BOT_TOKEN is not set")
    return tok

ADMIN_SECRET = os.getenv("ADMIN_SECRET", "lacuna-admin-2026")
DB_PATH = Path(os.getenv("DB_PATH", "/data/app.db"))
if not DB_PATH.parent.exists():
    # Fallback for local runs without /data mounted.
    DB_PATH = Path("data.db")

SALON = {
    "name": "LACUNA Studio",
    "master": "Анна Соколова",
    "address": "Рязань, Соборная 18 — кабинет 4",
    "phone": "+7 (920) 555-22-08",
    "site": "makstheonly.ru/portfolio/3",
    "hours": "Пн–Сб · 10:00–20:00, Вс — по предзаписи",
}

# Услуги: ключ → название, цена, длительность в минутах, эмодзи
SERVICES: dict[str, dict] = {
    "classic":    {"title": "Классический маникюр",       "price": 1200, "duration": 60,  "emoji": "🤍"},
    "gel":        {"title": "Маникюр + гель-лак",          "price": 2200, "duration": 120, "emoji": "💅"},
    "strong":     {"title": "Маникюр + укрепление",        "price": 2800, "duration": 120, "emoji": "✨"},
    "shape":      {"title": "Моделирование на формах",     "price": 3400, "duration": 150, "emoji": "💎"},
    "pedicure":   {"title": "Аппаратный педикюр",          "price": 2600, "duration": 90,  "emoji": "🦶"},
    "pedi_gel":   {"title": "Педикюр + гель-лак",          "price": 3400, "duration": 120, "emoji": "🌸"},
}

# Рабочие часы (открытие, закрытие)
WORK_OPEN = dtime(10, 0)
WORK_CLOSE = dtime(20, 0)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s · %(levelname)s · %(name)s · %(message)s",
)
log = logging.getLogger("lacuna")


# -----------------------------------------------------------------------------
# SQLite — мини-ORM
# -----------------------------------------------------------------------------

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
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                user_name    TEXT NOT NULL,
                user_phone   TEXT NOT NULL,
                service_key  TEXT NOT NULL,
                date         TEXT NOT NULL,    -- ISO YYYY-MM-DD
                time         TEXT NOT NULL,    -- HH:MM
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
        # Дни, в которые мастер не работает (отпуск, личное)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS day_offs (
                date       TEXT PRIMARY KEY,    -- YYYY-MM-DD
                reason     TEXT,
                created_at TEXT NOT NULL
            )
        """)
        # Заблокированные промежутки внутри рабочего дня (обед, личное)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS time_blocks (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL,       -- YYYY-MM-DD
                start_time TEXT NOT NULL,       -- HH:MM
                end_time   TEXT NOT NULL,       -- HH:MM
                reason     TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_time_blocks_date ON time_blocks(date)"
        )


def day_is_off(date_iso: str) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM day_offs WHERE date=?", (date_iso,)
        ).fetchone()
    return row is not None


def time_blocked(date_iso: str, time_hhmm: str, duration_min: int) -> bool:
    """Проверяет, пересекается ли слот с time_blocks на эту дату."""
    new_start = datetime.fromisoformat(f"{date_iso}T{time_hhmm}:00")
    new_end = new_start + timedelta(minutes=duration_min)
    with db() as conn:
        rows = conn.execute(
            "SELECT start_time, end_time FROM time_blocks WHERE date=?",
            (date_iso,),
        ).fetchall()
    base = datetime.fromisoformat(date_iso).date()
    for r in rows:
        bh, bm = (int(x) for x in r["start_time"].split(":"))
        eh, em = (int(x) for x in r["end_time"].split(":"))
        b_start = datetime.combine(base, dtime(bh, bm))
        b_end = datetime.combine(base, dtime(eh, em))
        if b_start < new_end and new_start < b_end:
            return True
    return False


def get_setting(key: str) -> Optional[str]:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def get_admin_chat_id() -> Optional[int]:
    v = get_setting("admin_chat_id")
    return int(v) if v else None


@dataclass
class BookingPreview:
    service_key: str
    date: str
    time: str
    user_name: str
    user_phone: str

    def render(self) -> str:
        s = SERVICES[self.service_key]
        return (
            f"<b>{s['emoji']} {s['title']}</b>  ·  {s['price']} ₽  ·  {s['duration']} мин\n"
            f"📅 {self.date}, в {self.time}\n"
            f"👤 {self.user_name}\n"
            f"📞 {self.user_phone}\n"
            f"📍 {SALON['address']}"
        )


def insert_booking(b: BookingPreview, user_id: int) -> int:
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO bookings(user_id,user_name,user_phone,service_key,date,time,created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (user_id, b.user_name, b.user_phone, b.service_key,
             b.date, b.time, datetime.utcnow().isoformat()),
        )
        return cur.lastrowid


def list_user_bookings(user_id: int):
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM bookings WHERE user_id=? AND cancelled=0 "
            "ORDER BY date, time", (user_id,)
        ).fetchall())


def cancel_booking(booking_id: int, user_id: int) -> bool:
    with db() as conn:
        cur = conn.execute(
            "UPDATE bookings SET cancelled=1 WHERE id=? AND user_id=?",
            (booking_id, user_id),
        )
        return cur.rowcount > 0


def slot_taken(date_iso: str, time_hhmm: str, duration_min: int) -> bool:
    """Слот занят, если: (1) день — выходной, (2) пересекает существующую запись,
    (3) пересекает админский time_block.
    """
    if day_is_off(date_iso):
        return True
    if time_blocked(date_iso, time_hhmm, duration_min):
        return True
    new_start = datetime.fromisoformat(f"{date_iso}T{time_hhmm}:00")
    new_end = new_start + timedelta(minutes=duration_min)
    with db() as conn:
        rows = conn.execute(
            "SELECT service_key,date,time FROM bookings WHERE date=? AND cancelled=0",
            (date_iso,),
        ).fetchall()
    for r in rows:
        s = SERVICES.get(r["service_key"])
        if not s:
            continue
        existing_start = datetime.fromisoformat(f"{r['date']}T{r['time']}:00")
        existing_end = existing_start + timedelta(minutes=s["duration"])
        if existing_start < new_end and new_start < existing_end:
            return True
    return False


# -----------------------------------------------------------------------------
# FSM состояния
# -----------------------------------------------------------------------------

class BookFlow(StatesGroup):
    service = State()
    date = State()
    time = State()
    name = State()
    phone = State()
    confirm = State()


# -----------------------------------------------------------------------------
# Клавиатуры
# -----------------------------------------------------------------------------

def kb_main() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💅 Записаться",          callback_data="book")],
        [InlineKeyboardButton(text="📋 Мои записи",          callback_data="my")],
        [InlineKeyboardButton(text="✨ Услуги и цены",       callback_data="prices")],
        [InlineKeyboardButton(text="📍 Адрес и часы работы",  callback_data="contacts")],
    ])


def kb_services() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"{s['emoji']} {s['title']} · {s['price']} ₽",
            callback_data=f"svc:{key}",
        )]
        for key, s in SERVICES.items()
    ]
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_dates() -> InlineKeyboardMarkup:
    today = datetime.now().date()
    weekdays = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    rows, current = [], []
    # Берём окно из 14 дней, чтобы при отпуске мастера не упереться в пустоту
    for i in range(14):
        d = today + timedelta(days=i)
        if d.weekday() == 6:
            continue
        if day_is_off(d.isoformat()):
            continue
        label = f"{d.day:02d}.{d.month:02d} ({weekdays[d.weekday()]})"
        current.append(InlineKeyboardButton(text=label, callback_data=f"date:{d.isoformat()}"))
        if len(current) == 3:
            rows.append(current)
            current = []
        if len(rows) >= 4:
            break
    if current:
        rows.append(current)
    if not rows:
        rows.append([InlineKeyboardButton(text="✗ Ближайших окон нет", callback_data="home")])
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="book")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_times(date_iso: str, service_key: str) -> InlineKeyboardMarkup:
    """Сетка окон — каждые 30 мин, с учётом длительности и занятости."""
    s = SERVICES[service_key]
    duration = s["duration"]
    rows, current = [], []
    # Начинаем с открытия, последний слот должен закрыться до закрытия салона
    cursor = datetime.combine(datetime.fromisoformat(date_iso).date(), WORK_OPEN)
    end_of_day = datetime.combine(datetime.fromisoformat(date_iso).date(), WORK_CLOSE)
    while cursor + timedelta(minutes=duration) <= end_of_day:
        time_label = cursor.strftime("%H:%M")
        if not slot_taken(date_iso, time_label, duration):
            current.append(InlineKeyboardButton(
                text=time_label,
                callback_data=f"time:{time_label}",
            ))
            if len(current) == 4:
                rows.append(current)
                current = []
        cursor += timedelta(minutes=30)
    if current:
        rows.append(current)
    if not rows:
        rows.append([InlineKeyboardButton(text="✗ свободных окон нет", callback_data="dates_back")])
    rows.append([InlineKeyboardButton(text="← Другая дата", callback_data="dates_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить запись", callback_data="confirm")],
        [InlineKeyboardButton(text="✗ Отменить",           callback_data="home")],
    ])


# -----------------------------------------------------------------------------
# Хендлеры
# -----------------------------------------------------------------------------

router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    name = message.from_user.first_name if message.from_user else "клиент"
    log.info("New /start from %s (%s) chat_id=%s",
             message.from_user.id if message.from_user else "?",
             message.from_user.username if message.from_user else "?",
             message.chat.id)
    await message.answer(
        f"Здравствуйте, <b>{name}</b>!\n\n"
        f"Это бот записи в <b>{SALON['name']}</b> — камерная студия маникюра в Рязани. "
        f"Один мастер — {SALON['master']}, один клиент в час. "
        f"Запись займёт ~30 секунд.\n\n"
        "Что нужно?",
        reply_markup=kb_main(),
    )


@router.callback_query(F.data == "home")
async def cb_home(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.message.edit_text("Главное меню:", reply_markup=kb_main())
    await cb.answer()


@router.callback_query(F.data == "prices")
async def cb_prices(cb: CallbackQuery) -> None:
    lines = [f"<b>{SALON['name']} · услуги и цены</b>\n"]
    for s in SERVICES.values():
        lines.append(f"{s['emoji']} {s['title']} — <b>{s['price']} ₽</b>  · {s['duration']} мин")
    lines.append(f"\n<i>Все цены — за услугу под ключ, включая снятие предыдущего покрытия и базовый дизайн.</i>")
    await cb.message.edit_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💅 Записаться",  callback_data="book")],
            [InlineKeyboardButton(text="← Главное меню", callback_data="home")],
        ]),
    )
    await cb.answer()


@router.callback_query(F.data == "contacts")
async def cb_contacts(cb: CallbackQuery) -> None:
    await cb.message.edit_text(
        f"<b>{SALON['name']}</b>\n"
        f"Мастер — {SALON['master']}\n\n"
        f"📍 {SALON['address']}\n"
        f"🕒 {SALON['hours']}\n"
        f"📞 {SALON['phone']}\n"
        f"🌐 {SALON['site']}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💅 Записаться",  callback_data="book")],
            [InlineKeyboardButton(text="← Главное меню", callback_data="home")],
        ]),
    )
    await cb.answer()


@router.callback_query(F.data == "my")
async def cb_my(cb: CallbackQuery) -> None:
    rows = list_user_bookings(cb.from_user.id)
    if not rows:
        text = "У вас пока нет активных записей."
    else:
        parts = ["<b>Ваши записи:</b>"]
        for r in rows:
            s = SERVICES.get(r["service_key"], {"emoji":"·", "title": r["service_key"]})
            parts.append(
                f"\n#{r['id']}  ·  {s['emoji']} {s['title']}\n"
                f"📅 {r['date']} в {r['time']}\n"
                f"<i>Чтобы отменить — /отменить {r['id']}</i>"
            )
        text = "\n".join(parts)
    await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💅 Записаться ещё", callback_data="book")],
        [InlineKeyboardButton(text="← Главное меню",   callback_data="home")],
    ]))
    await cb.answer()


# -- Воронка записи -----------------------------------------------------------

@router.callback_query(F.data == "book")
async def cb_book(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BookFlow.service)
    await cb.message.edit_text(
        "Выберите услугу:",
        reply_markup=kb_services(),
    )
    await cb.answer()


@router.callback_query(BookFlow.service, F.data.startswith("svc:"))
async def cb_pick_service(cb: CallbackQuery, state: FSMContext) -> None:
    key = cb.data.split(":", 1)[1]
    if key not in SERVICES:
        await cb.answer("Услуга не найдена", show_alert=True)
        return
    await state.update_data(service_key=key)
    await state.set_state(BookFlow.date)
    s = SERVICES[key]
    await cb.message.edit_text(
        f"Выбрано: <b>{s['emoji']} {s['title']}</b>  ·  {s['price']} ₽  ·  {s['duration']} мин\n\n"
        "Когда удобно прийти? (ближайшие 7 дней, кроме воскресенья)",
        reply_markup=kb_dates(),
    )
    await cb.answer()


@router.callback_query(F.data == "dates_back")
async def cb_dates_back(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BookFlow.date)
    await cb.message.edit_text(
        "Когда удобно прийти?",
        reply_markup=kb_dates(),
    )
    await cb.answer()


@router.callback_query(BookFlow.date, F.data.startswith("date:"))
async def cb_pick_date(cb: CallbackQuery, state: FSMContext) -> None:
    iso = cb.data.split(":", 1)[1]
    data = await state.get_data()
    service_key = data["service_key"]
    await state.update_data(date=iso)
    await state.set_state(BookFlow.time)
    s = SERVICES[service_key]
    await cb.message.edit_text(
        f"Свободные окна на <b>{iso}</b> (длительность: {s['duration']} мин):",
        reply_markup=kb_times(iso, service_key),
    )
    await cb.answer()


@router.callback_query(BookFlow.time, F.data.startswith("time:"))
async def cb_pick_time(cb: CallbackQuery, state: FSMContext) -> None:
    t = cb.data[len("time:"):]
    await state.update_data(time=t)
    await state.set_state(BookFlow.name)
    await cb.message.edit_text(
        f"Окно <b>{t}</b> зарезервировано на 5 минут.\n\n"
        "Как к вам обращаться? (имя в чат):"
    )
    await cb.answer()


@router.message(BookFlow.name)
async def msg_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Имя коротковато. Попробуйте ещё раз:")
        return
    await state.update_data(user_name=name)
    await state.set_state(BookFlow.phone)
    await message.answer(
        "Спасибо. Теперь телефон, чтобы мастер подтвердила запись:\n"
        "<i>(формат: +7 9XX XXX XX XX или просто цифры)</i>"
    )


@router.message(BookFlow.phone)
async def msg_phone(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    digits = "".join(c for c in raw if c.isdigit())
    if len(digits) < 10:
        await message.answer("Кажется, телефон неполный. Нужно минимум 10 цифр.")
        return
    await state.update_data(user_phone=raw)
    data = await state.get_data()
    preview = BookingPreview(
        service_key=data["service_key"],
        date=data["date"],
        time=data["time"],
        user_name=data["user_name"],
        user_phone=raw,
    )
    await state.set_state(BookFlow.confirm)
    await message.answer(
        "Проверьте данные:\n\n" + preview.render(),
        reply_markup=kb_confirm(),
    )


@router.callback_query(BookFlow.confirm, F.data == "confirm")
async def cb_confirm(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    preview = BookingPreview(
        service_key=data["service_key"],
        date=data["date"],
        time=data["time"],
        user_name=data["user_name"],
        user_phone=data["user_phone"],
    )

    # Финальная проверка занятости (страхуемся от гонок)
    s = SERVICES[preview.service_key]
    if slot_taken(preview.date, preview.time, s["duration"]):
        await cb.message.edit_text(
            "К сожалению, пока вы заполняли форму, это окно уже заняли. "
            "Пожалуйста, выберите другое время.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💅 Выбрать другое время", callback_data="book")],
                [InlineKeyboardButton(text="← Главное меню",          callback_data="home")],
            ]),
        )
        await state.clear()
        await cb.answer("Окно занято", show_alert=True)
        return

    booking_id = insert_booking(preview, user_id=cb.from_user.id)
    log.info("New booking #%s by user %s", booking_id, cb.from_user.id)

    await cb.message.edit_text(
        f"✅ <b>Запись #{booking_id} подтверждена!</b>\n\n"
        + preview.render()
        + f"\n\nЗа сутки до визита бот напомнит. "
        f"Если планы изменятся — /отменить {booking_id}.",
    )

    admin = get_admin_chat_id()
    if admin:
        try:
            user_link = (f"@{cb.from_user.username}"
                         if cb.from_user.username
                         else f"id{cb.from_user.id}")
            await bot.send_message(
                admin,
                f"🆕 <b>Новая заявка #{booking_id}</b>\n\n"
                + preview.render()
                + f"\n\nКлиент в Telegram: {user_link}",
            )
        except Exception as e:
            log.warning("Не удалось уведомить админа: %s", e)

    await state.clear()
    await cb.answer("Записал ✓")


# -- Команды отмены и админская регистрация ------------------------------------

@router.message(Command("отменить"))
async def cmd_cancel_ru(message: Message) -> None:
    await _handle_cancel(message)


@router.message(Command("cancel"))
async def cmd_cancel_en(message: Message) -> None:
    await _handle_cancel(message)


async def _handle_cancel(message: Message) -> None:
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        rows = list_user_bookings(message.from_user.id)
        if not rows:
            await message.answer("У вас нет активных записей.")
            return
        last_id = rows[-1]["id"]
        ok = cancel_booking(last_id, message.from_user.id)
        await message.answer(
            f"❌ Отменили запись #{last_id}." if ok else "Не нашёл запись."
        )
        return
    bid = int(parts[1])
    ok = cancel_booking(bid, message.from_user.id)
    await message.answer(
        f"❌ Отменили запись #{bid}." if ok else f"Запись #{bid} не найдена."
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message, bot: Bot) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or parts[1].strip() != ADMIN_SECRET:
        await message.answer("Не понял команду.")
        return
    set_setting("admin_chat_id", str(message.chat.id))
    await message.answer(
        f"✅ Вы зарегистрированы как администратор.\n"
        f"Все новые записи теперь будут приходить в этот чат.\n\n"
        f"Текущий chat_id: <code>{message.chat.id}</code>"
    )
    log.info("Admin chat_id set to %s by user %s", message.chat.id, message.from_user.id)


# -----------------------------------------------------------------------------
# Напоминания за 24 часа
# -----------------------------------------------------------------------------

async def send_reminders(bot: Bot) -> None:
    now = datetime.now()
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE cancelled=0 AND reminded=0"
        ).fetchall()
        for r in rows:
            try:
                visit = datetime.fromisoformat(f"{r['date']}T{r['time']}:00")
            except ValueError:
                continue
            delta = visit - now
            if timedelta(hours=23) < delta < timedelta(hours=25):
                s = SERVICES.get(r["service_key"], {})
                try:
                    await bot.send_message(
                        r["user_id"],
                        f"⏰ <b>Напоминание о завтрашнем визите</b>\n\n"
                        f"{s.get('emoji','·')} {s.get('title','—')}\n"
                        f"📅 {r['date']} в {r['time']}\n"
                        f"📍 {SALON['address']}\n\n"
                        f"Если планы изменятся — /отменить {r['id']}",
                    )
                    conn.execute("UPDATE bookings SET reminded=1 WHERE id=?", (r["id"],))
                except Exception as e:
                    log.warning("Не смог напомнить %s: %s", r["user_id"], e)


# -----------------------------------------------------------------------------
# Точка входа
# -----------------------------------------------------------------------------

async def main() -> None:
    db_init()
    bot = Bot(_bot_token(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
    scheduler.add_job(send_reminders, "interval", minutes=15, args=[bot])
    scheduler.start()

    log.info("LACUNA bot started. Polling…")
    me = await bot.get_me()
    log.info("Logged in as @%s (id=%s)", me.username, me.id)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
