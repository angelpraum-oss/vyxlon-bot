# -*- coding: utf-8 -*-
"""
VPN-бот для Telegram (aiogram 3.x).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    TelegramObject,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

# ============================================================
#                         НАСТРОЙКИ (ВШИТО)
# ============================================================
BOT_TOKEN = "8920709597:AAFmUbX1YlzzsWA-VT1vlMhG3sHIGIMZO3k"
ADMIN_IDS = {8472736648} # Твой ID со скриншота
SUPPORT_USERNAME = "Vyx1on"
CARD_NUMBER = "2202208016409667"
CARD_BANK = "Сбербанк"

VPN_LINK = "vless://d342d11e-d424-4583-b36e-524ab1f0afa4@vyxlon.varitlovislam02.workers.dev:443?encryption=none&security=tls&type=ws&host=vyxlon.varitlovislam02.workers.dev&path=%2F#Vyx1on"

PLANS: dict[str, dict[str, Any]] = {
    "7_days": {"title": "7 дней", "stars": 50, "rub": 100, "days": 7},
    "30_days": {"title": "30 дней", "stars": 150, "rub": 250, "days": 30},
}
TRIAL_DAYS = 7

DB_FILE = "vpn_bot.sqlite3"
PORT = int(os.getenv("PORT", "8080"))
KEEPALIVE = True 
REMIND_BEFORE_HOURS = 48

try:
    TZ = ZoneInfo("Europe/Moscow") if ZoneInfo else timezone.utc
except Exception:
    TZ = timezone.utc

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
)
log = logging.getLogger("vpn_bot")

# ============================================================
#                           БАЗА
# ============================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                  INTEGER PRIMARY KEY,
    name                TEXT    NOT NULL DEFAULT '',
    username            TEXT    NOT NULL DEFAULT '',
    sub_until           REAL    NOT NULL DEFAULT 0,
    trial_used          INTEGER NOT NULL DEFAULT 0,
    blocked             INTEGER NOT NULL DEFAULT 0,
    created_at          REAL    NOT NULL DEFAULT 0,
    remind_soon_for     REAL    NOT NULL DEFAULT 0,
    remind_expired_for  REAL    NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS channels (
    chat TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS payments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        INTEGER NOT NULL,
    method     TEXT    NOT NULL,
    plan       TEXT    NOT NULL DEFAULT '',
    amount     INTEGER NOT NULL,
    status     TEXT    NOT NULL,
    charge_id  TEXT UNIQUE,
    file_id    TEXT,
    file_type  TEXT,
    created_at REAL    NOT NULL,
    decided_at REAL,
    decided_by INTEGER
);
CREATE INDEX IF NOT EXISTS idx_payments_uid ON payments(uid, status);
"""

class Database:
    def __init__(self, path: str) -> None:
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def upsert_user(self, uid: int, name: str, username: Optional[str]) -> None:
        self.conn.execute(
            """INSERT INTO users(id, name, username, created_at) VALUES(?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name, username=excluded.username, blocked=0""",
            (uid, name, username or "", time.time()),
        )

    def user(self, uid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def is_premium(self, uid: int) -> bool:
        row = self.user(uid)
        return bool(row and row["sub_until"] > time.time())

    def extend(self, uid: int, days: float) -> float:
        self.conn.execute(
            "UPDATE users SET sub_until = MAX(?, sub_until) + ? WHERE id=?",
            (time.time(), days * 86400, uid),
        )
        return self.user(uid)["sub_until"]

    def revoke(self, uid: int) -> None:
        self.conn.execute("UPDATE users SET sub_until=? WHERE id=?", (time.time(), uid))

    def claim_trial(self, uid: int) -> bool:
        cur = self.conn.execute(
            "UPDATE users SET trial_used=1 WHERE id=? AND trial_used=0", (uid,)
        )
        return cur.rowcount == 1

    def set_blocked(self, uid: int) -> None:
        self.conn.execute("UPDATE users SET blocked=1 WHERE id=?", (uid,))

    def broadcast_ids(self) -> list[int]:
        rows = self.conn.execute("SELECT id FROM users WHERE blocked=0").fetchall()
        return [r["id"] for r in rows]

    def channels(self) -> list[str]:
        return [r["chat"] for r in self.conn.execute("SELECT chat FROM channels ORDER BY rowid")]

    def add_channel(self, chat: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO channels(chat) VALUES(?)", (chat,))

    def remove_channel(self, chat: str) -> None:
        self.conn.execute("DELETE FROM channels WHERE chat=?", (chat,))

    def add_stars_payment(self, uid: int, plan: str, amount: int, charge_id: str) -> bool:
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO payments(uid, method, plan, amount, status, charge_id, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (uid, "stars", plan, amount, "paid", charge_id, time.time()),
        )
        return cur.rowcount == 1

    def create_card_payment(self, uid: int, plan: str, amount: int, file_id: str, file_type: str) -> int:
        cur = self.conn.execute(
            """INSERT INTO payments(uid, method, plan, amount, status, file_id, file_type, created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (uid, "card", plan, amount, "pending", file_id, file_type, time.time()),
        )
        return int(cur.lastrowid)

    def payment(self, pid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()

    def pending_for(self, uid: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM payments WHERE uid=? AND status='pending'", (uid,)
        ).fetchone()[0]

    def decide(self, pid: int, status: str, admin_id: Optional[int]) -> bool:
        cur = self.conn.execute(
            """UPDATE payments SET status=?, decided_at=?, decided_by=?
               WHERE id=? AND status='pending'""",
            (status, time.time(), admin_id, pid),
        )
        return cur.rowcount == 1

    def spent(self, uid: int) -> tuple[int, int]:
        q = "SELECT COALESCE(SUM(amount),0) FROM payments WHERE uid=? AND method=? AND status=?"
        rub = self.conn.execute(q, (uid, "card", "approved")).fetchone()[0]
        stars = self.conn.execute(q, (uid, "stars", "paid")).fetchone()[0]
        return int(rub), int(stars)

    def due_soon(self) -> list[sqlite3.Row]:
        now = time.time()
        return self.conn.execute(
            """SELECT id, sub_until FROM users
               WHERE blocked=0 AND sub_until > ? AND sub_until <= ?
                 AND remind_soon_for != sub_until""",
            (now, now + REMIND_BEFORE_HOURS * 3600),
        ).fetchall()

    def due_expired(self) -> list[sqlite3.Row]:
        now = time.time()
        return self.conn.execute(
            """SELECT id, sub_until FROM users
               WHERE blocked=0 AND sub_until > ? AND sub_until <= ?
                 AND remind_expired_for != sub_until""",
            (now - 7 * 86400, now),
        ).fetchall()

    def mark_reminded(self, uid: int, column: str, sub_until: float) -> None:
        assert column in ("remind_soon_for", "remind_expired_for")
        self.conn.execute(f"UPDATE users SET {column}=? WHERE id=?", (sub_until, uid))

    def stats(self) -> dict[str, int]:
        now = time.time()
        def q(sql: str, *args: Any) -> int:
            return int(self.conn.execute(sql, args).fetchone()[0])

        return {
            "users": q("SELECT COUNT(*) FROM users"),
            "active": q("SELECT COUNT(*) FROM users WHERE sub_until > ?", now),
            "trials": q("SELECT COUNT(*) FROM users WHERE trial_used=1"),
            "new_24h": q("SELECT COUNT(*) FROM users WHERE created_at > ?", now - 86400),
            "pending": q("SELECT COUNT(*) FROM payments WHERE status='pending'"),
            "rub": q("SELECT COALESCE(SUM(amount),0) FROM payments WHERE method='card' AND status='approved'"),
            "stars": q("SELECT COALESCE(SUM(amount),0) FROM payments WHERE method='stars' AND status='paid'"),
        }

db = Database(DB_FILE)

# ============================================================
#                         УТИЛИТЫ
# ============================================================
def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

def fmt_dt(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")

def days_left(ts: float) -> int:
    return max(0, math.ceil((ts - time.time()) / 86400))

def get_vpn_link(uid: int) -> str:
    return VPN_LINK

def link_block(uid: int) -> str:
    link = html.escape(get_vpn_link(uid), quote=False)
    return (
        "🔗 <b>Твоя ссылка для подключения:</b>\n"
        f"<code>{link}</code>\n\n"
        "Нажми на ссылку — она скопируется. Затем импортируй её в приложение "
        "(см. «📖 Как подключиться»)."
    )

async def show(call: CallbackQuery, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    msg = call.message
    if isinstance(msg, Message):
        try:
            await msg.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return
    await call.bot.send_message(call.from_user.id, text, reply_markup=markup)

async def notify_admins(bot: Bot, text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except TelegramAPIError as e:
            log.warning("Не удалось написать админу %s: %s", admin_id, e)

async def missing_subscriptions(bot: Bot, uid: int) -> list[str]:
    missing: list[str] = []
    for ch in db.channels():
        try:
            m = await bot.get_chat_member(ch, uid)
        except TelegramAPIError as e:
            log.warning("Не могу проверить подписку на %s: %s", ch, e)
            continue
        left = m.status in ("left", "kicked") or (
            m.status == "restricted" and not getattr(m, "is_member", True)
        )
        if left:
            missing.append(ch)
    return missing

_bg_tasks: set[asyncio.Task] = set()
def spawn(coro: Awaitable[Any]) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)

# ============================================================
#                        КЛАВИАТУРЫ
# ============================================================
def one_button(text: str, data: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=text, callback_data=data)
    return kb.as_markup()

def kb_main(uid: int) -> InlineKeyboardMarkup:
    user = db.user(uid)
    kb = InlineKeyboardBuilder()
    if user and not user["trial_used"]:
        kb.button(text=f"🎁 Пробный период ({TRIAL_DAYS} дн.)", callback_data="trial")
    kb.button(text="💳 Купить VPN", callback_data="buy_menu")
    kb.button(text="👤 Профиль и ссылка", callback_data="profile")
    kb.button(text="📖 Как подключиться", callback_data="howto")
    kb.button(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")
    if is_admin(uid):
        kb.button(text="⚙️ Админ-панель", callback_data="admin")
    kb.adjust(1)
    return kb.as_markup()

def kb_plans() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for key, p in PLANS.items():
        kb.button(text=f"💎 {p['title']} — {p['rub']}₽ / {p['stars']}⭐", callback_data=f"plan:{key}")
    kb.button(text="🏠 Назад", callback_data="menu")
    kb.adjust(1)
    return kb.as_markup()

def kb_pay_method(key: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⭐ Звёздами (автоматически)", callback_data=f"stars:{key}")
    if CARD_NUMBER:
        kb.button(text="💳 Картой (проверка вручную)", callback_data=f"card:{key}")
    kb.button(text="⬅️ Назад", callback_data="buy_menu")
    kb.adjust(1)
    return kb.as_markup()

def kb_subscribe(channels: list[str]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i, ch in enumerate(channels, 1):
        kb.button(text=f"📢 Канал #{i}: {ch}", url=f"https://t.me/{ch.lstrip('@')}")
    kb.button(text="✅ Я подписался", callback_data="check_trial")
    kb.button(text="🏠 Назад", callback_data="menu")
    kb.adjust(1)
    return kb.as_markup()

def kb_admin() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Статистика", callback_data="adm_stats")
    kb.button(text="📣 Каналы", callback_data="adm_ch")
    kb.button(text="🎁 Выдать / отозвать VPN", callback_data="adm_grant")
    kb.button(text="📢 Рассылка", callback_data="adm_bc")
    kb.button(text="🏠 В меню", callback_data="menu")
    kb.adjust(1)
    return kb.as_markup()

def kb_admin_channels() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for ch in db.channels():
        kb.button(text=f"❌ Удалить {ch}", callback_data=f"delch:{ch}")
    kb.button(text="➕ Добавить канал", callback_data="adm_ch_add")
    kb.button(text="⬅️ Назад", callback_data="admin")
    kb.adjust(1)
    return kb.as_markup()

def kb_receipt(pid: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Одобрить и выдать VPN", callback_data=f"ok:{pid}")
    kb.button(text="❌ Отклонить", callback_data=f"no:{pid}")
    kb.adjust(1)
    return kb.as_markup()

# ============================================================
#                          FSM / РОУТЕРЫ
# ============================================================
class CardPayment(StatesGroup):
    waiting_receipt = State()

class Admin(StatesGroup):
    waiting_channel = State()
    waiting_grant = State()
    waiting_broadcast = State()

user_router = Router(name="user")
admin_router = Router(name="admin")
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

def plain_text(message: Message) -> bool:
    return bool(message.text) and not message.text.startswith("/")

def not_command(message: Message) -> bool:
    return not (message.text or "").startswith("/")

class UserMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        u = data.get("event_from_user")
        if u is not None and not u.is_bot:
            db.upsert_user(u.id, u.full_name, u.username)
        return await handler(event, data)

# ============================================================
#                    ПОЛЬЗОВАТЕЛЬСКИЕ ХЭНДЛЕРЫ
# ============================================================
HOWTO_TEXT = (
    "📖 <b>Как подключиться</b>\n\n"
    "1. Установи приложение: <b>Happ</b> (iOS / Android / ПК), "
    "<b>v2rayNG</b> (Android) или <b>Streisand</b> (iOS).\n"
    "2. В боте открой «👤 Профиль и ссылка» → «🔗 Получить ссылку» и скопируй её.\n"
    "3. В приложении нажми «+» → «Импорт из буфера обмена».\n"
    "4. Выбери добавленный профиль и включи соединение.\n\n"
    "Не получается? Напиши в поддержку — поможем."
)

@user_router.message(CommandStart())
@user_router.message(Command("menu"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    name = html.escape(message.from_user.first_name or "друг")
    await message.answer(
        f"👋 <b>Привет, {name}!</b>\n\n"
        "Это бот быстрого и безопасного VPN: обходит блокировки и скрывает твой IP.\n\n"
        "<i>Выбери действие ниже:</i>",
        reply_markup=kb_main(message.from_user.id),
    )

@user_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HOWTO_TEXT, reply_markup=one_button("🏠 В меню", "menu"))

@user_router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    await message.answer(f"Твой ID: <code>{message.from_user.id}</code>")

@user_router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if is_admin(message.from_user.id):
        await message.answer("⚙️ <b>Админ-панель</b>", reply_markup=kb_admin())

@user_router.callback_query(F.data == "menu")
async def cb_menu(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, "Главное меню:", kb_main(call.from_user.id))
    await call.answer()

@user_router.callback_query(F.data == "howto")
async def cb_howto(call: CallbackQuery) -> None:
    await show(call, HOWTO_TEXT, one_button("🏠 Назад", "menu"))
    await call.answer()

@user_router.callback_query(F.data == "profile")
async def cb_profile(call: CallbackQuery) -> None:
    uid = call.from_user.id
    row = db.user(uid)
    admin = is_admin(uid)
    active = db.is_premium(uid)

    if admin:
        status = "👑 Администратор"
    elif active:
        status = f"✅ Активен до {fmt_dt(row['sub_until'])} (осталось {days_left(row['sub_until'])} дн.)"
    else:
        status = "❌ Не активен"
    rub, stars = db.spent(uid)

    text = (
        "👤 <b>Твой профиль</b>\n\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📡 Подписка: {status}\n"
        f"💵 Потрачено: {rub} ₽ / {stars} ⭐\n"
        f"🎁 Пробный период: {'использован' if row['trial_used'] else 'доступен'}"
    )
    kb = InlineKeyboardBuilder()
    if active or admin:
        kb.button(text="🔗 Получить ссылку VPN", callback_data="get_link")
    kb.button(text="🔄 Продлить" if active else "💳 Купить VPN", callback_data="buy_menu")
    kb.button(text="🏠 Назад", callback_data="menu")
    kb.adjust(1)
    await show(call, text, kb.as_markup())
    await call.answer()

@user_router.callback_query(F.data == "get_link")
async def cb_get_link(call: CallbackQuery) -> None:
    uid = call.from_user.id
    if not (db.is_premium(uid) or is_admin(uid)):
        return await call.answer("У тебя нет активной подписки.", show_alert=True)
    if not get_vpn_link(uid):
        return await call.answer("Ссылка не настроена. Напиши в поддержку.", show_alert=True)
    await call.bot.send_message(uid, link_block(uid))
    await call.answer("Ссылка отправлена!")

@user_router.callback_query(F.data.in_({"trial", "check_trial"}))
async def cb_trial(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    row = db.user(uid)
    if row and row["trial_used"]:
        return await call.answer("Ты уже использовал пробный период.", show_alert=True)

    missing = await missing_subscriptions(bot, uid)
    if missing:
        if call.data == "check_trial":
            return await call.answer("Ты подписался не на все каналы!", show_alert=True)
        await show(
            call,
            f"🎁 <b>Чтобы получить пробный период на {TRIAL_DAYS} дн., подпишись на каналы:</b>\n\n"
            "После подписки нажми «Я подписался».",
            kb_subscribe(missing),
        )
        return await call.answer()

    if not db.claim_trial(uid):
        return await call.answer("Ты уже использовал пробный период.", show_alert=True)
    until = db.extend(uid, TRIAL_DAYS)
    await show(
        call,
        f"✅ <b>Пробный период активирован до {fmt_dt(until)}!</b>\n\n{link_block(uid)}",
        kb_main(uid),
    )
    await call.answer("Готово!")

@user_router.callback_query(F.data == "buy_menu")
async def cb_buy_menu(call: CallbackQuery) -> None:
    await show(call, "💎 <b>Выбери тариф:</b>", kb_plans())
    await call.answer()

@user_router.callback_query(F.data.startswith("plan:"))
async def cb_plan(call: CallbackQuery) -> None:
    key = call.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan:
        return await call.answer("Тариф не найден.", show_alert=True)
    await show(
        call,
        f"💳 <b>Тариф «{plan['title']}»</b>\n\n"
        f"Стоимость: <b>{plan['rub']} ₽</b> или <b>{plan['stars']} ⭐</b>\n\n"
        "Выбери способ оплаты:",
        kb_pay_method(key),
    )
    await call.answer()

@user_router.callback_query(F.data.startswith("stars:"))
async def cb_pay_stars(call: CallbackQuery, bot: Bot) -> None:
    key = call.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan:
        return await call.answer("Тариф не найден.", show_alert=True)
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"VPN на {plan['title']}",
        description="Безлимитный доступ к быстрому VPN.",
        payload=f"vpn:{key}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="VPN", amount=plan["stars"])],
    )
    await call.answer()

@user_router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery) -> None:
    ok = (
        q.currency == "XTR"
        and q.invoice_payload.startswith("vpn:")
        and q.invoice_payload[4:] in PLANS
    )
    await q.answer(ok=ok, error_message=None if ok else "Тариф недоступен. Попробуй ещё раз.")

@user_router.message(F.successful_payment)
async def on_success_payment(message: Message, bot: Bot) -> None:
    pay = message.successful_payment
    uid = message.from_user.id
    key = pay.invoice_payload.removeprefix("vpn:")
    plan = PLANS.get(key)
    if not plan:
        return await message.answer("Оплата получена, но тариф не распознан. Напиши в поддержку.")

    if not db.add_stars_payment(uid, key, pay.total_amount, pay.telegram_payment_charge_id):
        return
    until = db.extend(uid, plan["days"])
    await message.answer(
        f"✅ <b>Оплата Звёздами прошла успешно!</b>\n\n"
        f"VPN активен до {fmt_dt(until)}.\n\n{link_block(uid)}",
        reply_markup=kb_main(uid),
    )
    await notify_admins(
        bot, f"⭐ Оплата Stars: {pay.total_amount}⭐, тариф {plan['title']}, "
        f"{html.escape(message.from_user.full_name)} (<code>{uid}</code>)"
    )

@user_router.callback_query(F.data.startswith("card:"))
async def cb_pay_card(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan or not CARD_NUMBER:
        return await call.answer("Оплата картой недоступна.", show_alert=True)
    if db.pending_for(call.from_user.id) >= 1:
        return await call.answer(
            "У тебя уже есть чек на проверке. Дождись ответа или напиши в поддержку.",
            show_alert=True,
        )
    await state.set_state(CardPayment.waiting_receipt)
    await state.update_data(plan_key=key)
    await show(
        call,
        f"💳 <b>Оплата картой</b>\n\n"
        f"Тариф: <b>{plan['title']}</b>\n"
        f"К оплате: <b>{plan['rub']} ₽</b>\n\n"
        f"📌 <b>Карта ({html.escape(CARD_BANK)}):</b>\n<code>{html.escape(CARD_NUMBER)}</code>\n\n"
        "1. Переведи точную сумму на эту карту.\n"
        "2. Сделай скриншот чека.\n"
        "3. Отправь его сюда в чат (фото или PDF).\n\n"
        "<i>После проверки администратором бот выдаст доступ.</i>",
        one_button("Отмена", "menu"),
    )
    await call.answer()

@user_router.message(CardPayment.waiting_receipt, F.photo | F.document)
async def on_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    key = data.get("plan_key")
    plan = PLANS.get(key or "")
    if not plan:
        await state.clear()
        return await message.answer("Сессия устарела. Начни заново: /start")

    if message.photo:
        file_id, file_type = message.photo[-1].file_id, "photo"
    else:
        doc = message.document
        mime = doc.mime_type or ""
        if not (mime.startswith("image/") or mime == "application/pdf"):
            return await message.answer("Пришли чек картинкой или PDF-файлом.")
        file_id, file_type = doc.file_id, "document"

    if not ADMIN_IDS:
        await state.clear()
        return await message.answer("⚠️ Приём чеков не настроен. Напиши в поддержку.")

    user = message.from_user
    pid = db.create_card_payment(user.id, key, plan["rub"], file_id, file_type)
    await state.clear()

    uname = f"@{html.escape(user.username)}" if user.username else "—"
    caption = (
        f"💰 <b>Заявка #{pid} — оплата картой</b>\n\n"
        f"👤 {html.escape(user.full_name)} ({uname})\n"
        f"🆔 <code>{user.id}</code>\n"
        f"💎 Тариф: {plan['title']}\n"
        f"💵 Сумма: <b>{plan['rub']} ₽</b>\n\n"
        "<i>Сверь чек и нажми кнопку:</i>"
    )
    delivered = 0
    for admin_id in ADMIN_IDS:
        try:
            if file_type == "photo":
                await bot.send_photo(admin_id, file_id, caption=caption, reply_markup=kb_receipt(pid))
            else:
                await bot.send_document(admin_id, file_id, caption=caption, reply_markup=kb_receipt(pid))
            delivered += 1
        except TelegramAPIError as e:
            log.warning("Не удалось отправить чек админу %s: %s", admin_id, e)

    if not delivered:
        db.decide(pid, "failed", None)
        return await message.answer(
            "⚠️ Не удалось передать чек администратору. Напиши в поддержку.",
            reply_markup=kb_main(user.id),
        )
    await message.answer(
        "⏳ <b>Чек отправлен на проверку.</b>\nОбычно это занимает 5–15 минут — я пришлю уведомление.",
        reply_markup=kb_main(user.id),
    )

@user_router.message(CardPayment.waiting_receipt)
async def on_receipt_invalid(message: Message) -> None:
    await message.answer("Пришли скриншот чека (фото или PDF). Для отмены — /start.")

# ============================================================
#                       АДМИН: ЗАЯВКИ
# ============================================================
async def mark_done(call: CallbackQuery, note: str) -> None:
    msg = call.message
    if not isinstance(msg, Message):
        return
    try:
        await msg.edit_caption(caption=f"{msg.html_text}\n\n{note}", reply_markup=None)
    except TelegramAPIError:
        pass

@admin_router.callback_query(F.data.startswith("ok:"))
async def adm_approve(call: CallbackQuery, bot: Bot) -> None:
    pid = int(call.data.split(":", 1)[1])
    pay = db.payment(pid)
    plan = PLANS.get(pay["plan"]) if pay else None
    if not pay or not plan:
        return await call.answer("Заявка или тариф не найдены.", show_alert=True)
    if not db.decide(pid, "approved", call.from_user.id):
        return await call.answer("Заявка уже обработана.", show_alert=True)

    uid = pay["uid"]
    until = db.extend(uid, plan["days"])
    await mark_done(call, f"✅ <b>ОДОБРЕНО</b> — {html.escape(call.from_user.full_name)}")
    try:
        await bot.send_message(
            uid,
            f"✅ <b>Оплата подтверждена!</b>\n\nVPN активен до {fmt_dt(until)}.\n\n{link_block(uid)}",
            reply_markup=kb_main(uid),
        )
    except TelegramAPIError as e:
        log.warning("Не удалось уведомить %s: %s", uid, e)
        return await call.answer("Одобрено, но клиенту написать не удалось.", show_alert=True)
    await call.answer("Клиент оплачен, VPN выдан!")

@admin_router.callback_query(F.data.startswith("no:"))
async def adm_reject(call: CallbackQuery, bot: Bot) -> None:
    pid = int(call.data.split(":", 1)[1])
    pay = db.payment(pid)
    if not pay:
        return await call.answer("Заявка не найдена.", show_alert=True)
    if not db.decide(pid, "rejected", call.from_user.id):
        return await call.answer("Заявка уже обработана.", show_alert=True)

    await mark_done(call, f"❌ <b>ОТКЛОНЕНО</b> — {html.escape(call.from_user.full_name)}")
    try:
        await bot.send_message(
            pay["uid"],
            "❌ <b>Оплата отклонена.</b>\nЧек не прошёл проверку. Если это ошибка — напиши в поддержку.",
        )
    except TelegramAPIError:
        pass
    await call.answer("Отклонено.")

# ============================================================
#                       АДМИН-ПАНЕЛЬ
# ============================================================
@admin_router.callback_query(F.data == "admin")
async def adm_panel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, "⚙️ <b>Админ-панель</b>", kb_admin())
    await call.answer()

@admin_router.callback_query(F.data == "adm_stats")
async def adm_stats(call: CallbackQuery) -> None:
    s = db.stats()
    await show(
        call,
        "📊 <b>Статистика</b>\n\n"
        f"👤 Всего пользователей: {s['users']} (+{s['new_24h']} за 24 ч)\n"
        f"💎 Активных подписок: {s['active']}\n"
        f"🎁 Взяли пробный период: {s['trials']}\n"
        f"⏳ Чеков на проверке: {s['pending']}\n\n"
        f"💵 Картой: <b>{s['rub']} ₽</b>\n"
        f"⭐ Звёздами: <b>{s['stars']} ⭐</b>",
        kb_admin(),
    )
    await call.answer()

@admin_router.callback_query(F.data == "adm_ch")
async def adm_channels(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    chs = db.channels()
    text = "📣 <b>Обязательные каналы</b>\n\n" + ("\n".join(chs) if chs else "Список пуст.")
    await show(call, text, kb_admin_channels())
    await call.answer()

@admin_router.callback_query(F.data == "adm_ch_add")
async def adm_ch_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_channel)
    await show(
        call,
        "Отправь @username публичного канала.\n<i>Бот должен быть администратором канала.</i>",
        one_button("Отмена", "adm_ch"),
    )
    await call.answer()

@admin_router.message(Admin.waiting_channel, plain_text)
async def adm_ch_add_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = re.sub(r"^(https?://)?t\.me/", "", message.text.strip()).lstrip("@").strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", raw):
        return await message.answer("Не похоже на @username публичного канала. Попробуй ещё раз.")
    ch = f"@{raw}"
    try:
        await bot.get_chat(ch)
        me = await bot.get_chat_member(ch, bot.id)
    except TelegramAPIError as e:
        return await message.answer(f"Не удалось получить канал: {html.escape(str(e))}")
    if me.status not in ("administrator", "creator"):
        return await message.answer(
            "Сделай бота администратором канала — иначе он не сможет проверять подписку."
        )
    db.add_channel(ch)
    await state.clear()
    await message.answer(f"✅ Канал {ch} добавлен.", reply_markup=kb_admin_channels())

@admin_router.callback_query(F.data.startswith("delch:"))
async def adm_ch_del(call: CallbackQuery) -> None:
    db.remove_channel(call.data.split(":", 1)[1])
    await call.answer("Канал удалён.")
    chs = db.channels()
    text = "📣 <b>Обязательные каналы</b>\n\n" + ("\n".join(chs) if chs else "Список пуст.")
    await show(call, text, kb_admin_channels())

@admin_router.callback_query(F.data == "adm_grant")
async def adm_grant(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_grant)
    await show(
        call,
        "Отправь ID пользователя и (необязательно) число дней:\n"
        "<code>123456789 30</code>\n\n"
        "По умолчанию 30 дней. <code>0</code> — отозвать подписку.",
        one_button("Отмена", "admin"),
    )
    await call.answer()

@admin_router.message(Admin.waiting_grant, plain_text)
async def adm_grant_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    parts = message.text.split()
    if not parts or not parts[0].isdigit() or (len(parts) > 1 and not parts[1].isdigit()):
        return await message.answer("Формат: <code>ID [дни]</code>, например <code>123456789 30</code>")
    uid, days = int(parts[0]), int(parts[1]) if len(parts) > 1 else 30
    if days > 3650:
        return await message.answer("Слишком большой срок (максимум 3650 дней).")
    if not db.user(uid):
        return await message.answer("Пользователь не найден — он должен хотя бы раз запустить бота.")

    await state.clear()
    if days == 0:
        db.revoke(uid)
        return await message.answer(f"✅ Подписка пользователя {uid} отозвана.", reply_markup=kb_admin())

    until = db.extend(uid, days)
    await message.answer(
        f"✅ Пользователю {uid} выдано {days} дн. (до {fmt_dt(until)}).", reply_markup=kb_admin()
    )
    try:
        await bot.send_message(
            uid,
            f"🎁 <b>Администратор выдал тебе VPN на {days} дн.!</b>\n\n"
            "Ссылка — в разделе «👤 Профиль и ссылка».",
            reply_markup=kb_main(uid),
        )
    except TelegramAPIError:
        await message.answer("⚠️ Выдано, но пользователю написать не удалось (заблокировал бота?).")

@admin_router.callback_query(F.data == "adm_bc")
async def adm_bc(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_broadcast)
    await show(
        call,
        "Отправь сообщение для рассылки (текст, фото, видео — что угодно).\n"
        "Форматирование сохранится. Перед отправкой я покажу предпросмотр.",
        one_button("Отмена", "admin"),
    )
    await call.answer()

@admin_router.message(Admin.waiting_broadcast, not_command)
async def adm_bc_preview(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.update_data(src_chat=message.chat.id, src_msg=message.message_id)
    total = len(db.broadcast_ids())
    await bot.copy_message(message.chat.id, message.chat.id, message.message_id)
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🚀 Отправить ({total} чел.)", callback_data="adm_bc_go")
    kb.button(text="Отмена", callback_data="admin")
    kb.adjust(1)
    await message.answer("☝️ Так увидят пользователи. Отправляем?", reply_markup=kb.as_markup())

@admin_router.callback_query(Admin.waiting_broadcast, F.data == "adm_bc_go")
async def adm_bc_go(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    await state.clear()
    if "src_msg" not in data:
        return await call.answer("Сообщение не найдено, начни заново.", show_alert=True)
    await show(call, "🚀 Рассылка запущена…")
    spawn(run_broadcast(bot, call.from_user.id, data["src_chat"], data["src_msg"]))
    await call.answer()

async def run_broadcast(bot: Bot, admin_id: int, src_chat: int, src_msg: int) -> None:
    ids = db.broadcast_ids()
    ok = fail = 0
    for uid in ids:
        for _ in range(2):
            try:
                await bot.copy_message(uid, src_chat, src_msg)
                ok += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramForbiddenError:
                db.set_blocked(uid)
                fail += 1
                break
            except TelegramAPIError:
                fail += 1
                break
        else:
            fail += 1
        await asyncio.sleep(0.05)
    try:
        await bot.send_message(
            admin_id,
            f"✅ <b>Рассылка завершена</b>\nДоставлено: {ok}\nНе доставлено: {fail}",
            reply_markup=kb_admin(),
        )
    except TelegramAPIError:
        pass

# ============================================================
#                         ФОЛБЭК / ОШИБКИ
# ============================================================
@user_router.message(StateFilter(None), F.text)
async def fallback(message: Message) -> None:
    await message.answer("Выбери действие в меню 👇", reply_markup=kb_main(message.from_user.id))

async def on_error(event: ErrorEvent) -> bool:
    log.error("Необработанная ошибка: %s", event.exception, exc_info=event.exception)
    return True

# ============================================================
#                     ФОНОВЫЕ ЗАДАЧИ И ЗАПУСК
# ============================================================
async def reminder_loop(bot: Bot) -> None:
    while True:
        try:
            for row in db.due_soon():
                db.mark_reminded(row["id"], "remind_soon_for", row["sub_until"])
                await _send_reminder(
                    bot,
                    row["id"],
                    f"⏰ <b>Подписка скоро закончится</b>\nДоступ активен до {fmt_dt(row['sub_until'])}. "
                    "Продли заранее, чтобы не остаться без VPN.",
                )
            for row in db.due_expired():
                db.mark_reminded(row["id"], "remind_expired_for", row["sub_until"])
                await _send_reminder(
                    bot,
                    row["id"],
                    "⌛ <b>Подписка закончилась.</b>\nЧтобы вернуть доступ, оформи продление.",
                )
        except Exception:
            log.exception("Ошибка в reminder_loop")
        await asyncio.sleep(3600)

async def _send_reminder(bot: Bot, uid: int, text: str) -> None:
    try:
        await bot.send_message(uid, text, reply_markup=one_button("💳 Продлить", "buy_menu"))
    except TelegramForbiddenError:
        db.set_blocked(uid)
    except TelegramAPIError as e:
        log.warning("Напоминание для %s не отправлено: %s", uid, e)
    await asyncio.sleep(0.05)

async def start_web() -> web.AppRunner:
    async def health(_: web.Request) -> web.Response:
        return web.Response(text="VPN Bot is ALIVE")
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Keep-alive сервер запущен на порту %s", PORT)
    return runner

async def main() -> None:
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(UserMiddleware())
    dp.errors.register(on_error)
    dp.include_router(admin_router)
    dp.include_router(user_router)

    runner = await start_web() if KEEPALIVE else None
    reminder_task: Optional[asyncio.Task] = None
    try:
        await bot.delete_webhook()
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Главное меню"),
                BotCommand(command="help", description="Как подключиться"),
            ]
        )
        reminder_task = asyncio.create_task(reminder_loop(bot))
        await dp.start_polling(bot)
    finally:
        if reminder_task:
            reminder_task.cancel()
        if runner:
            await runner.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Бот остановлен")
