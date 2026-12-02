import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"].rstrip("/")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
ALLOWED_TOPIC_ID = int(os.environ["ALLOWED_TOPIC_ID"]) if os.environ.get("ALLOWED_TOPIC_ID") else None
DB_PATH = os.environ.get("DB_PATH", "calendar.db")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

COLORS = {"red", "orange", "yellow", "green", "blue", "purple"}


# ---------- database ----------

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
                color      TEXT    NOT NULL,
                text       TEXT    NOT NULL DEFAULT '',
                updated_by INTEGER,
                updated_at TEXT,
                PRIMARY KEY (chat_id, date)
            )
            """
        )


def list_events(chat_id: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT date, color, text FROM events WHERE chat_id = ? ORDER BY date",
            (chat_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_event(chat_id: int, date: str, color: str, text: str, user_id: int) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO events (chat_id, date, color, text, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, date)
            DO UPDATE SET color = excluded.color,
                          text = excluded.text,
                          updated_by = excluded.updated_by,
                          updated_at = excluded.updated_at
            """,
            (chat_id, date, color, text, user_id, datetime.now(timezone.utc).isoformat()),
        )


def delete_event(chat_id: int, date: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM events WHERE chat_id = ? AND date = ?", (chat_id, date))


# ---------- telegram webapp auth ----------

def parse_init_data(init_data: str) -> dict:
    pairs = [p.split("=", 1) for p in init_data.split("&")]
    parsed = {k: v for k, v in pairs if k != "hash"}
    received_hash = next((v for k, v in pairs if k == "hash"), None)
    if not received_hash:
        raise HTTPException(401, "Missing initData hash")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(401, "Invalid initData signature")
    if "auth_date" in parsed:
        try:
            auth_ts = int(parsed["auth_date"])
        except ValueError as exc:
            raise HTTPException(401, "Bad auth_date") from exc
        age = datetime.now(timezone.utc).timestamp() - auth_ts
        if age > 24 * 3600:
            raise HTTPException(401, "initData expired")
    try:
        user = json.loads(urllib.parse.unquote(parsed.get("user", "{}")))
    except json.JSONDecodeError as exc:
        raise HTTPException(401, "Bad initData user") from exc
    if not user.get("id"):
        raise HTTPException(401, "No user in initData")
    return user


async def is_editor(chat_id: int, user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        return False
    return member.status in ("administrator", "creator")


async def chat_exists(chat_id: int) -> bool:
    try:
        await bot.get_chat(chat_id)
        return True
    except (TelegramBadRequest, TelegramForbiddenError):
        return False


# ---------- bot handlers ----------

def webapp_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📅 Открыть календарь", web_app=WebAppInfo(url=f"{WEBAPP_URL}?chat_id={chat_id}"))]
        ]
    )


def topic_ok(message: Message) -> bool:
    if ALLOWED_TOPIC_ID is None:
        return True
    return message.message_thread_id == ALLOWED_TOPIC_ID


@dp.message(Command("start"), F.chat.type.in_({"group", "supergroup"}))
@dp.message(Command("calendar"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_start_group(message: Message) -> None:
    if not topic_ok(message):
        return
    await message.answer(
        "📅 <b>Календарь группы</b>\n"
        "Нажмите кнопку ниже, чтобы открыть календарь с заметками.\n"
        "Просматривать могут все, редактировать — администраторы.",
        reply_markup=webapp_keyboard(message.chat.id),
    )


@dp.message(Command("start"))
async def cmd_start_private(message: Message) -> None:
    await message.answer(
        "Добавьте меня в группу-форум и отправьте /start в нужной теме — "
        "там появится кнопка открытия календаря."
    )


# ---------- webapp api ----------

app_state = {"app": None}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    app_state["app"] = app
    polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    yield
    polling.cancel()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)


class EventIn(BaseModel):
    chat_id: int
    date: str
    color: str
    text: str = ""


@app.get("/api/state")
async def get_state(
    chat_id: int = Query(...),
    x_telegram_init_data: str = Header(default=""),
):
    user = parse_init_data(x_telegram_init_data)
    if not await chat_exists(chat_id):
        raise HTTPException(403, "Bot is not in this chat")
    can_edit = await is_editor(chat_id, user["id"])
    return {"can_edit": can_edit, "events": list_events(chat_id)}


@app.post("/api/event")
async def save_event(event: EventIn, x_telegram_init_data: str = Header(default="")):
    user = parse_init_data(x_telegram_init_data)
    if event.color not in COLORS:
        raise HTTPException(400, "Unknown color")
    try:
        datetime.strptime(event.date, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(400, "Bad date, expected YYYY-MM-DD") from exc
    if not await is_editor(event.chat_id, user["id"]):
        raise HTTPException(403, "Only group admins can edit the calendar")
    text = event.text.strip()[:1000]
    upsert_event(event.chat_id, event.date, event.color, text, user["id"])
    return {"ok": True}


@app.delete("/api/event")
async def remove_event(
    chat_id: int = Query(...),
    date: str = Query(...),
    x_telegram_init_data: str = Header(default=""),
):
    user = parse_init_data(x_telegram_init_data)
    if not await is_editor(chat_id, user["id"]):
        raise HTTPException(403, "Only group admins can edit the calendar")
    delete_event(chat_id, date)
    return {"ok": True}


@app.get("/api/health")
async def health():
    return {"ok": True}


app.mount("/", StaticFiles(directory=Path(__file__).parent / "webapp", html=True), name="webapp")
