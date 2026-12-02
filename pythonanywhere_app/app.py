"""
Календарь-бот для Telegram (webhook-версия для PythonAnywhere).

Файлы рядом с app.py:
  config.py  - вы создаёте: TOKEN = "токен", DOMAIN = "имя.pythonanywhere.com"
  secret.txt - создаётся автоматически
  calendar.db - база заметок (создаётся автоматически)

После настройки выполните в Bash-консоли:  python setup_webhook.py
"""
import html
import os
import secrets
import sqlite3
import time
from datetime import date, timedelta

import requests
from flask import Flask, abort, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from config import DOMAIN, TOKEN
except ImportError:
    TOKEN = os.environ.get("BOT_TOKEN", "")
    DOMAIN = os.environ.get("DOMAIN", "")

SECRET_FILE = os.path.join(BASE_DIR, "secret.txt")
if os.path.exists(SECRET_FILE):
    SECRET = open(SECRET_FILE, encoding="utf-8").read().strip()
else:
    SECRET = secrets.token_hex(16)
    with open(SECRET_FILE, "w", encoding="utf-8") as f:
        f.write(SECRET)

DB_PATH = os.path.join(BASE_DIR, "calendar.db")

COLORS = {
    "red": ("🔴", "Мероприятие"),
    "orange": ("🟠", "Встреча"),
    "yellow": ("🟡", "Напоминание"),
    "green": ("🟢", "Дедлайн"),
    "blue": ("🔵", "Событие"),
    "purple": ("🟣", "Важное"),
}
MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
          "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
DOW = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

app = Flask(__name__)


# ---------- telegram api ----------

def tg(method: str, **payload) -> dict:
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload, timeout=10)
        return r.json()
    except requests.RequestException as e:
        print("Telegram API error:", e)
        return {"ok": False, "description": str(e)}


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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending (
                chat_id    INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                date       TEXT    NOT NULL,
                created_at REAL    NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )


init_db()


def get_event(chat_id: int, d: str):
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


def month_marks(chat_id: int, year: int, month: int) -> dict:
    prefix = f"{year:04d}-{month:02d}-"
    with db() as conn:
        rows = conn.execute(
            "SELECT date, color FROM events WHERE chat_id = ? AND date LIKE ?",
            (chat_id, prefix + "%"),
        ).fetchall()
    return {int(r["date"][8:10]): r["color"] for r in rows}


def set_pending(chat_id: int, user_id: int, d: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO pending (chat_id, user_id, date, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (chat_id, user_id) DO UPDATE SET date = excluded.date, created_at = excluded.created_at",
            (chat_id, user_id, d, time.time()),
        )


def pop_pending(chat_id: int, user_id: int):
    with db() as conn:
        row = conn.execute(
            "SELECT date FROM pending WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        ).fetchone()
        if row:
            conn.execute("DELETE FROM pending WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
    return row["date"] if row else None


# ---------- права ----------

_editor_cache = {}


def is_editor(chat_id: int, user_id: int) -> bool:
    cached = _editor_cache.get((chat_id, user_id))
    if cached and time.time() - cached[1] < 300:
        return cached[0]
    resp = tg("getChatMember", chat_id=chat_id, user_id=user_id)
    result = False
    if resp.get("ok"):
        status = resp.get("result", {}).get("status", "")
        result = status in ("administrator", "creator")
    _editor_cache[(chat_id, user_id)] = (result, time.time())
    return result


ALLOWED_TOPIC_ID = None  # ID темы форума, если хотите ограничить бота одной темой


def topic_ok(msg: dict) -> bool:
    if ALLOWED_TOPIC_ID is None:
        return True
    return msg.get("message_thread_id") == ALLOWED_TOPIC_ID


# ---------- календарь ----------

def shift_month(year: int, month: int, delta: int):
    idx = year * 12 + month - 1 + delta
    return idx // 12, idx % 12 + 1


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


def cal_kb(chat_id: int, year: int, month: int) -> dict:
    prev_y, prev_m = shift_month(year, month, -1)
    next_y, next_m = shift_month(year, month, 1)
    rows = [
        [
            {"text": "‹", "callback_data": f"nav:{prev_y}:{prev_m}"},
            {"text": f"{MONTHS[month - 1]} {year}", "callback_data": "noop"},
            {"text": "›", "callback_data": f"nav:{next_y}:{next_m}"},
        ],
        [{"text": d, "callback_data": "noop"} for d in DOW],
    ]
    marks = month_marks(chat_id, year, month)
    first = date(year, month, 1)
    start = first - timedelta(days=first.weekday())
    today = date.today()
    row = []
    for i in range(42):
        d = start + timedelta(days=i)
        label = str(d.day)
        if d == today:
            label = f"[{label}]"
        in_month = d.year == year and d.month == month
        color = marks.get(d.day) if in_month else None
        if color and color in COLORS:
            label = f"{label}{COLORS[color][0]}"
        row.append({
            "text": label,
            "callback_data": f"day:{d.year}:{d.month}:{d.day}" if in_month else "noop",
        })
        if len(row) == 7:
            rows.append(row)
            row = []
    return {"inline_keyboard": rows}


def day_text(chat_id: int, year: int, month: int, day: int) -> str:
    ev = get_event(chat_id, f"{year:04d}-{month:02d}-{day:02d}")
    emoji, label = COLORS.get(ev["color"], ("", "")) if ev else ("", "")
    lines = [f"📅 <b>{day} {MONTHS_GEN[month - 1]} {year}</b>"]
    if ev:
        lines.append(f"📝 {html.escape(ev['text'])}" if ev["text"] else "📝 <i>Без описания</i>")
        if emoji:
            lines.append(f"{emoji} {label}")
    else:
        lines.append("<i>Заметок на этот день нет.</i>")
    return "\n".join(lines)


def day_kb(chat_id: int, year: int, month: int, day: int, editor: bool) -> dict:
    rows = []
    if editor:
        ev = get_event(chat_id, f"{year:04d}-{month:02d}-{day:02d}")
        current = ev["color"] if ev else None
        rows.append([
            {"text": ("✔" if key == current else "") + emoji,
             "callback_data": f"col:{key}:{year}:{month}:{day}"}
            for key, (emoji, _) in COLORS.items()
        ])
        rows.append([
            {"text": "✏️ Текст", "callback_data": f"txt:{year}:{month}:{day}"},
            {"text": "🗑 Удалить", "callback_data": f"del:{year}:{month}:{day}"},
        ])
    rows.append([{"text": "↩️ К календарю", "callback_data": f"nav:{year}:{month}"}])
    return {"inline_keyboard": rows}


# ---------- обработка обновлений ----------

def send_calendar(chat_id: int, thread_id=None, year: int = None, month: int = None) -> None:
    today = date.today()
    year = year or today.year
    month = month or today.month
    payload = {
        "chat_id": chat_id,
        "text": calendar_text(year, month),
        "reply_markup": cal_kb(chat_id, year, month),
    }
    if thread_id:
        payload["message_thread_id"] = thread_id
    tg("sendMessage", **payload)


def edit_calendar(msg: dict, year: int, month: int) -> None:
    tg("editMessageText",
       chat_id=msg["chat"]["id"], message_id=msg["message_id"],
       text=calendar_text(year, month), reply_markup=cal_kb(msg["chat"]["id"], year, month))


def edit_day(msg: dict, year: int, month: int, day: int, editor: bool) -> None:
    tg("editMessageText",
       chat_id=msg["chat"]["id"], message_id=msg["message_id"],
       text=day_text(msg["chat"]["id"], year, month, day),
       reply_markup=day_kb(msg["chat"]["id"], year, month, day, editor))


def handle_callback(cq: dict) -> None:
    msg = cq.get("message")
    if not msg or "chat" not in msg:
        tg("answerCallbackQuery", callback_query_id=cq["id"],
           text="Сообщение устарело, отправьте /start заново", show_alert=True)
        return
    chat_id = msg["chat"]["id"]
    user_id = cq["from"]["id"]
    parts = cq["data"].split(":")

    def ok(text: str = "") -> None:
        if text:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        else:
            tg("answerCallbackQuery", callback_query_id=cq["id"])

    if parts[0] == "noop":
        ok()
        return
    if parts[0] == "nav" and len(parts) == 3:
        y, m = int(parts[1]), int(parts[2])
        if valid_date(y, m, 1):
            edit_calendar(msg, y, m)
        ok()
        return
    if parts[0] == "day" and len(parts) == 4:
        y, m, dd = (int(x) for x in parts[1:])
        if valid_date(y, m, dd):
            edit_day(msg, y, m, dd, is_editor(chat_id, user_id))
        ok()
        return
    if parts[0] == "col" and len(parts) == 5:
        key, y, m, dd = parts[1], int(parts[2]), int(parts[3]), int(parts[4])
        if key not in COLORS or not valid_date(y, m, dd):
            ok("Ошибка")
            return
        if not is_editor(chat_id, user_id):
            ok("Только администраторы могут менять календарь")
            return
        d = f"{y:04d}-{m:02d}-{dd:02d}"
        ev = get_event(chat_id, d)
        set_event(chat_id, d, key, ev["text"] if ev else "", user_id)
        edit_day(msg, y, m, dd, True)
        ok(f"Цвет: {COLORS[key][1]}")
        return
    if parts[0] == "del" and len(parts) == 4:
        y, m, dd = (int(x) for x in parts[1:])
        if not valid_date(y, m, dd):
            ok("Ошибка")
            return
        if not is_editor(chat_id, user_id):
            ok("Только администраторы могут менять календарь")
            return
        delete_event(chat_id, f"{y:04d}-{m:02d}-{dd:02d}")
        edit_calendar(msg, y, m)
        ok("Удалено")
        return
    if parts[0] == "txt" and len(parts) == 4:
        y, m, dd = (int(x) for x in parts[1:])
        if not valid_date(y, m, dd):
            ok("Ошибка")
            return
        if not is_editor(chat_id, user_id):
            ok("Только администраторы могут менять календарь")
            return
        set_pending(chat_id, user_id, f"{y:04d}-{m:02d}-{dd:02d}")
        payload = {
            "chat_id": chat_id,
            "text": f"Отправьте текст заметки на {dd} {MONTHS_GEN[m - 1]} одним сообщением "
                    "(или /cancel чтобы отменить).",
        }
        if msg.get("message_thread_id"):
            payload["message_thread_id"] = msg["message_thread_id"]
        tg("sendMessage", **payload)
        ok()
        return
    ok()


def handle_message(msg: dict) -> None:
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    text = msg.get("text", "").strip()
    if not chat_id or not text:
        return
    user_id = msg.get("from", {}).get("id", 0)
    private = chat["type"] == "private"

    if text.startswith("/start") or text.startswith("/calendar"):
        if private:
            tg("sendMessage", chat_id=chat_id, text=(
                "Привет! Я календарь для групп.\n\n"
                "1. Добавьте меня в группу (лучше администратором).\n"
                "2. Отправьте в группе /start — появится календарь на кнопках.\n"
                "3. Администраторы группы могут выбирать день, ставить цвет и текст заметки,\n"
                "   остальные участники видят календарь и заметки."
            ))
        else:
            if topic_ok(msg):
                send_calendar(chat_id, msg.get("message_thread_id"))
        return

    if text.startswith("/cancel"):
        if pop_pending(chat_id, user_id):
            tg("sendMessage", chat_id=chat_id, text="Отменено.", reply_to_message_id=msg["message_id"])
        return

    d = pop_pending(chat_id, user_id)
    if d and not private:
        y, m, dd = (int(x) for x in d.split("-"))
        ev = get_event(chat_id, d)
        set_event(chat_id, d, ev["color"] if ev else "red", text[:1000], user_id)
        tg("sendMessage", chat_id=chat_id, text=f"✅ Сохранено для {dd} {MONTHS_GEN[m - 1]}.",
           reply_to_message_id=msg["message_id"])


def process_update(data: dict) -> None:
    if "callback_query" in data:
        handle_callback(data["callback_query"])
    elif "message" in data:
        handle_message(data["message"])


# ---------- flask ----------

@app.route("/webhook/<secret>", methods=["POST"])
def webhook(secret: str):
    if secret != SECRET:
        abort(403)
    data = request.get_json(force=True, silent=True)
    if data:
        try:
            process_update(data)
        except Exception as e:
            print("Update processing error:", e)
    return "ok"


@app.route("/webhook/<secret>", methods=["GET"])
def webhook_get(secret: str):
    abort(405)


@app.route("/")
def index():
    return "Calendar bot is running ✅", 200
