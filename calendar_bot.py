"""
Простой календарь-бот для Telegram-группы.

Работает без мини-приложения и без хостинга: календарь показывается
прямо в чате на inline-кнопках. Запуск на своём компьютере:

    pip install aiogram
    echo ТОКЕН > token.txt
    python calendar_bot.py

Настройки ниже можно поменять прямо в этом файле.
"""
import asyncio
import html
import os
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ---------- настройки (можно менять) ----------

TOKEN = os.getenv("BOT_TOKEN", "")
if not TOKEN and Path("token.txt").exists():
    TOKEN = Path("token.txt").read_text(encoding="utf-8").strip()

ALLOWED_TOPIC_ID: int | None = None  # ID темы форума, чтобы бот работал только в ней
ADMIN_IDS: set[int] = set()  # Telegram ID дополнительных редакторов через запятую: {123, 456}
DB_PATH = os.getenv("DB_PATH", "calendar.db")

# ---------- справочники ----------

COLORS = {
    "red": ("🔴", "Мероприятие"),
    "orange": ("🟠", "Встреча"),
    "yellow": ("🟡", "Напоминание"),
    "green": ("🟢", "Дедлайн"),
    "blue": ("🔵", "Событие"),
    "purple": ("🟣", "Важное"),
}

MONTHS = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]
MONTHS_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]
DOW = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

if not TOKEN:
    raise SystemExit("Нет токена: создайте файл token.txt и вставьте в него токен от @BotFather")

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


class WaitingText(StatesGroup):
    waiting = State()


# ---------- база ----------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                chat_id    INTEGER NOT NULL,
                date       TEXT    NOT NULL,
                color      TEXT    NOT NULL DEFAULT 'red',
                text       TEXT    NOT NULL DEFAULT '',
                updated_by INTEGER,
                updated_at TEXT,
                PRIMARY KEY (chat_id, date)
            )
            """
        )


def get_event(chat_id: int, d: str) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(
            "SELECT color, text FROM events WHERE chat_id = ? AND date = ?", (chat_id, d)
        ).fetchone()


def set_event(chat_id: int, d: str, color: str, text: str, user_id: int) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO events (chat_id, date, color, text, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, date)
            DO UPDATE SET color = excluded.color, text = excluded.text,
                          updated_by = excluded.updated_by, updated_at = excluded.updated_at
            """,
            (chat_id, d, color, text, user_id, date.today().isoformat()),
        )


def delete_event(chat_id: int, d: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM events WHERE chat_id = ? AND date = ?", (chat_id, d))


def month_marks(chat_id: int, year: int, month: int) -> dict[int, str]:
    prefix = f"{year:04d}-{month:02d}-"
    with db() as conn:
        rows = conn.execute(
            "SELECT date, color FROM events WHERE chat_id = ? AND date LIKE ?",
            (chat_id, prefix + "%"),
        ).fetchall()
    return {int(r["date"][8:10]): r["color"] for r in rows}


# ---------- права ----------

_editor_cache: dict[tuple[int, int], tuple[bool, float]] = {}


def clear_editor_cache() -> None:
    _editor_cache.clear()


async def is_editor(chat_id: int, user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    cached = _editor_cache.get((chat_id, user_id))
    if cached and time.time() - cached[1] < 300:
        return cached[0]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        result = member.status in ("administrator", "creator")
    except (TelegramBadRequest, TelegramForbiddenError):
        result = False
    _editor_cache[(chat_id, user_id)] = (result, time.time())
    return result


def topic_ok(message: Message) -> bool:
    if ALLOWED_TOPIC_ID is None:
        return True
    return message.message_thread_id == ALLOWED_TOPIC_ID


# ---------- календарь ----------

def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = year * 12 + month - 1 + delta
    return idx // 12, idx % 12 + 1


def parse_cb(data: str) -> tuple[str, list[int]]:
    parts = data.split(":")
    nums = [int(x) for x in parts[1:]]
    return parts[0], nums


def valid_date(year: int, month: int, day: int) -> bool:
    try:
        date(year, month, day)
        return True
    except ValueError:
        return False


def calendar_text(year: int, month: int) -> str:
    legend = " ".join(e for e, _ in COLORS.values())
    return (
        f"📅 <b>{MONTHS[month - 1]} {year}</b>\n"
        "Нажмите на день, чтобы посмотреть или добавить заметку.\n"
        f"<i>{legend}</i>"
    )


def calendar_kb(chat_id: int, year: int, month: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    prev_y, prev_m = shift_month(year, month, -1)
    next_y, next_m = shift_month(year, month, 1)
    b.row(
        InlineKeyboardButton(text="‹", callback_data=f"nav:{prev_y}:{prev_m}"),
        InlineKeyboardButton(text=f"{MONTHS[month - 1]} {year}", callback_data="noop"),
        InlineKeyboardButton(text="›", callback_data=f"nav:{next_y}:{next_m}"),
    )
    b.row(*[InlineKeyboardButton(text=d, callback_data="noop") for d in DOW])

    marks = month_marks(chat_id, year, month)
    first = date(year, month, 1)
    start = first - timedelta(days=first.weekday())
    today = date.today()
    row: list[InlineKeyboardButton] = []
    for i in range(42):
        d = start + timedelta(days=i)
        label = str(d.day)
        if d in (today,):
            label = f"[{label}]"
        color = marks.get(d.day) if (d.year == year and d.month == month) else None
        if color and color in COLORS:
            label = f"{label}{COLORS[color][0]}"
        row.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"day:{d.year}:{d.month}:{d.day}" if d.month == month else "noop",
            )
        )
        if len(row) == 7:
            b.row(*row)
            row = []
    return b.as_markup()


def day_text(chat_id: int, year: int, month: int, day: int) -> str:
    ev = get_event(chat_id, f"{year:04d}-{month:02d}-{day:02d}")
    emoji, label = COLORS[ev["color"]] if ev and ev["color"] in COLORS else ("", "")
    lines = [f"📅 <b>{day} {MONTHS_GEN[month - 1]} {year}</b>"]
    if ev:
        if ev["text"]:
            lines.append(f"📝 {html.escape(ev['text'])}")
        else:
            lines.append("📝 <i>Без описания</i>")
        if emoji:
            lines.append(f"{emoji} {label}")
    else:
        lines.append("<i>Заметок на этот день нет.</i>")
    return "\n".join(lines)


def day_kb(chat_id: int, year: int, month: int, day: int, editor: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if editor:
        ev = get_event(chat_id, f"{year:04d}-{month:02d}-{day:02d}")
        current = ev["color"] if ev else None
        b.row(
            *[
                InlineKeyboardButton(
                    text=("✔" if key == current else "") + emoji,
                    callback_data=f"col:{key}:{year}:{month}:{day}",
                )
                for key, (emoji, _) in COLORS.items()
            ]
        )
        b.row(
            InlineKeyboardButton(text="✏️ Текст", callback_data=f"txt:{year}:{month}:{day}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del:{year}:{month}:{day}"),
        )
    b.row(InlineKeyboardButton(text="↩️ К календарю", callback_data=f"nav:{year}:{month}"))
    return b.as_markup()


async def safe_edit(message: Message, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


# ---------- хендлеры ----------

@dp.message(CommandStart(), F.chat.type.in_({"group", "supergroup"}))
@dp.message(Command("calendar"), F.chat.type.in_({"group", "supergroup"}))
async def start_group(message: Message, state: FSMContext) -> None:
    if not topic_ok(message):
        return
    await state.clear()
    today = date.today()
    await message.answer(
        calendar_text(today.year, today.month),
        reply_markup=calendar_kb(message.chat.id, today.year, today.month),
    )


@dp.message(CommandStart())
async def start_private(message: Message) -> None:
    await message.answer(
        "Привет! Я календарь для групп.\n\n"
        "1. Добавьте меня в группу (лучше администратором).\n"
        "2. Отправьте в группе /start — появится календарь на кнопках.\n"
        "3. Администраторы группы могут выбирать день, ставить цвет и текст заметки,\n"
        "   остальные участники видят календарь и заметки."
    )


@dp.callback_query(F.data == "noop")
async def cb_noop(c: CallbackQuery) -> None:
    await c.answer()


@dp.callback_query(F.data.startswith("nav:"))
async def cb_nav(c: CallbackQuery) -> None:
    _, nums = parse_cb(c.data)
    year, month = nums
    if c.message is None or not isinstance(c.message, Message):
        await c.answer("Сообщение устарело, отправьте /start заново", show_alert=True)
        return
    if not valid_date(year, month, 1):
        await c.answer("Неверная дата", show_alert=True)
        return
    await safe_edit(c.message, calendar_text(year, month), calendar_kb(c.message.chat.id, year, month))
    await c.answer()


@dp.callback_query(F.data.startswith("day:"))
async def cb_day(c: CallbackQuery) -> None:
    _, nums = parse_cb(c.data)
    year, month, day = nums
    if c.message is None or not isinstance(c.message, Message) or not valid_date(year, month, day):
        await c.answer("Ошибка даты", show_alert=True)
        return
    chat_id = c.message.chat.id
    editor = await is_editor(chat_id, c.from_user.id)
    await safe_edit(c.message, day_text(chat_id, year, month, day), day_kb(chat_id, year, month, day, editor))
    await c.answer()


@dp.callback_query(F.data.startswith("col:"))
async def cb_color(c: CallbackQuery) -> None:
    key, year, month, day = parts[0], parts[1], parts[2], parts[3]
    if c.message is None or not isinstance(c.message, Message) or key not in COLORS or not valid_date(year, month, day):
        await c.answer("Ошибка", show_alert=True)
        return
    chat_id = c.message.chat.id
    if not await is_editor(chat_id, c.from_user.id):
        await c.answer("Только администраторы могут менять календарь", show_alert=True)
        return
    d = f"{year:04d}-{month:02d}-{day:02d}"
    ev = get_event(chat_id, d)
    set_event(chat_id, d, key, ev["text"] if ev else "", c.from_user.id)
    await safe_edit(c.message, day_text(chat_id, year, month, day), day_kb(chat_id, year, month, day, True))
    await c.answer(f"Цвет: {COLORS[key][1]}")


@dp.callback_query(F.data.startswith("del:"))
async def cb_delete(c: CallbackQuery) -> None:
    _, nums = parse_cb(c.data)
    year, month, day = nums
    if c.message is None or not isinstance(c.message, Message) or not valid_date(year, month, day):
        await c.answer("Ошибка", show_alert=True)
        return
    chat_id = c.message.chat.id
    if not await is_editor(chat_id, c.from_user.id):
        await c.answer("Только администраторы могут менять календарь", show_alert=True)
        return
    delete_event(chat_id, f"{year:04d}-{month:02d}-{day:02d}")
    year2, month2 = shift_month(year, month, 0)
    await safe_edit(c.message, calendar_text(year2, month2), calendar_kb(chat_id, year2, month2))
    await c.answer("Удалено")


@dp.callback_query(F.data.startswith("txt:"))
async def cb_text(c: CallbackQuery, state: FSMContext) -> None:
    _, nums = parse_cb(c.data)
    year, month, day = nums
    if c.message is None or not isinstance(c.message, Message) or not valid_date(year, month, day):
        await c.answer("Ошибка", show_alert=True)
        return
    chat_id = c.message.chat.id
    if not await is_editor(chat_id, c.from_user.id):
        await c.answer("Только администраторы могут менять календарь", show_alert=True)
        return
    await state.set_state(WaitingText.waiting)
    await state.update_data(d=f"{year:04d}-{month:02d}-{day:02d}", chat_id=chat_id)
    await c.message.answer(
        f"Отправьте текст заметки на {day} {MONTHS_GEN[month - 1]} одним сообщением "
        "(или /cancel чтобы отменить)."
    )
    await c.answer()


@dp.message(Command("cancel"), WaitingText.waiting)
async def cancel_text(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


@dp.message(F.text, WaitingText.waiting)
async def save_text(message: Message, state: FSMContext) -> None:
    if not topic_ok(message):
        return
    data = await state.get_data()
    if message.chat.id != data.get("chat_id"):
        return
    d = data["d"]
    y, m, dd = (int(x) for x in d.split("-"))
    ev = get_event(message.chat.id, d)
    set_event(message.chat.id, d, ev["color"] if ev else "red", message.text[:1000], message.from_user.id)
    await state.clear()
    await message.answer(f"✅ Сохранено для {dd} {MONTHS_GEN[m - 1]}.")


async def main() -> None:
    init_db()
    print("Бот запущен. Для остановки нажмите Ctrl+C.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Бот остановлен.")
