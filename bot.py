# -*- coding: utf-8 -*-
"""
VPN-бот v5.1 (aiogram 3) — Максимальная комплектация.
Вшиты: Токен, 3 админа, карта Сбера. Раздельные ссылки для триала и основной подписки. Самопинг 24/7.
Доработано: Обязательная подписка на каналы для триала и удобное управление каналами.
"""
from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
import math
import os
import re
import sqlite3
import tempfile
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import aiohttp
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    TelegramObject,
)

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

VERSION = "5.1"

# ============================================================
#                         НАСТРОЙКИ (ВШИТЫ)
# ============================================================

def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()

def env_int(name: str, default: int) -> int:
    try:
        return int(env(name))
    except ValueError:
        return default

# ⚠️ ВНИМАНИЕ: Токен засвечен! Если бот не запустится, отзови его в @BotFather
BOT_TOKEN = "8920709597:AAFmUbX1YlzzsWA-VT1vlMhG3sHIGIMZO3k"

# Твои ID админов (все трое получат доступ)
ADMIN_LIST: list[int] = [8486465271, 8920709597, 8472736648]
ADMIN_IDS: set[int] = set(ADMIN_LIST)

# Реквизиты для оплаты
CARD_NUMBER = "2202208016409667"
CARD_BANK = "Сбербанк"

# Ссылки по умолчанию (если не заданы в админке)
VPN_LINK_DEFAULT = env("VPN_LINK")
TRIAL_LINK_DEFAULT = env("TRIAL_LINK")

TRIAL_DAYS_DEFAULT = env_int("TRIAL_DAYS", 7)
REF_BONUS_DEFAULT = env_int("REF_BONUS_DAYS", 5)

PORT = env_int("PORT", 8080)
PUBLIC_URL = (env("RENDER_EXTERNAL_URL") or env("PUBLIC_URL")).rstrip("/")
BACKUP_CHAT_ID = env_int("BACKUP_CHAT_ID", 0) or (ADMIN_LIST[0] if ADMIN_LIST else 0)
BACKUP_INTERVAL_MIN = max(5, env_int("BACKUP_INTERVAL_MIN", 30))
NOTIFY_START = env("NOTIFY_START", "1").lower() not in ("0", "false", "no", "")
PAD_WIDTH = env_int("PAD_WIDTH", 38)

PLANS: dict[str, dict[str, Any]] = {
    "7_days": {"title": "7 дней", "stars": 50, "rub": 100, "days": 7},
    "30_days": {"title": "30 дней", "stars": 150, "rub": 250, "days": 30},
}
PLAN_DEFAULTS: dict[str, dict[str, Any]] = {k: dict(v) for k, v in PLANS.items()}

try:
    TZ = ZoneInfo(env("TIMEZONE", "Europe/Moscow")) if ZoneInfo else timezone.utc
except Exception:
    TZ = timezone.utc

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s")
log = logging.getLogger("vpn_bot")

def default_db_path() -> str:
    explicit = env("DB_PATH") or env("DB_FILE")
    if explicit:
        return explicit
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/vpn_bot.sqlite3"
    return "vpn_bot.sqlite3"

def start_of_today() -> float:
    return datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

# ============================================================
#                           БАЗА
# ============================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                 INTEGER PRIMARY KEY,
    name               TEXT    NOT NULL DEFAULT '',
    username           TEXT    NOT NULL DEFAULT '',
    sub_until          REAL    NOT NULL DEFAULT 0,
    trial_used         INTEGER NOT NULL DEFAULT 0,
    blocked            INTEGER NOT NULL DEFAULT 0,
    banned             INTEGER NOT NULL DEFAULT 0,
    created_at         REAL    NOT NULL DEFAULT 0,
    remind_soon_for    REAL    NOT NULL DEFAULT 0,
    remind_expired_for REAL    NOT NULL DEFAULT 0,
    referred_by        INTEGER
);
CREATE TABLE IF NOT EXISTS channels (chat TEXT PRIMARY KEY);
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
CREATE TABLE IF NOT EXISTS promos (
    code       TEXT PRIMARY KEY,
    days       INTEGER NOT NULL,
    max_uses   INTEGER NOT NULL DEFAULT 0,
    used       INTEGER NOT NULL DEFAULT 0,
    expires_at REAL    NOT NULL DEFAULT 0,
    created_at REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS promo_uses (
    code TEXT NOT NULL,
    uid  INTEGER NOT NULL,
    ts   REAL NOT NULL,
    PRIMARY KEY (code, uid)
);
CREATE TABLE IF NOT EXISTS ref_rewards (
    invitee INTEGER PRIMARY KEY,
    inviter INTEGER NOT NULL,
    days    INTEGER NOT NULL,
    ts      REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

USER_COLUMNS = {
    "banned": "INTEGER NOT NULL DEFAULT 0",
    "referred_by": "INTEGER",
    "blocked": "INTEGER NOT NULL DEFAULT 0",
    "created_at": "REAL NOT NULL DEFAULT 0",
    "remind_soon_for": "REAL NOT NULL DEFAULT 0",
    "remind_expired_for": "REAL NOT NULL DEFAULT 0",
}
PAID_SQL = "((method='card' AND status='approved') OR (method='stars' AND status='paid'))"

class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.on_important: Optional[Callable[[], None]] = None

    def _migrate(self) -> None:
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}
        for col, ddl in USER_COLUMNS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")

    def _important(self) -> None:
        if self.on_important:
            with suppress(Exception):
                self.on_important()

    def changes(self) -> int:
        return self.conn.total_changes

    def ping(self) -> bool:
        return self.conn.execute("SELECT 1").fetchone()[0] == 1

    def get_setting(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, value))
        self._important()

    def del_setting(self, key: str) -> None:
        self.conn.execute("DELETE FROM settings WHERE key=?", (key,))
        self._important()

    def upsert_user(self, uid: int, name: str, username: Optional[str]) -> bool:
        username = username or ""
        row = self.user(uid)
        if row is None:
            self.conn.execute(
                "INSERT INTO users(id, name, username, created_at) VALUES(?,?,?,?)",
                (uid, name, username, time.time()),
            )
            self._important()
            return True
        if row["name"] != name or row["username"] != username or row["blocked"]:
            self.conn.execute(
                "UPDATE users SET name=?, username=?, blocked=0 WHERE id=?", (name, username, uid)
            )
        return False

    def user(self, uid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def find_user(self, query: str) -> Optional[sqlite3.Row]:
        q = query.strip()
        if q.lstrip("-").isdigit():
            return self.user(int(q))
        return self.conn.execute(
            "SELECT * FROM users WHERE LOWER(username)=?", (q.lstrip("@").lower(),)
        ).fetchone()

    def user_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def is_premium(self, uid: int) -> bool:
        row = self.user(uid)
        return bool(row and row["sub_until"] > time.time())

    def extend(self, uid: int, days: float) -> float:
        self.conn.execute(
            "UPDATE users SET sub_until = MAX(?, sub_until) + ? WHERE id=?",
            (time.time(), days * 86400, uid),
        )
        self._important()
        return self.user(uid)["sub_until"]

    def revoke(self, uid: int) -> None:
        self.conn.execute("UPDATE users SET sub_until=? WHERE id=?", (time.time(), uid))
        self._important()

    def claim_trial(self, uid: int) -> bool:
        cur = self.conn.execute(
            "UPDATE users SET trial_used=1 WHERE id=? AND trial_used=0", (uid,)
        )
        if cur.rowcount == 1:
            self._important()
        return cur.rowcount == 1

    def set_blocked(self, uid: int) -> None:
        self.conn.execute("UPDATE users SET blocked=1 WHERE id=?", (uid,))

    def set_banned(self, uid: int, banned: bool) -> None:
        self.conn.execute("UPDATE users SET banned=? WHERE id=?", (1 if banned else 0, uid))
        self._important()

    def broadcast_ids(self, audience: str = "all") -> list[int]:
        now = time.time()
        sql = "SELECT id FROM users WHERE blocked=0 AND banned=0"
        args: tuple = ()
        if audience == "active":
            sql += " AND sub_until > ?"
            args = (now,)
        elif audience == "inactive":
            sql += " AND sub_until <= ?"
            args = (now,)
        return [r["id"] for r in self.conn.execute(sql, args)]

    def set_referrer(self, uid: int, inviter: int) -> bool:
        if uid == inviter or not self.user(inviter):
            return False
        cur = self.conn.execute(
            "UPDATE users SET referred_by=? WHERE id=? AND referred_by IS NULL", (inviter, uid)
        )
        return cur.rowcount == 1

    def reward_referral(self, invitee: int, days: int) -> Optional[tuple[int, int, float]]:
        row = self.user(invitee)
        if not row or not row["referred_by"] or days <= 0:
            return None
        inviter = int(row["referred_by"])
        if not self.user(inviter):
            return None
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO ref_rewards(invitee, inviter, days, ts) VALUES(?,?,?,?)",
            (invitee, inviter, days, time.time()),
        )
        if cur.rowcount != 1:
            return None
        return inviter, days, self.extend(inviter, days)

    def ref_stats(self, uid: int) -> tuple[int, int, int]:
        invited = self.conn.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=?", (uid,)
        ).fetchone()[0]
        paid, days = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(days),0) FROM ref_rewards WHERE inviter=?", (uid,)
        ).fetchone()
        return int(invited), int(paid), int(days)

    def channels(self) -> list[str]:
        return [r["chat"] for r in self.conn.execute("SELECT chat FROM channels ORDER BY rowid")]

    def add_channel(self, chat: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO channels(chat) VALUES(?)", (chat,))
        self._important()

    def remove_channel(self, chat: str) -> None:
        self.conn.execute("DELETE FROM channels WHERE chat=?", (chat,))
        self._important()

    def add_stars_payment(self, uid: int, plan: str, amount: int, charge_id: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO payments(uid, method, plan, amount, status, charge_id, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (uid, "stars", plan, amount, "paid", charge_id, time.time()),
        )
        if cur.rowcount == 1:
            self._important()
        return cur.rowcount == 1

    def create_card_payment(
        self, uid: int, plan: str, amount: int, file_id: str, file_type: str
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO payments(uid, method, plan, amount, status, file_id, file_type, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (uid, "card", plan, amount, "pending", file_id, file_type, time.time()),
        )
        self._important()
        return int(cur.lastrowid)

    def payment(self, pid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()

    def pending_for(self, uid: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM payments WHERE uid=? AND status='pending'", (uid,)
        ).fetchone()[0]

    def pending_list(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM payments WHERE status='pending' ORDER BY id LIMIT ?", (limit,)
        ).fetchall()

    def decide(self, pid: int, status: str, admin_id: Optional[int]) -> bool:
        cur = self.conn.execute(
            "UPDATE payments SET status=?, decided_at=?, decided_by=? "
            "WHERE id=? AND status='pending'",
            (status, time.time(), admin_id, pid),
        )
        if cur.rowcount == 1:
            self._important()
        return cur.rowcount == 1

    def spent(self, uid: int) -> tuple[int, int]:
        q = "SELECT COALESCE(SUM(amount),0) FROM payments WHERE uid=? AND method=? AND status=?"
        rub = self.conn.execute(q, (uid, "card", "approved")).fetchone()[0]
        stars = self.conn.execute(q, (uid, "stars", "paid")).fetchone()[0]
        return int(rub), int(stars)

    def revenue(self, since: float = 0) -> tuple[int, int]:
        rub = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM payments WHERE method='card' AND status='approved' "
            "AND COALESCE(decided_at, created_at) >= ?",
            (since,),
        ).fetchone()[0]
        stars = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM payments WHERE method='stars' AND status='paid' "
            "AND created_at >= ?",
            (since,),
        ).fetchone()[0]
        return int(rub), int(stars)

    def create_promo(self, code: str, days: int, max_uses: int, valid_days: int) -> bool:
        expires = time.time() + valid_days * 86400 if valid_days > 0 else 0
        try:
            self.conn.execute(
                "INSERT INTO promos(code, days, max_uses, expires_at, created_at) VALUES(?,?,?,?,?)",
                (code.upper(), days, max_uses, expires, time.time()),
            )
        except sqlite3.IntegrityError:
            return False
        self._important()
        return True

    def list_promos(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM promos ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()

    def delete_promo(self, code: str) -> None:
        self.conn.execute("DELETE FROM promos WHERE code=?", (code.upper(),))
        self._important()

    def redeem_promo(self, uid: int, code: str) -> tuple[str, int, float]:
        code = code.strip().upper()
        now = time.time()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            p = self.conn.execute("SELECT * FROM promos WHERE code=?", (code,)).fetchone()
            if not p:
                status = "not_found"
            elif p["expires_at"] and p["expires_at"] < now:
                status = "expired"
            elif p["max_uses"] and p["used"] >= p["max_uses"]:
                status = "exhausted"
            elif self.conn.execute(
                "SELECT 1 FROM promo_uses WHERE code=? AND uid=?", (code, uid)
            ).fetchone():
                status = "used"
            else:
                status = "ok"
                self.conn.execute(
                    "INSERT INTO promo_uses(code, uid, ts) VALUES(?,?,?)", (code, uid, now)
                )
                self.conn.execute("UPDATE promos SET used=used+1 WHERE code=?", (code,))
                self.conn.execute(
                    "UPDATE users SET sub_until = MAX(?, sub_until) + ? WHERE id=?",
                    (now, p["days"] * 86400, uid),
                )
            self.conn.execute("COMMIT")
        except Exception:
            with suppress(sqlite3.Error):
                self.conn.execute("ROLLBACK")
            raise
        if status != "ok":
            return status, 0, 0.0
        self._important()
        return "ok", int(p["days"]), self.user(uid)["sub_until"]

    def stats(self) -> dict[str, int]:
        now = time.time()
        def q(sql: str, *args: Any) -> int:
            return int(self.conn.execute(sql, args).fetchone()[0])
        return {
            "users": q("SELECT COUNT(*) FROM users"),
            "new_24h": q("SELECT COUNT(*) FROM users WHERE created_at > ?", now - 86400),
            "new_7d": q("SELECT COUNT(*) FROM users WHERE created_at > ?", now - 7 * 86400),
            "active": q("SELECT COUNT(*) FROM users WHERE sub_until > ?", now),
            "expiring_3d": q(
                "SELECT COUNT(*) FROM users WHERE sub_until > ? AND sub_until <= ?",
                now, now + 3 * 86400,
            ),
            "trials": q("SELECT COUNT(*) FROM users WHERE trial_used=1"),
            "payers": q(f"SELECT COUNT(DISTINCT uid) FROM payments WHERE {PAID_SQL}"),
            "pending": q("SELECT COUNT(*) FROM payments WHERE status='pending'"),
            "banned": q("SELECT COUNT(*) FROM users WHERE banned=1"),
            "refs": q("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL"),
            "ref_rewards": q("SELECT COUNT(*) FROM ref_rewards"),
            "promo_uses": q("SELECT COUNT(*) FROM promo_uses"),
        }

    def export_rows(self, table: str) -> tuple[list[str], list[tuple]]:
        assert table in ("users", "payments")
        cur = self.conn.execute(f"SELECT * FROM {table} ORDER BY 1")
        cols = [d[0] for d in cur.description]
        return cols, [tuple(r) for r in cur.fetchall()]

    def snapshot(self, path: str) -> None:
        if os.path.exists(path):
            os.remove(path)
        dst = sqlite3.connect(path)
        try:
            self.conn.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()

    @staticmethod
    def inspect_backup(path: str) -> Optional[dict[str, int]]:
        try:
            c = sqlite3.connect(path)
            try:
                tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"users", "payments", "channels"} <= tables:
                    return None
                return {
                    "users": c.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                    "payments": c.execute("SELECT COUNT(*) FROM payments").fetchone()[0],
                }
            finally:
                c.close()
        except sqlite3.Error:
            return None

    def restore_from(self, path: str) -> None:
        src = sqlite3.connect(path)
        try:
            src.backup(self.conn)
        finally:
            src.close()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()

db = Database(default_db_path())

# ============================================================
#      НАСТРОЙКИ, КОТОРЫЕ МЕНЯЮТСЯ ИЗ АДМИНКИ
# ============================================================
EDITABLE: dict[str, dict[str, Any]] = {
    "btn_link": {"kind": "button", "title": "Кнопка «Моя ссылка VPN»", "default": "🔑 Моя ссылка VPN", "where": "Главное меню, Профиль, Инструкция", "hint": "", "limit": 40},
    "btn_trial": {"kind": "button", "title": "Кнопка «Бесплатный пробный период»", "default": "🎁 Пробный период · {days} дн.", "where": "Главное меню, Профиль", "hint": "Слово <code>{days}</code> заменится на число дней.", "limit": 40},
    "btn_buy": {"kind": "button", "title": "Кнопка «Купить VPN»", "default": "💳 Купить VPN", "where": "Главное меню, Профиль", "hint": "", "limit": 40},
    "btn_renew": {"kind": "button", "title": "Кнопка «Продлить подписку»", "default": "🔄 Продлить подписку", "where": "Главное меню, Профиль", "hint": "", "limit": 40},
    "btn_profile": {"kind": "button", "title": "Кнопка «Профиль»", "default": "👤 Профиль", "where": "Главное меню", "hint": "", "limit": 40},
    "btn_friends": {"kind": "button", "title": "Кнопка «Друзья»", "default": "👥 Друзья", "where": "Главное меню", "hint": "", "limit": 40},
    "btn_promo": {"kind": "button", "title": "Кнопка «Промокод»", "default": "🎟 Промокод", "where": "Главное меню", "hint": "", "limit": 40},
    "btn_howto": {"kind": "button", "title": "Кнопка «Инструкция»", "default": "📖 Инструкция", "where": "Главное меню", "hint": "", "limit": 40},
    "btn_support": {"kind": "button", "title": "Кнопка «Поддержка»", "default": "🆘 Поддержка", "where": "Главное меню, Инструкция", "hint": "", "limit": 40},
    "welcome": {"kind": "text", "title": "Приветствие на главном экране", "default": "👋 Привет, <b>{name}</b>!", "where": "Самая первая строка главного меню", "hint": "Можно использовать жирный текст, курсив, ссылки. Слово <code>{name}</code> заменится на имя.", "limit": 300},
    "notice": {"kind": "text", "title": "Объявление на главном экране", "default": "", "where": "Под статусом подписки", "hint": "Например: «Сегодня ночью технические работы». Чтобы убрать — нажми «Убрать».", "limit": 500},
}

SETTING_FIELDS: dict[str, dict[str, Any]] = {
    "vpn_link": {"title": "🔗 Основная ссылка VPN", "kind": "str", "help": "Отправь ссылку для тех, кто купил подписку (vless:// или ссылка-подписка)."},
    "trial_link": {"title": "🎁 Ссылка для пробного периода", "kind": "str", "help": "Отправь ссылку, которую будут получать пользователи при активации бесплатного пробного периода. Если не задана, будет выдаваться основная."},
    "trial_days": {"title": "🎁 Дней в пробном периоде", "kind": "int", "lo": 1, "hi": 365, "help": "Отправь число дней, например <code>7</code>."},
    "ref_bonus_days": {"title": "👥 Бонус за друга (дней)", "kind": "int", "lo": 0, "hi": 365, "help": "Сколько дней получает пригласивший. <code>0</code> — выключить."},
}

def label(key: str) -> str:
    custom = db.get_setting(f"txt:{key}")
    return custom if custom else EDITABLE[key]["default"]

def vpn_link() -> str:
    return (db.get_setting("vpn_link") or VPN_LINK_DEFAULT).strip()

def trial_link() -> str:
    link = (db.get_setting("trial_link") or TRIAL_LINK_DEFAULT).strip()
    return link if link else vpn_link()

def _int_setting(key: str, default: int, lo: int, hi: int) -> int:
    raw = db.get_setting(key)
    if raw is not None:
        with suppress(ValueError):
            return max(lo, min(hi, int(raw)))
    return default

def trial_days() -> int:
    return _int_setting("trial_days", TRIAL_DAYS_DEFAULT, 1, 365)

def ref_bonus() -> int:
    return _int_setting("ref_bonus_days", REF_BONUS_DEFAULT, 0, 365)

def button_text(key: str) -> str:
    return label(key).replace("{days}", str(trial_days()))

def esc_btn(key: str) -> str:
    return html.escape(button_text(key))

def apply_plan_overrides() -> None:
    for key, base in PLAN_DEFAULTS.items():
        PLANS[key].update(rub=base["rub"], stars=base["stars"])
        raw = db.get_setting(f"price:{key}")
        if raw:
            try:
                rub, stars = (int(x) for x in raw.split())
                PLANS[key].update(rub=rub, stars=stars)
            except ValueError:
                log.warning("Некорректная цена в настройках для %s: %r", key, raw)

apply_plan_overrides()

class Runtime:
    started = time.time()
    last_tg_ok = time.time()
    bot_username = ""
    backup_event: Optional[asyncio.Event] = None
    last_backup_changes = -1
    last_backup_ts = 0.0
    last_backup_msg_id: Optional[int] = None
    last_error_report: dict[str, float] = {}

RT = Runtime()
BACKUP_FILENAME = "vpn_bot_backup.sqlite3"
PROMO_FAILS: dict[int, list[float]] = {}
_bg_tasks: set[asyncio.Task] = set()

def spawn(coro: Awaitable[Any]) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

def fmt_dt(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")

def fmt_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y")

def days_left(ts: float) -> int:
    return max(0, math.ceil((ts - time.time()) / 86400))

def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"

async def ack(call: CallbackQuery, text: Optional[str] = None, alert: bool = False) -> None:
    with suppress(TelegramAPIError):
        await call.answer(text, show_alert=alert)

async def safe_send(bot: Bot, chat_id: int, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> Optional[Message]:
    for attempt in range(3):
        try:
            return await bot.send_message(chat_id, text, reply_markup=markup)
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after, 30) + 0.5)
        except TelegramForbiddenError:
            db.set_blocked(chat_id)
            return None
        except (TelegramNetworkError, TelegramServerError):
            await asyncio.sleep(1.5 * (attempt + 1))
        except TelegramAPIError as e:
            log.warning("send_message(%s) не удалось: %s", chat_id, e)
            return None
    return None

async def safe_copy(bot: Bot, chat_id: int, from_chat: int, message_id: int) -> bool:
    for attempt in range(3):
        try:
            await bot.copy_message(chat_id, from_chat, message_id)
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after, 30) + 0.5)
        except TelegramForbiddenError:
            db.set_blocked(chat_id)
            return False
        except (TelegramNetworkError, TelegramServerError):
            await asyncio.sleep(1.5 * (attempt + 1))
        except TelegramAPIError as e:
            log.warning("copy_message(%s) не удалось: %s", chat_id, e)
            return False
    return False

async def notify_admins(bot: Bot, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    for admin_id in ADMIN_IDS:
        await safe_send(bot, admin_id, text, markup)

async def missing_subscriptions(bot: Bot, uid: int) -> list[str]:
    """Проверяет, на какие каналы пользователь не подписан."""
    missing: list[str] = []
    for ch in db.channels():
        try:
            m = await bot.get_chat_member(ch, uid)
        except TelegramAPIError as e:
            log.warning("Не могу проверить подписку на %s: %s", ch, e)
            continue
        left = m.status in ("left", "kicked") or (m.status == "restricted" and not getattr(m, "is_member", True))
        if left:
            missing.append(ch)
    return missing

LINE = "━━━━━━━━━━━━━━━━━━"

def screen(title: str, body: str = "") -> str:
    pad = chr(0x2800) * max(6, PAD_WIDTH - len(title))
    head = f"<b>{title}</b>{pad}\n{LINE}"
    return f"{head}\n\n{body}" if body else head

def btn(text: str, data: Optional[str] = None, url: Optional[str] = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, url=url)

def kb(*rows: Any) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[row if isinstance(row, list) else [row] for row in rows])

def nav(back: Optional[str] = None) -> list[InlineKeyboardButton]:
    if back:
        return [btn("⬅️ Назад", back), btn("🏠 Меню", "menu")]
    return [btn("🏠 Главное меню", "menu")]

def kb_cancel(back: str) -> InlineKeyboardMarkup:
    return kb(btn("✖️ Отмена", back))

def sub_status(uid: int) -> str:
    if is_admin(uid):
        return "👑 администратор"
    row = db.user(uid)
    if row and row["sub_until"] > time.time():
        return f"✅ до {fmt_date(row['sub_until'])} · {days_left(row['sub_until'])} дн."
    return "❌ не активна"

def link_block(custom_link: Optional[str] = None) -> str:
    link = html.escape(custom_link or vpn_link(), quote=False)
    return f"🔗 <b>Твоя ссылка:</b>\n<code>{link}</code>\n\n<i>Нажми на ссылку — она скопируется. Затем вставь её в приложение (как — смотри в «📖 Инструкция»).</i>"

def plan_discounts() -> dict[str, int]:
    per_day = {k: p["rub"] / p["days"] for k, p in PLANS.items()}
    worst = max(per_day.values())
    return {k: round((1 - v / worst) * 100) for k, v in per_day.items()}

KB_AFTER_ISSUE = kb(btn("📖 Как подключиться", "howto"), nav())

def kb_get_link() -> InlineKeyboardMarkup:
    return kb(btn(button_text("btn_link"), "get_link"), btn("📖 Как подключиться", "howto"), nav())

def next_step_hint(uid: int) -> str:
    if is_admin(uid):
        return "<i>Выбери действие ниже 👇</i>"
    row = db.user(uid)
    if db.is_premium(uid):
        return f"👉 <i>Чтобы подключиться, нажми «{esc_btn('btn_link')}» и вставь ссылку в приложение. Не знаешь как — открой «{esc_btn('btn_howto')}».</i>"
    if row and not row["trial_used"]:
        return f"👉 <i>Начни с «{esc_btn('btn_trial')}» — это бесплатно и займёт минуту.</i>"
    return f"👉 <i>Чтобы начать, нажми «{esc_btn('btn_buy')}».</i>"

def main_text(uid: int, name: str) -> str:
    warn = ""
    row = db.user(uid)
    if row and not is_admin(uid) and 0 < row["sub_until"] - time.time() <= 3 * 86400:
        warn = "\n⏰ <i>Подписка скоро закончится — продли заранее.</i>"
    welcome = label("welcome").replace("{name}", html.escape(name or "друг"))
    notice = label("notice")
    notice_block = f"\n\n📣 {notice}" if notice else ""
    return screen("🛡 VPN · Главное меню", f"{welcome}\n\n💎 Подписка: {sub_status(uid)}{warn}{notice_block}\n\n{next_step_hint(uid)}")

def kb_main(uid: int) -> InlineKeyboardMarkup:
    user = db.user(uid)
    premium = db.is_premium(uid)
    rows: list[Any] = []
    if premium or is_admin(uid):
        rows.append(btn(button_text("btn_link"), "get_link"))
    if user and not user["trial_used"]:
        rows.append(btn(button_text("btn_trial"), "trial"))
    rows.append(btn(button_text("btn_renew") if premium else button_text("btn_buy"), "buy_menu"))
    rows.append([btn(button_text("btn_profile"), "profile"), btn(button_text("btn_friends"), "friends")])
    rows.append([btn(button_text("btn_promo"), "promo"), btn(button_text("btn_howto"), "howto")])
    rows.append(btn(button_text("btn_support"), "support"))
    if is_admin(uid):
        rows.append(btn("⚙️ Админ-панель", "admin"))
    return kb(*rows)

def plans_text() -> str:
    disc = plan_discounts()
    lines = []
    for key, p in PLANS.items():
        tail = f" · 🔥 выгода {disc[key]}%" if disc[key] >= 5 else ""
        lines.append(f"▫️ <b>{p['title']}</b> — {p['rub']} ₽ или {p['stars']} ⭐ <i>({p['rub'] / p['days']:.0f} ₽/день)</i>{tail}")
    return screen("💎 Тарифы", "Выбери, на сколько оформить подписку:\n\n" + "\n".join(lines) + "\n\n✔️ Безлимитный доступ к быстрому VPN\n✔️ Работает на телефоне и компьютере\n✔️ Новый срок добавляется к оставшемуся — ничего не сгорает\n\n<i>Оплатить можно Звёздами Telegram или картой на следующем шаге.</i>")

def kb_plans() -> InlineKeyboardMarkup:
    disc = plan_discounts()
    rows: list[Any] = []
    for key, p in PLANS.items():
        tail = f"  🔥 −{disc[key]}%" if disc[key] >= 5 else ""
        rows.append(btn(f"💎 {p['title']} — {p['rub']} ₽ / {p['stars']} ⭐{tail}", f"plan:{key}"))
    rows.append(nav())
    return kb(*rows)

def pay_method_text(plan: dict[str, Any]) -> str:
    card_line = f"\n\n💳 <b>Картой</b> — переведи сумму и пришли скриншот чека. Проверяем вручную, обычно 5–15 минут." if CARD_NUMBER else ""
    return screen(f"💳 Оплата · {plan['title']}", f"К оплате: <b>{plan['rub']} ₽</b> или <b>{plan['stars']} ⭐</b>\n\n⭐ <b>Звёздами Telegram</b> — в пару нажатий, доступ приходит сразу и автоматически.{card_line}\n\n<i>Выбери удобный способ 👇</i>")

def kb_pay_method(key: str) -> InlineKeyboardMarkup:
    plan = PLANS[key]
    rows: list[Any] = [btn(f"⭐ Оплатить {plan['stars']} Звёздами", f"stars:{key}")]
    if CARD_NUMBER:
        rows.append(btn(f"💳 Оплатить {plan['rub']} ₽ картой", f"card:{key}"))
    rows.append(nav("buy_menu"))
    return kb(*rows)

def kb_subscribe(channels: list[str]) -> InlineKeyboardMarkup:
    rows: list[Any] = [btn(f"📢 Подписаться: {ch}", url=f"https://t.me/{ch.lstrip('@')}") for ch in channels]
    rows.append(btn("✅ Я подписался — проверить", "check_trial"))
    rows.append(nav())
    return kb(*rows)

def howto_text() -> str:
    return screen("📖 Как подключиться", f"Всего 3 простых шага:\n\n<b>1️⃣ Установи приложение</b> для своего устройства\n<b>2️⃣ Скопируй ссылку</b> — кнопка «{esc_btn('btn_link')}»\n<b>3️⃣ Вставь ссылку в приложение</b> и включи VPN\n\n<b>Выбери своё устройство — покажу подробно 👇</b>")

def howto_platform_text(platform: str) -> Optional[str]:
    link = esc_btn("btn_link")
    copy_step = f"Вернись в бот и нажми «{link}». Нажми на ссылку — она скопируется."
    pages: dict[str, tuple[str, str]] = {
        "ios": ("📱 iPhone / iPad", f"<b>1️⃣ Установи приложение</b>\nОткрой App Store, найди <b>Happ</b> (или <b>Streisand</b>) и установи.\n\n<b>2️⃣ Скопируй ссылку</b>\n{copy_step}\n\n<b>3️⃣ Добавь ссылку в приложение</b>\nОткрой Happ → нажми «+» → «Импорт из буфера обмена».\n\n<b>4️⃣ Включи VPN</b>\nВыбери добавленный профиль и нажми кнопку включения. Если iPhone спросит разрешение на добавление VPN — согласись."),
        "android": ("🤖 Android", f"<b>1️⃣ Установи приложение</b>\nОткрой Google Play, найди <b>Happ</b> (или <b>v2rayNG</b>) и установи.\n\n<b>2️⃣ Скопируй ссылку</b>\n{copy_step}\n\n<b>3️⃣ Добавь ссылку в приложение</b>\nОткрой Happ → нажми «+» → «Импорт из буфера обмена».\n\n<b>4️⃣ Включи VPN</b>\nВыбери добавленный профиль и нажми кнопку включения. Если Android спросит разрешение на VPN-подключение — нажми «ОК»."),
        "pc": ("💻 Компьютер (Windows / macOS)", f"<b>1️⃣ Установи приложение</b>\nСкачай <b>Happ</b> для Windows или macOS с официального сайта приложения или из магазина приложений и установи.\n\n<b>2️⃣ Скопируй ссылку</b>\n{copy_step}\n\n<b>3️⃣ Добавь ссылку в приложение</b>\nОткрой Happ → нажми «+» → «Импорт из буфера обмена».\n\n<b>4️⃣ Включи VPN</b>\nВыбери добавленный профиль и нажми кнопку включения."),
    }
    page = pages.get(platform)
    if not page:
        return None
    title, body = page
    return screen(title, body + "\n\n<i>Что-то не получается? Загляни в «🆘 Поддержка» — поможем.</i>")

def kb_howto(uid: int) -> InlineKeyboardMarkup:
    rows: list[Any] = [btn("📱 iPhone / iPad", "howto:ios"), btn("🤖 Android", "howto:android"), btn("💻 Компьютер", "howto:pc")]
    if db.is_premium(uid) or is_admin(uid):
        rows.append(btn(button_text("btn_link"), "get_link"))
    rows.append(btn(button_text("btn_support"), "support"))
    rows.append(nav())
    return kb(*rows)

def kb_howto_platform(uid: int) -> InlineKeyboardMarkup:
    rows: list[Any] = []
    if db.is_premium(uid) or is_admin(uid):
        rows.append(btn(button_text("btn_link"), "get_link"))
    rows.append(btn(button_text("btn_support"), "support"))
    rows.append(nav("howto"))
    return kb(*rows)

def friends_text(uid: int) -> str:
    invited, paid, days = db.ref_stats(uid)
    bonus = ref_bonus()
    link = f"https://t.me/{RT.bot_username}?start=ref_{uid}" if RT.bot_username else "—"
    intro = f"Отправь друзьям свою ссылку. Когда друг оформит первую подписку, ты получишь <b>+{bonus} дн.</b> бесплатно." if bonus > 0 else "Отправь друзьям свою ссылку — пусть тоже пользуются."
    return screen("👥 Приглашай друзей", f"{intro}\n\n🔗 <b>Твоя ссылка:</b>\n<code>{html.escape(link)}</code>\n\n📊 Пришло по ссылке: <b>{invited}</b>\n💳 Оформили подписку: <b>{paid}</b>\n🎁 Ты заработал: <b>{days} дн.</b>")

def kb_friends(uid: int) -> InlineKeyboardMarkup:
    rows: list[Any] = []
    if RT.bot_username:
        link = f"https://t.me/{RT.bot_username}?start=ref_{uid}"
        share = "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + quote("Быстрый и безопасный VPN — попробуй:", safe="")
        rows.append(btn("📤 Поделиться ссылкой", url=share))
    rows.append(nav())
    return kb(*rows)

def faq_items() -> list[tuple[str, str]]:
    link = esc_btn("btn_link")
    profile = esc_btn("btn_profile")
    friends = esc_btn("btn_friends")
    buy = esc_btn("btn_renew")
    bonus = ref_bonus()
    friends_answer = f"Отправь друзьям свою ссылку из раздела «{friends}». Когда друг оплатит первую подписку, ты получишь <b>+{bonus} дн.</b> автоматически." if bonus > 0 else f"Свою ссылку для друзей можно взять в разделе «{friends}»."
    return [
        ("🔌 Не подключается", f"<b>1.</b> Проверь, что подписка активна (раздел «{profile}»).\n<b>2.</b> Заново скопируй ссылку <b>целиком</b>, вместе с <code>vless://</code>, и импортируй её в приложение.\n<b>3.</b> Обнови приложение до последней версии.\n<b>4.</b> Смени сеть: Wi-Fi вместо мобильного интернета или наоборот.\n<b>5.</b> Перезапусти приложение и телефон.\n\nНе помогло — нажми «✉️ Написать оператору»."),
        ("📲 Какое приложение выбрать", "• iPhone / iPad: <b>Happ</b> или <b>Streisand</b>\n• Android: <b>Happ</b> или <b>v2rayNG</b>\n• Windows / macOS: <b>Happ</b>\n\nИмпорт: «+» → «Импорт из буфера обмена»."),
        ("💳 Как оплатить", "⭐ <b>Звёздами</b> — мгновенно: выбери тариф → «Оплатить Звёздами». Доступ придёт сразу.\n\n💳 <b>Картой</b> — переведи сумму, отправь скриншот чека в бот. Проверка обычно занимает 5–15 минут."),
        ("🔄 Как продлить", f"Нажми «{buy}» и выбери тариф. Новый срок <b>добавляется к оставшемуся</b> — ничего не сгорает."),
        ("🔑 Где моя ссылка", f"Нажми «{link}» в главном меню — бот пришлёт её сообщением. Ссылка доступна, пока подписка активна."),
        ("🎁 Пробный период", f"Пробный период — <b>{trial_days()} дн.</b>, один раз на аккаунт. Если в боте подключены каналы-партнёры, для получения нужно на них подписаться."),
        ("👥 Приглашение друзей", friends_answer),
    ]

def support_text() -> str:
    return screen("🆘 Поддержка", "Мы поможем! Выбери, что удобнее:\n\n❓ <b>Частые вопросы</b> — решение самых популярных проблем за минуту\n✉️ <b>Написать оператору</b> — опиши проблему, ответ придёт прямо сюда, в этот чат")

def kb_support() -> InlineKeyboardMarkup:
    return kb(btn("❓ Частые вопросы", "faq"), btn("✉️ Написать оператору", "sup_write"), nav())

def kb_faq() -> InlineKeyboardMarkup:
    rows: list[Any] = [btn(q, f"faq:{i}") for i, (q, _) in enumerate(faq_items())]
    rows.append(nav("support"))
    return kb(*rows)

def admin_text() -> str:
    s = db.stats()
    today = db.revenue(start_of_today())
    return screen("⚙️ Админ-панель", f"👤 Пользователей: <b>{s['users']}</b> (+{s['new_24h']} за сутки)\n💎 Активных подписок: <b>{s['active']}</b>\n💰 Сегодня: <b>{today[0]} ₽ / {today[1]} ⭐</b>\n🧾 Чеков на проверке: <b>{s['pending']}</b>\n\n<b>Разделы</b>\n👥 <b>Клиенты</b> — найти, выдать или отозвать VPN, экспорт\n✏️ <b>Тексты и кнопки</b> — переименовать кнопки, приветствие, объявление\n⚙️ <b>Настройки</b> — ссылки, цены, пробный период, промокоды, каналы\n📢 <b>Рассылка</b> · 💾 <b>Бэкап</b>")

def kb_admin() -> InlineKeyboardMarkup:
    pending = db.stats()["pending"]
    badge = f" ({pending})" if pending else ""
    return kb(btn(f"🧾 Чеки на проверке{badge}", "adm_pending"), [btn("👥 Клиенты", "adm_clients"), btn("📊 Статистика", "adm_stats")], [btn("✏️ Тексты и кнопки", "adm_texts"), btn("⚙️ Настройки", "adm_settings")], [btn("📢 Рассылка", "adm_bc"), btn("💾 Бэкап", "adm_backup")], nav())

def clients_text() -> str:
    return screen("👥 Клиенты", "🔍 <b>Найти клиента</b> — карточка по ID или @username\n🎁 <b>Выдать / отозвать VPN</b> — по ID клиента\n📥 <b>Экспорт</b> — таблицы CSV, открываются в Excel")

def kb_clients() -> InlineKeyboardMarkup:
    return kb(btn("🔍 Найти клиента", "adm_lookup"), btn("🎁 Выдать / отозвать VPN", "adm_grant"), btn("📥 Экспорт в CSV", "adm_export"), nav("admin"))

def settings_text() -> str:
    link = vpn_link()
    link_show = f"<code>{html.escape(clip(link, 45))}</code>" if link else "❌ не задана"
    t_link = trial_link()
    t_show = f"<code>{html.escape(clip(t_link, 45))}</code>" if t_link else "❌ не задана"
    plans = "\n".join(f"      ▫️ {p['title']}: {p['rub']} ₽ / {p['stars']} ⭐" for p in PLANS.values())
    return screen("⚙️ Настройки", f"Здесь меняется всё, что влияет на работу бота.\n\n🔗 Основная ссылка: {link_show}\n🎁 Пробная ссылка: {t_show}\n📅 Пробный период: <b>{trial_days()} дн.</b>\n👥 Бонус за друга: <b>{ref_bonus()} дн.</b>\n💰 Цены:\n{plans}\n\n🎟 Промокодов: <b>{len(db.list_promos(100))}</b> · 📣 Каналов: <b>{len(db.channels())}</b>")

def kb_settings() -> InlineKeyboardMarkup:
    return kb(
        btn("🔗 Основная ссылка VPN", "st:vpn_link"), 
        btn("🎁 Ссылка для триала", "st:trial_link"),
        btn(f"📅 Пробный период: {trial_days()} дн.", "st:trial_days"), 
        btn(f"👥 Бонус за друга: {ref_bonus()} дн.", "st:ref_bonus_days"), 
        btn("💰 Тарифы и цены", "adm_prices"), 
        [btn("🎟 Промокоды", "adm_promos"), btn("📣 Каналы (ОП)", "adm_ch")], # Добавил приписку (ОП) для понимания
        nav("admin")
    )

def setting_current(key: str) -> str:
    if key == "vpn_link":
        link = vpn_link()
        return f"<code>{html.escape(clip(link, 300))}</code>" if link else "❌ не задана"
    if key == "trial_link":
        link = trial_link()
        return f"<code>{html.escape(clip(link, 300))}</code>" if link else "❌ не задана"
    if key == "trial_days":
        return f"<b>{trial_days()} дн.</b>"
    return f"<b>{ref_bonus()} дн.</b>"

def setting_prompt(key: str) -> str:
    f = SETTING_FIELDS[key]
    return screen(f["title"], f"Сейчас: {setting_current(key)}\n\n{f['help']}")

def texts_text() -> str:
    return screen("✏️ Тексты и кнопки", "Нажми на то, что хочешь изменить. Новый текст сразу увидят все пользователи.\n\n🔘 <b>Кнопки</b> показаны так, как их видят клиенты.\n📝 <b>Тексты</b> — приветствие и объявление на главном экране.")

def kb_texts() -> InlineKeyboardMarkup:
    rows: list[Any] = []
    for key, f in EDITABLE.items():
        shown = button_text(key) if f["kind"] == "button" else f"📝 {f['title']}"
        rows.append(btn(clip(f"✏️ {shown}", 48), f"tx:{key}"))
    rows.append(btn("👀 Посмотреть меню глазами клиента", "menu"))
    rows.append(nav("admin"))
    return kb(*rows)

def edit_item_text(key: str) -> str:
    f = EDITABLE[key]
    custom = db.get_setting(f"txt:{key}")
    state = "✏️ изменено тобой" if custom else "стандартный"
    if f["kind"] == "button":
        shown = f"<b>{html.escape(button_text(key))}</b>"
        reset_note = "Нажми «Вернуть стандартный», чтобы отменить изменения."
    else:
        cur = label(key)
        shown = cur if cur else "— (пусто, на экране не показывается)"
        reset_note = "Нажми «Убрать», чтобы очистить объявление." if key == "notice" else "Нажми «Вернуть стандартный», чтобы отменить изменения."
    hint = f"\n💡 {f['hint']}" if f["hint"] else ""
    return screen(f"✏️ {f['title']}", f"Сейчас ({state}):\n{shown}\n\n📍 Где видно: {f['where']}{hint}\n\n<b>Отправь новый текст одним сообщением</b> (до {f['limit']} символов).\n<i>{reset_note}</i>")

def kb_edit_item(key: str) -> InlineKeyboardMarkup:
    reset = "🗑 Убрать" if key == "notice" else "↩️ Вернуть стандартный"
    return kb(btn(reset, f"txr:{key}"), btn("✖️ Отмена", "adm_texts"))

def prices_text() -> str:
    lines = []
    for key, p in PLANS.items():
        mark = " ✏️" if db.get_setting(f"price:{key}") else ""
        lines.append(f"▫️ <b>{p['title']}</b> — {p['rub']} ₽ · {p['stars']} ⭐{mark}")
    return screen("💰 Тарифы и цены", "Нажми на тариф, чтобы изменить цену.\n\n" + "\n".join(lines) + "\n\n<i>✏️ — цена изменена тобой. Срок тарифа (в днях) менять нельзя.</i>")

def kb_prices() -> InlineKeyboardMarkup:
    rows: list[Any] = [btn(f"✏️ {p['title']}: {p['rub']} ₽ / {p['stars']} ⭐", f"pr:{key}") for key, p in PLANS.items()]
    rows.append(nav("adm_settings"))
    return kb(*rows)

def price_item_text(key: str) -> str:
    p = PLANS[key]
    base = PLAN_DEFAULTS[key]
    return screen(f"💰 Тариф «{p['title']}»", f"Сейчас: <b>{p['rub']} ₽</b> · <b>{p['stars']} ⭐</b>\nСтандартная цена: {base['rub']} ₽ · {base['stars']} ⭐\n\n<b>Отправь два числа через пробел:</b> рубли и звёзды.\nПример: <code>250 150</code>")

def channels_text() -> str:
    chs = db.channels()
    if chs:
        body = "Пользователь получит пробный период ТОЛЬКО после подписки на эти каналы:\n\n" + "\n".join(f"▫️ {ch}" for ch in chs)
    else:
        body = "Список пуст.\n\n⚠️ Сейчас пробный период выдается <b>всем желающим</b> без подписки.\nЕсли хочешь требовать подписку — добавь каналы сюда."
    return screen("📣 Каналы (Обязательная подписка)", body)

def kb_admin_channels() -> InlineKeyboardMarkup:
    rows: list[Any] = [btn(f"❌ Удалить {ch}", f"delch:{ch}") for ch in db.channels()]
    rows.append(btn("➕ Добавить канал", "adm_ch_add"))
    rows.append(nav("adm_settings"))
    return kb(*rows)

def kb_receipt(pid: int) -> InlineKeyboardMarkup:
    return kb(btn("✅ Одобрить и выдать VPN", f"ok:{pid}"), btn("❌ Отклонить", f"no:{pid}"))

def receipt_caption(pid: int, uid: int, name: str, username: str, plan_title: str, rub: int) -> str:
    uname = f"@{html.escape(username)}" if username else "—"
    return f"💰 <b>Заявка #{pid} · оплата картой</b>\n\n👤 {html.escape(name)} ({uname})\n🆔 <code>{uid}</code>\n💎 Тариф: {html.escape(plan_title)}\n💵 Сумма: <b>{rub} ₽</b>"

def user_card_text(uid: int) -> str:
    row = db.user(uid)
    if not row:
        return screen("👤 Пользователь", "Не найден.")
    rub, stars = db.spent(uid)
    invited, paid, _ = db.ref_stats(uid)
    uname = f"@{html.escape(row['username'])}" if row["username"] else "—"
    flags = []
    if row["banned"]:
        flags.append("🚫 забанен")
    if row["blocked"]:
        flags.append("🔕 заблокировал бота")
    sub = "👑 администратор" if is_admin(uid) else (f"✅ до {fmt_dt(row['sub_until'])} ({days_left(row['sub_until'])} дн.)" if row["sub_until"] > time.time() else "❌ не активна")
    inv_by = f"<code>{row['referred_by']}</code>" if row["referred_by"] else "—"
    return screen("👤 Карточка пользователя", f"🆔 <code>{uid}</code>\n📛 {html.escape(row['name'])} · {uname}\n💎 Подписка: {sub}\n💳 Потрачено: {rub} ₽ · {stars} ⭐\n🎁 Пробный период: {'использован' if row['trial_used'] else 'не использован'}\n👥 Пригласил: {invited} (оплатили {paid}) · пришёл от: {inv_by}\n📅 Регистрация: {fmt_date(row['created_at']) if row['created_at'] else '—'}\n📌 Статус: {', '.join(flags) if flags else 'активен'}")

def kb_user_card(uid: int) -> InlineKeyboardMarkup:
    row = db.user(uid)
    banned = bool(row and row["banned"])
    return kb([btn("➕ 7 дн.", f"u:{uid}:add7"), btn("➕ 30 дн.", f"u:{uid}:add30")], btn("⛔ Отозвать подписку", f"u:{uid}:rev"), btn("✅ Разбанить" if banned else "🚫 Забанить", f"u:{uid}:{'unban' if banned else 'ban'}"), btn("✉️ Написать пользователю", f"u:{uid}:msg"), nav("adm_clients"))

def stats_text() -> str:
    s = db.stats()
    today = db.revenue(start_of_today())
    week = db.revenue(time.time() - 7 * 86400)
    month = db.revenue(time.time() - 30 * 86400)
    total = db.revenue(0)
    conv = f"{s['payers'] / s['users'] * 100:.1f}%" if s["users"] else "—"
    return screen("📊 Статистика", f"👤 Пользователей: <b>{s['users']}</b> (+{s['new_24h']} за 24 ч, +{s['new_7d']} за 7 дн.)\n💎 Активных подписок: <b>{s['active']}</b> · истекают за 3 дня: <b>{s['expiring_3d']}</b>\n🎁 Взяли пробный период: <b>{s['trials']}</b>\n💳 Платящих клиентов: <b>{s['payers']}</b> (конверсия {conv})\n🧾 Чеков на проверке: <b>{s['pending']}</b> · 🚫 в бане: <b>{s['banned']}</b>\n\n<b>Выручка</b> (₽ картой / ⭐ Звёздами)\n▫️ Сегодня: {today[0]} ₽ / {today[1]} ⭐\n▫️ 7 дней: {week[0]} ₽ / {week[1]} ⭐\n▫️ 30 дней: {month[0]} ₽ / {month[1]} ⭐\n▫️ Всего: <b>{total[0]} ₽ / {total[1]} ⭐</b>\n\n👥 Рефералов: <b>{s['refs']}</b> · наград выдано: <b>{s['ref_rewards']}</b>\n🎟 Активаций промокодов: <b>{s['promo_uses']}</b>")

def promos_text() -> str:
    promos = db.list_promos()
    if not promos:
        body = "Промокодов пока нет."
    else:
        lines = []
        for p in promos:
            limit = f"{p['used']}/{p['max_uses']}" if p["max_uses"] else f"{p['used']}/∞"
            exp = f" · до {fmt_date(p['expires_at'])}" if p["expires_at"] else ""
            lines.append(f"▫️ <code>{html.escape(p['code'])}</code> — +{p['days']} дн. · {limit}{exp}")
        body = "\n".join(lines)
    return screen("🎟 Промокоды", body)

def kb_promos() -> InlineKeyboardMarkup:
    rows: list[Any] = [btn(f"❌ Удалить {p['code']}", f"delpromo:{p['code']}") for p in db.list_promos()]
    rows.append(btn("➕ Создать промокод", "adm_promo_add"))
    rows.append(nav("adm_settings"))
    return kb(*rows)

async def show(call: CallbackQuery, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    msg = call.message
    if isinstance(msg, Message):
        try:
            await msg.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return
        except TelegramAPIError:
            pass
    with suppress(TelegramAPIError):
        await call.bot.send_message(call.from_user.id, text, reply_markup=markup)

class CardPayment(StatesGroup):
    waiting_receipt = State()

class PromoState(StatesGroup):
    waiting_code = State()

class SupportState(StatesGroup):
    waiting_message = State()

class Admin(StatesGroup):
    waiting_channel = State()
    waiting_grant = State()
    waiting_broadcast = State()
    waiting_lookup = State()
    waiting_promo = State()
    waiting_reply = State()
    waiting_restore = State()
    waiting_text = State()
    waiting_setting = State()
    waiting_price = State()

user_router = Router(name="user")
admin_router = Router(name="admin")
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

def plain_text(message: Message) -> bool:
    return bool(message.text) and not message.text.startswith("/")

def not_command(message: Message) -> bool:
    return not (message.text or "").startswith("/")

def is_backup_file(message: Message) -> bool:
    doc = message.document
    return bool(doc and (doc.file_name or "").lower().endswith((".sqlite3", ".sqlite", ".db")))

class UserMiddleware(BaseMiddleware):
    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]], event: TelegramObject, data: dict[str, Any]) -> Any:
        RT.last_tg_ok = time.time()
        u = data.get("event_from_user")
        data["is_new_user"] = False
        if u is not None and not u.is_bot:
            try:
                data["is_new_user"] = db.upsert_user(u.id, u.full_name, u.username)
            except Exception:
                log.exception("upsert_user")
        return await handler(event, data)

class GuardMiddleware(BaseMiddleware):
    def __init__(self) -> None:
        self.last: dict[int, float] = {}
    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]], event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        if user is None or is_admin(user.id):
            return await handler(event, data)
        if isinstance(event, Message) and event.successful_payment:
            return await handler(event, data)
        row = db.user(user.id)
        if row and row["banned"]:
            if isinstance(event, CallbackQuery):
                await ack(event, "⛔ Доступ ограничен.", True)
            elif isinstance(event, Message):
                with suppress(TelegramAPIError):
                    await event.answer("⛔ Доступ к боту ограничен.")
            return None
        now = time.monotonic()
        gap = 0.4 if isinstance(event, CallbackQuery) else 0.6
        if now - self.last.get(user.id, 0.0) < gap:
            if isinstance(event, CallbackQuery):
                await ack(event)
            return None
        self.last[user.id] = now
        if len(self.last) > 20000:
            cutoff = now - 60
            self.last = {k: v for k, v in self.last.items() if v > cutoff}
        return await handler(event, data)

@user_router.message(CommandStart())
@user_router.message(Command("menu", "cancel"))
async def cmd_start(message: Message, state: FSMContext, bot: Bot, command: CommandObject, is_new_user: bool = False) -> None:
    await state.clear()
    uid = message.from_user.id
    args = (command.args or "") if command else ""
    if is_new_user and args.startswith("ref_") and args[4:].isdigit():
        inviter = int(args[4:])
        if db.set_referrer(uid, inviter):
            bonus = ref_bonus()
            extra = f"Бонус <b>+{bonus} дн.</b> придёт, когда он оформит подписку." if bonus > 0 else "Спасибо, что делишься ботом!"
            await safe_send(bot, inviter, screen("👥 Новый приглашённый", f"По твоей ссылке зашёл новый пользователь.\n{extra}"), kb(nav()))
    await message.answer(main_text(uid, message.from_user.first_name), reply_markup=kb_main(uid))

@user_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(howto_text(), reply_markup=kb_howto(message.from_user.id))

@user_router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    await message.answer(f"Твой ID: <code>{message.from_user.id}</code>")

@user_router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if is_admin(message.from_user.id):
        await message.answer(admin_text(), reply_markup=kb_admin())

@user_router.callback_query(F.data == "menu")
async def cb_menu(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    uid = call.from_user.id
    await show(call, main_text(uid, call.from_user.first_name), kb_main(uid))
    await ack(call)

@user_router.callback_query(F.data == "howto")
async def cb_howto(call: CallbackQuery) -> None:
    await show(call, howto_text(), kb_howto(call.from_user.id))
    await ack(call)

@user_router.callback_query(F.data.startswith("howto:"))
async def cb_howto_platform(call: CallbackQuery) -> None:
    text = howto_platform_text(call.data.split(":", 1)[1])
    if not text:
        return await ack(call, "Раздел не найден.", True)
    await show(call, text, kb_howto_platform(call.from_user.id))
    await ack(call)

@user_router.callback_query(F.data == "profile")
async def cb_profile(call: CallbackQuery) -> None:
    uid = call.from_user.id
    row = db.user(uid)
    premium = db.is_premium(uid)
    rub, stars = db.spent(uid)
    invited, paid, ref_days = db.ref_stats(uid)
    if is_admin(uid):
        status = "👑 администратор"
    elif premium:
        status = f"✅ до {fmt_dt(row['sub_until'])}\n      осталось <b>{days_left(row['sub_until'])} дн.</b>"
    else:
        status = "❌ не активна"
    text = screen("👤 Мой профиль", f"🆔 Твой ID: <code>{uid}</code>\n\n💎 Подписка: {status}\n💳 Потрачено: {rub} ₽ · {stars} ⭐\n🎁 Пробный период: {'уже использован' if row['trial_used'] else 'доступен — можно взять!'}\n👥 Друзей приглашено: {invited} · оплатили: {paid} · бонус: {ref_days} дн.")
    rows: list[Any] = []
    if premium or is_admin(uid):
        rows.append(btn(button_text("btn_link"), "get_link"))
    if not row["trial_used"]:
        rows.append(btn(button_text("btn_trial"), "trial"))
    rows.append(btn(button_text("btn_renew") if premium else button_text("btn_buy"), "buy_menu"))
    rows.append(nav())
    await show(call, text, kb(*rows))
    await ack(call)

@user_router.callback_query(F.data == "get_link")
async def cb_get_link(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    if not (db.is_premium(uid) or is_admin(uid)):
        return await ack(call, "У тебя нет активной подписки.", True)
    
    main_l = vpn_link()
    if not main_l:
        return await ack(call, "Ссылка пока не настроена. Напиши в поддержку.", True)
    
    sent = await safe_send(bot, uid, screen("🔑 Твой VPN", link_block(main_l)), KB_AFTER_ISSUE)
    await ack(call, "Ссылка отправлена!" if sent else "Не удалось отправить ссылку.", not sent)

@user_router.callback_query(F.data.in_({"trial", "check_trial"}))
async def cb_trial(call: CallbackQuery, bot: Bot) -> None:
    uid = call.from_user.id
    row = db.user(uid)
    if row and row["trial_used"]:
        return await ack(call, "Ты уже использовал пробный период.", True)
    
    days = trial_days()
    missing = await missing_subscriptions(bot, uid)
    
    # ЛОГИКА ОБЯЗАТЕЛЬНОЙ ПОДПИСКИ
    if missing:
        if call.data == "check_trial":
            # Если нажал проверить, но всё еще не подписан
            await show(call, screen("🎁 Пробный период", f"Чтобы получить <b>{days} дн. бесплатно</b>:\n\n<b>1️⃣</b> Подпишись на каналы ниже\n<b>2️⃣</b> Нажми «✅ Я подписался — проверить»"), kb_subscribe(missing))
            return await ack(call, "Ты подписался не на все каналы! Проверь еще раз.", True)
        # Первое нажатие на триал
        await show(call, screen("🎁 Пробный период", f"Чтобы получить <b>{days} дн. бесплатно</b>:\n\n<b>1️⃣</b> Подпишись на каналы ниже\n<b>2️⃣</b> Нажми «✅ Я подписался — проверить»"), kb_subscribe(missing))
        return await ack(call)
        
    # Если каналов нет или на все подписан
    if not db.claim_trial(uid):
        return await ack(call, "Пробный период уже использован.", True)
    until = db.extend(uid, days)
    
    t_l = trial_link()
    if not t_l:
        return await ack(call, "Ссылка для триала не настроена. Напиши в поддержку.", True)
    
    await show(call, screen("✅ Пробный период активирован", f"Доступ открыт до <b>{fmt_dt(until)}</b>\n\n{link_block(t_l)}"), KB_AFTER_ISSUE)
    await ack(call, "Готово!")

@user_router.callback_query(F.data == "buy_menu")
async def cb_buy_menu(call: CallbackQuery) -> None:
    await show(call, plans_text(), kb_plans())
    await ack(call)

@user_router.callback_query(F.data.startswith("plan:"))
async def cb_plan(call: CallbackQuery) -> None:
    key = call.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan:
        return await ack(call, "Тариф не найден.", True)
    await show(call, pay_method_text(plan), kb_pay_method(key))
    await ack(call)

@user_router.callback_query(F.data.startswith("stars:"))
async def cb_pay_stars(call: CallbackQuery, bot: Bot) -> None:
    key = call.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan:
        return await ack(call, "Тариф не найден.", True)
    await bot.send_invoice(chat_id=call.from_user.id, title=f"VPN на {plan['title']}", description="Безлимитный доступ к быстрому VPN.", payload=f"vpn:{key}", provider_token="", currency="XTR", prices=[LabeledPrice(label="VPN", amount=plan["stars"])])
    await ack(call)

@user_router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery) -> None:
    ok = (q.currency == "XTR" and q.invoice_payload.startswith("vpn:") and q.invoice_payload[4:] in PLANS)
    await q.answer(ok=ok, error_message=None if ok else "Тариф недоступен. Попробуй ещё раз.")

async def reward_referral(bot: Bot, invitee: int) -> None:
    res = db.reward_referral(invitee, ref_bonus())
    if not res:
        return
    inviter, days, until = res
    await safe_send(bot, inviter, screen("🎉 Бонус за друга", f"Твой друг оформил подписку — тебе <b>+{days} дн.</b>!\nДоступ до <b>{fmt_dt(until)}</b>"), kb(nav()))

@user_router.message(F.successful_payment)
async def on_success_payment(message: Message, bot: Bot) -> None:
    pay = message.successful_payment
    uid = message.from_user.id
    key = pay.invoice_payload.removeprefix("vpn:")
    plan = PLANS.get(key)
    if not plan:
        log.error("Оплата с неизвестным тарифом: %s (uid=%s)", pay.invoice_payload, uid)
        await notify_admins(bot, f"⚠️ <b>Оплата Stars с неизвестным тарифом!</b>\nuid=<code>{uid}</code>\npayload=<code>{html.escape(pay.invoice_payload)}</code>\ncharge=<code>{html.escape(pay.telegram_payment_charge_id)}</code>")
        await safe_send(bot, uid, "Оплата получена, но тариф не распознан. Напиши в поддержку.")
        return
    if not db.add_stars_payment(uid, key, pay.total_amount, pay.telegram_payment_charge_id):
        return
    until = db.extend(uid, plan["days"])
    await reward_referral(bot, uid)
    
    main_l = vpn_link()
    await safe_send(bot, uid, screen("✅ Оплата прошла успешно", f"Тариф: <b>{plan['title']}</b>\nVPN активен до <b>{fmt_dt(until)}</b>\n\n{link_block(main_l)}"), KB_AFTER_ISSUE)
    await notify_admins(bot, f"⭐ Оплата Stars: {pay.total_amount}⭐, тариф {plan['title']}, <code>{uid}</code> ({html.escape(message.from_user.full_name)})")

@user_router.callback_query(F.data.startswith("card:"))
async def cb_pay_card(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan or not CARD_NUMBER:
        return await ack(call, "Оплата картой недоступна.", True)
    if db.pending_for(call.from_user.id) >= 1:
        return await ack(call, "У тебя уже есть чек на проверке. Дождись ответа.", True)
    await state.set_state(CardPayment.waiting_receipt)
    await state.update_data(plan_key=key)
    await show(call, screen("💳 Оплата картой", f"Тариф: <b>{plan['title']}</b>\nК оплате: <b>{plan['rub']} ₽</b>\n\n📌 <b>Номер карты ({html.escape(CARD_BANK)}):</b>\n<code>{html.escape(CARD_NUMBER)}</code>\n<i>Нажми на номер — он скопируется.</i>\n\n<b>1️⃣</b> Переведи точную сумму на эту карту.\n<b>2️⃣</b> Сделай скриншот чека.\n<b>3️⃣</b> Отправь его сюда, в чат (фото или PDF).\n\n<i>После проверки бот сам выдаст доступ и пришлёт уведомление.</i>"), kb(nav(f"plan:{key}")))
    await ack(call)

@user_router.message(CardPayment.waiting_receipt, F.photo | F.document)
async def on_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    key = data.get("plan_key")
    plan = PLANS.get(key or "")
    if not plan:
        await state.clear()
        return await message.answer("Сессия устарела. Нажми /start")
    if message.photo:
        file_id, file_type = message.photo[-1].file_id, "photo"
    else:
        doc = message.document
        mime = doc.mime_type or ""
        if not (mime.startswith("image/") or mime == "application/pdf"):
            return await message.answer("Пришли чек фото или PDF-файлом.")
        file_id, file_type = doc.file_id, "document"
    if not ADMIN_IDS:
        await state.clear()
        return await message.answer("⚠️ Приём чеков не настроен. Напиши в поддержку.")
    user = message.from_user
    pid = db.create_card_payment(user.id, key, plan["rub"], file_id, file_type)
    await state.clear()
    caption = receipt_caption(pid, user.id, user.full_name, user.username or "", plan["title"], plan["rub"])
    delivered = 0
    for admin_id in ADMIN_IDS:
        try:
            if file_type == "photo":
                await bot.send_photo(admin_id, file_id, caption=caption, reply_markup=kb_receipt(pid))
            else:
                await bot.send_document(admin_id, file_id, caption=caption, reply_markup=kb_receipt(pid))
            delivered += 1
        except TelegramAPIError as e:
            log.warning("Чек #%s не доставлен админу %s: %s", pid, admin_id, e)
    if not delivered:
        await message.answer(screen("⏳ Чек принят", "Чек сохранён и будет проверен вручную. Если ответа долго нет — напиши в поддержку."), reply_markup=kb(btn(button_text("btn_support"), "support"), nav()))
        return
    await message.answer(screen("⏳ Чек на проверке", "Чек отправлен администратору. Обычно это занимает 5–15 минут — я пришлю уведомление, как только всё проверят."), reply_markup=kb(nav()))

@user_router.message(CardPayment.waiting_receipt)
async def on_receipt_invalid(message: Message) -> None:
    await message.answer("Пришли скриншот чека (фото или PDF). Для отмены — /start")

@user_router.callback_query(F.data == "friends")
async def cb_friends(call: CallbackQuery) -> None:
    await show(call, friends_text(call.from_user.id), kb_friends(call.from_user.id))
    await ack(call)

PROMO_MESSAGES = {"not_found": "Такого промокода нет. Проверь написание.", "expired": "Срок действия промокода истёк.", "exhausted": "Промокод уже использован максимальное число раз.", "used": "Ты уже активировал этот промокод."}

@user_router.callback_query(F.data == "promo")
async def cb_promo(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(PromoState.waiting_code)
    await show(call, screen("🎟 Промокод", "Отправь промокод одним сообщением — бонусные дни добавятся к подписке."), kb_cancel("menu"))
    await ack(call)

async def apply_promo(message: Message, state: FSMContext, code: str) -> None:
    uid = message.from_user.id
    now = time.time()
    fails = [t for t in PROMO_FAILS.get(uid, []) if now - t < 600]
    if len(fails) >= 5:
        PROMO_FAILS[uid] = fails
        return await message.answer(screen("🎟 Промокод", "Слишком много неверных попыток. Попробуй через 10 минут."), reply_markup=kb(nav()))
    status, days, until = db.redeem_promo(uid, code)
    if status == "ok":
        await state.clear()
        return await message.answer(screen("✅ Промокод активирован", f"Начислено: <b>+{days} дн.</b>\nДоступ до <b>{fmt_dt(until)}</b>"), reply_markup=kb_get_link())
    if status == "not_found":
        fails.append(now)
        PROMO_FAILS[uid] = fails
    await message.answer(screen("🎟 Промокод", PROMO_MESSAGES.get(status, "Не удалось применить промокод.")), reply_markup=kb_cancel("menu"))

@user_router.message(PromoState.waiting_code, plain_text)
async def on_promo_code(message: Message, state: FSMContext) -> None:
    await apply_promo(message, state, message.text.strip())

@user_router.message(Command("promo"))
async def cmd_promo(message: Message, state: FSMContext, command: CommandObject) -> None:
    if command.args:
        return await apply_promo(message, state, command.args.strip())
    await state.set_state(PromoState.waiting_code)
    await message.answer(screen("🎟 Промокод", "Отправь промокод одним сообщением."), reply_markup=kb_cancel("menu"))

@user_router.callback_query(F.data == "support")
async def cb_support(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, support_text(), kb_support())
    await ack(call)

@user_router.callback_query(F.data == "faq")
async def cb_faq(call: CallbackQuery) -> None:
    await show(call, screen("❓ Частые вопросы", "Выбери свою проблему:"), kb_faq())
    await ack(call)

@user_router.callback_query(F.data.startswith("faq:"))
async def cb_faq_item(call: CallbackQuery) -> None:
    try:
        question, answer = faq_items()[int(call.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        return await ack(call, "Вопрос не найден.", True)
    await show(call, screen(question, answer), kb(btn("✉️ Не помогло — написать оператору", "sup_write"), nav("faq")))
    await ack(call)

@user_router.callback_query(F.data == "sup_write")
async def cb_sup_write(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SupportState.waiting_message)
    await show(call, screen("✉️ Сообщение оператору", "Опиши проблему <b>одним сообщением</b> — можно приложить фото или скриншот.\nОтвет придёт сюда, в этот чат."), kb_cancel("support"))
    await ack(call)

@user_router.message(SupportState.waiting_message, not_command)
async def on_support_message(message: Message, state: FSMContext, bot: Bot) -> None:
    user = message.from_user
    await state.clear()
    if not ADMIN_IDS:
        return await message.answer("Оператор сейчас недоступен. Попробуй написать позже.")
    uname = f"@{html.escape(user.username)}" if user.username else "—"
    header = screen("✉️ Обращение в поддержку", f"👤 {html.escape(user.full_name)} ({uname})\n🆔 <code>{user.id}</code>\n💎 Подписка: {sub_status(user.id)}")
    markup = kb(btn("💬 Ответить", f"sup_reply:{user.id}"), btn("🔍 Карточка", f"u:{user.id}:card"))
    delivered = 0
    for admin_id in ADMIN_IDS:
        if await safe_send(bot, admin_id, header, markup):
            await safe_copy(bot, admin_id, message.chat.id, message.message_id)
            delivered += 1
    if not delivered:
        return await message.answer("Не удалось передать сообщение. Попробуй ещё раз чуть позже.")
    await message.answer(screen("✅ Сообщение отправлено", "Оператор ответит прямо в этом чате."), reply_markup=kb(nav()))

async def mark_done(call: CallbackQuery, note: str) -> None:
    msg = call.message
    if not isinstance(msg, Message):
        return
    with suppress(TelegramAPIError):
        await msg.edit_caption(caption=f"{msg.html_text}\n\n{note}", reply_markup=None)

@admin_router.callback_query(F.data.startswith("ok:"))
async def adm_approve(call: CallbackQuery, bot: Bot) -> None:
    pid = int(call.data.split(":", 1)[1])
    pay = db.payment(pid)
    plan = PLANS.get(pay["plan"]) if pay else None
    if not pay or not plan:
        return await ack(call, "Заявка или тариф не найдены.", True)
    if not db.decide(pid, "approved", call.from_user.id):
        return await ack(call, "Заявка уже обработана.", True)
    uid = pay["uid"]
    until = db.extend(uid, plan["days"])
    await mark_done(call, f"✅ <b>ОДОБРЕНО</b> — {html.escape(call.from_user.full_name)}")
    await reward_referral(bot, uid)
    
    main_l = vpn_link()
    sent = await safe_send(bot, uid, screen("✅ Оплата подтверждена", f"Тариф: <b>{plan['title']}</b>\nVPN активен до <b>{fmt_dt(until)}</b>\n\n{link_block(main_l)}"), KB_AFTER_ISSUE)
    await ack(call, "VPN выдан!" if sent else "Одобрено, но клиенту написать не удалось.", not sent)

@admin_router.callback_query(F.data.startswith("no:"))
async def adm_reject(call: CallbackQuery, bot: Bot) -> None:
    pid = int(call.data.split(":", 1)[1])
    pay = db.payment(pid)
    if not pay:
        return await ack(call, "Заявка не найдена.", True)
    if not db.decide(pid, "rejected", call.from_user.id):
        return await ack(call, "Заявка уже обработана.", True)
    await mark_done(call, f"❌ <b>ОТКЛОНЕНО</b> — {html.escape(call.from_user.full_name)}")
    await safe_send(bot, pay["uid"], screen("❌ Оплата отклонена", "Чек не прошёл проверку. Если это ошибка — напиши в поддержку."), kb(btn(button_text("btn_support"), "support"), nav()))
    await ack(call, "Отклонено.")

@admin_router.callback_query(F.data == "adm_pending")
async def adm_pending(call: CallbackQuery, bot: Bot) -> None:
    rows = db.pending_list(10)
    if not rows:
        return await ack(call, "Чеков на проверке нет 🎉", True)
    await ack(call, f"Отправляю чеков: {len(rows)}")
    for p in rows:
        u = db.user(p["uid"])
        plan = PLANS.get(p["plan"], {"title": p["plan"] or "—", "rub": p["amount"]})
        caption = receipt_caption(p["id"], p["uid"], u["name"] if u else "", u["username"] if u else "", plan["title"], p["amount"])
        try:
            if p["file_type"] == "photo":
                await bot.send_photo(call.from_user.id, p["file_id"], caption=caption, reply_markup=kb_receipt(p["id"]))
            else:
                await bot.send_document(call.from_user.id, p["file_id"], caption=caption, reply_markup=kb_receipt(p["id"]))
        except TelegramAPIError as e:
            log.warning("Не удалось показать чек #%s: %s", p["id"], e)
        await asyncio.sleep(0.1)

@admin_router.callback_query(F.data == "admin")
async def adm_panel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, admin_text(), kb_admin())
    await ack(call)

@admin_router.callback_query(F.data == "adm_stats")
async def adm_stats(call: CallbackQuery) -> None:
    await show(call, stats_text(), kb(nav("admin")))
    await ack(call)

@admin_router.callback_query(F.data == "adm_clients")
async def adm_clients(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, clients_text(), kb_clients())
    await ack(call)

@admin_router.callback_query(F.data == "adm_texts")
async def adm_texts(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, texts_text(), kb_texts())
    await ack(call)

@admin_router.callback_query(F.data.startswith("tx:"))
async def adm_text_open(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    if key not in EDITABLE:
        return await ack(call, "Элемент не найден.", True)
    await state.set_state(Admin.waiting_text)
    await state.update_data(edit_key=key)
    await show(call, edit_item_text(key), kb_edit_item(key))
    await ack(call)

@admin_router.callback_query(F.data.startswith("txr:"))
async def adm_text_reset(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    if key not in EDITABLE:
        return await ack(call, "Элемент не найден.", True)
    db.del_setting(f"txt:{key}")
    await state.clear()
    await show(call, texts_text(), kb_texts())
    await ack(call, "Убрано." if key == "notice" else "Стандартный текст возвращён.")

@admin_router.message(Admin.waiting_text, plain_text)
async def adm_text_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    key = data.get("edit_key")
    field = EDITABLE.get(key or "")
    if not field:
        await state.clear()
        return await message.answer("Сессия устарела. Открой раздел заново.", reply_markup=kb_admin())
    limit = field["limit"]
    if field["kind"] == "button":
        value = " ".join(message.text.split())
        if not value:
            return await message.answer("Текст не может быть пустым. Отправь новый текст кнопки.")
        if len(value) > limit:
            return await message.answer(f"Слишком длинно: {len(value)} из {limit} символов. Сократи и отправь ещё раз.")
    else:
        if len(message.text) > limit:
            return await message.answer(f"Слишком длинно: {len(message.text)} из {limit} символов. Сократи и отправь ещё раз.")
        value = (message.html_text or "").strip()
        if not value:
            return await message.answer("Текст не может быть пустым.")
    db.set_setting(f"txt:{key}", value)
    await state.clear()
    await message.answer(screen("✅ Сохранено", "Новый текст уже виден всем пользователям."), reply_markup=kb(btn("✏️ Изменить что-то ещё", "adm_texts"), btn("👀 Посмотреть меню глазами клиента", "menu"), btn("⬅️ В админ-панель", "admin")))

@admin_router.callback_query(F.data == "adm_settings")
async def adm_settings(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, settings_text(), kb_settings())
    await ack(call)

@admin_router.callback_query(F.data.startswith("st:"))
async def adm_setting_open(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    if key not in SETTING_FIELDS:
        return await ack(call, "Настройка не найдена.", True)
    await state.set_state(Admin.waiting_setting)
    await state.update_data(setting_key=key)
    await show(call, setting_prompt(key), kb_cancel("adm_settings"))
    await ack(call)

@admin_router.message(Admin.waiting_setting, plain_text)
async def adm_setting_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    key = data.get("setting_key")
    field = SETTING_FIELDS.get(key or "")
    if not field:
        await state.clear()
        return await message.answer("Сессия устарела. Открой настройки заново.", reply_markup=kb_admin())
    raw = message.text.strip()
    if field["kind"] == "int":
        if not raw.isdigit() or not field["lo"] <= int(raw) <= field["hi"]:
            return await message.answer(f"Нужно число от {field['lo']} до {field['hi']}. Попробуй ещё раз.")
        value = str(int(raw))
    else:
        if len(raw) < 5 or len(raw) > 3000 or any(ch.isspace() for ch in raw):
            return await message.answer("Ссылка должна быть без пробелов и переносов строк. Скопируй её целиком и отправь ещё раз.")
        value = raw
    db.set_setting(key, value)
    await state.clear()
    await message.answer(screen("✅ Сохранено", f"{field['title']}\nТеперь: {setting_current(key)}"), reply_markup=kb(btn("⚙️ К настройкам", "adm_settings"), btn("⬅️ В админ-панель", "admin")))

@admin_router.callback_query(F.data == "adm_prices")
async def adm_prices(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, prices_text(), kb_prices())
    await ack(call)

@admin_router.callback_query(F.data.startswith("pr:"))
async def adm_price_open(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    if key not in PLANS:
        return await ack(call, "Тариф не найден.", True)
    await state.set_state(Admin.waiting_price)
    await state.update_data(plan_key=key)
    await show(call, price_item_text(key), kb(btn("↩️ Вернуть стандартную цену", f"prr:{key}"), btn("✖️ Отмена", "adm_prices")))
    await ack(call)

@admin_router.callback_query(F.data.startswith("prr:"))
async def adm_price_reset(call: CallbackQuery, state: FSMContext) -> None:
    key = call.data.split(":", 1)[1]
    if key not in PLANS:
        return await ack(call, "Тариф не найден.", True)
    db.del_setting(f"price:{key}")
    apply_plan_overrides()
    await state.clear()
    await show(call, prices_text(), kb_prices())
    await ack(call, "Стандартная цена возвращена.")

@admin_router.message(Admin.waiting_price, plain_text)
async def adm_price_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    key = data.get("plan_key")
    if key not in PLANS:
        await state.clear()
        return await message.answer("Сессия устарела. Открой тарифы заново.", reply_markup=kb_admin())
    parts = message.text.split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return await message.answer("Нужно два числа через пробел: рубли и звёзды. Например: <code>250 150</code>")
    rub, stars = int(parts[0]), int(parts[1])
    if not (1 <= rub <= 100000 and 1 <= stars <= 25000):
        return await message.answer("Рубли — от 1 до 100000, звёзды — от 1 до 25000.")
    db.set_setting(f"price:{key}", f"{rub} {stars}")
    apply_plan_overrides()
    await state.clear()
    await message.answer(prices_text(), reply_markup=kb_prices())

def make_csv(cols: list[str], rows: list[tuple]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")

@admin_router.callback_query(F.data == "adm_export")
async def adm_export(call: CallbackQuery, bot: Bot) -> None:
    await ack(call, "Готовлю файлы…")
    for table in ("payments", "users"):
        cols, rows = db.export_rows(table)
        stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M")
        with suppress(TelegramAPIError):
            await bot.send_document(call.from_user.id, BufferedInputFile(make_csv(cols, rows), filename=f"{table}_{stamp}.csv"), caption=f"📥 {table}: {len(rows)} строк")

# --- УПРАВЛЕНИЕ ОБЯЗАТЕЛЬНЫМИ КАНАЛАМИ ---
@admin_router.callback_query(F.data == "adm_ch")
async def adm_channels(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, channels_text(), kb_admin_channels())
    await ack(call)

@admin_router.callback_query(F.data == "adm_ch_add")
async def adm_ch_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_channel)
    await show(call, screen("➕ Добавить канал", "Отправь @username публичного канала.\n<i>Бот должен быть администратором канала, иначе он не сможет проверять подписку!</i>"), kb_cancel("adm_ch"))
    await ack(call)

@admin_router.message(Admin.waiting_channel, plain_text)
async def adm_ch_add_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = re.sub(r"^(https?://)?t\.me/", "", message.text.strip()).lstrip("@").strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", raw):
        return await message.answer("Не похоже на @username канала. Попробуй ещё раз.")
    ch = f"@{raw}"
    try:
        await bot.get_chat(ch)
        me = await bot.get_chat_member(ch, bot.id)
    except TelegramAPIError as e:
        return await message.answer(f"Не удалось получить канал: {html.escape(str(e))}")
    if me.status not in ("administrator", "creator"):
        return await message.answer("Сделай бота администратором канала — иначе он не сможет проверять подписку.")
    db.add_channel(ch)
    await state.clear()
    await message.answer(channels_text(), reply_markup=kb_admin_channels())

@admin_router.callback_query(F.data.startswith("delch:"))
async def adm_ch_del(call: CallbackQuery) -> None:
    db.remove_channel(call.data.split(":", 1)[1])
    await show(call, channels_text(), kb_admin_channels())
    await ack(call, "Канал удалён.")

@admin_router.callback_query(F.data == "adm_grant")
async def adm_grant(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_grant)
    await show(call, screen("🎁 Выдать / отозвать VPN", "Отправь ID клиента и число дней:\n<code>123456789 30</code>\n\nЕсли дни не указать — выдам 30.\n<code>123456789 0</code> — отозвать подписку."), kb_cancel("adm_clients"))
    await ack(call)

@admin_router.message(Admin.waiting_grant, plain_text)
async def adm_grant_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    parts = message.text.split()
    if not parts or not parts[0].isdigit() or (len(parts) > 1 and not parts[1].isdigit()):
        return await message.answer("Формат: <code>ID ДНИ</code>, например <code>123456789 30</code>")
    uid = int(parts[0])
    days = int(parts[1]) if len(parts) > 1 else 30
    if days > 3650:
        return await message.answer("Максимум 3650 дней.")
    if not db.user(uid):
        return await message.answer("Пользователь не найден — он должен хотя бы раз запустить бота.")
    await state.clear()
    if days == 0:
        db.revoke(uid)
        return await message.answer(f"✅ Подписка {uid} отозвана.", reply_markup=kb_admin())
    until = db.extend(uid, days)
    await message.answer(f"✅ Выдано {days} дн. пользователю {uid} (до {fmt_dt(until)}).", reply_markup=kb_admin())
    sent = await safe_send(bot, uid, screen("🎁 Подарок от администратора", f"Тебе выдан VPN на <b>{days} дн.</b>!"), kb_main(uid))
    if not sent:
        await message.answer("⚠️ Выдано, но написать пользователю не удалось.")

@admin_router.callback_query(F.data == "adm_lookup")
async def adm_lookup(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_lookup)
    await show(call, screen("🔍 Найти клиента", "Отправь числовой ID или @username."), kb_cancel("adm_clients"))
    await ack(call)

@admin_router.message(Admin.waiting_lookup, plain_text)
async def adm_lookup_msg(message: Message, state: FSMContext) -> None:
    row = db.find_user(message.text)
    if not row:
        return await message.answer("Не найден. Пользователь должен хотя бы раз запустить бота. Попробуй ещё раз.")
    await state.clear()
    await message.answer(user_card_text(row["id"]), reply_markup=kb_user_card(row["id"]))

@admin_router.callback_query(F.data.startswith("u:"))
async def adm_user_action(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    try:
        _, uid_s, action = call.data.split(":")
        uid = int(uid_s)
    except ValueError:
        return await ack(call, "Некорректные данные.", True)
    if not db.user(uid):
        return await ack(call, "Пользователь не найден.", True)
    note = None
    if action in ("add7", "add30"):
        days = 7 if action == "add7" else 30
        db.extend(uid, days)
        await safe_send(bot, uid, screen("🎁 Подарок от администратора", f"Тебе выдан VPN на <b>{days} дн.</b>!"), kb_main(uid))
        note = f"Выдано +{days} дн."
    elif action == "rev":
        await show(call, screen("⛔ Отозвать подписку?", f"Клиент <code>{uid}</code> сразу потеряет доступ к VPN.\nЭто действие нельзя отменить кнопкой."), kb(btn("⛔ Да, отозвать", f"u:{uid}:revyes"), btn("✖️ Нет, оставить", f"u:{uid}:card")))
        return await ack(call)
    elif action == "revyes":
        db.revoke(uid)
        note = "Подписка отозвана."
    elif action == "ban":
        if is_admin(uid):
            return await ack(call, "Админа банить нельзя.", True)
        db.set_banned(uid, True)
        note = "Пользователь забанен."
    elif action == "unban":
        db.set_banned(uid, False)
        note = "Пользователь разбанен."
    elif action == "msg":
        await state.set_state(Admin.waiting_reply)
        await state.update_data(reply_to=uid)
        await show(call, screen("✉️ Сообщение пользователю", f"Напиши текст для <code>{uid}</code> — отправлю от имени поддержки."), kb_cancel("admin"))
        return await ack(call)
    await show(call, user_card_text(uid), kb_user_card(uid))
    await ack(call, note)

@admin_router.callback_query(F.data.startswith("sup_reply:"))
async def adm_sup_reply(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    uid = int(call.data.split(":", 1)[1])
    await state.set_state(Admin.waiting_reply)
    await state.update_data(reply_to=uid)
    await safe_send(bot, call.from_user.id, screen("💬 Ответ пользователю", f"Напиши ответ для <code>{uid}</code> — отправлю от имени поддержки."), kb_cancel("admin"))
    await ack(call)

@admin_router.message(Admin.waiting_reply, not_command)
async def adm_reply_send(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    uid = data.get("reply_to")
    await state.clear()
    if not uid:
        return await message.answer("Не знаю, кому отвечать. Открой обращение заново.")
    markup = kb(btn("✉️ Ответить", "sup_write"), nav())
    if message.text:
        sent = await safe_send(bot, uid, screen("💬 Ответ поддержки", html.escape(message.text)), markup)
    else:
        sent = await safe_send(bot, uid, screen("💬 Ответ поддержки", "Сообщение ниже 👇"), markup)
        if sent:
            await safe_copy(bot, uid, message.chat.id, message.message_id)
    await message.answer("✅ Отправлено." if sent else "⚠️ Не доставлено (пользователь заблокировал бота?).", reply_markup=kb(btn("🔍 Карточка", f"u:{uid}:card"), nav("admin")))

@admin_router.callback_query(F.data == "adm_promos")
async def adm_promos(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, promos_text(), kb_promos())
    await ack(call)

@admin_router.callback_query(F.data == "adm_promo_add")
async def adm_promo_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_promo)
    await show(call, screen("➕ Новый промокод", "Отправь: <code>КОД ДНИ [ЛИМИТ] [СРОК_ДЕЙСТВИЯ_В_ДНЯХ]</code>\n\nПример: <code>WELCOME 3 100 30</code>\n→ +3 дня, 100 активаций, действует 30 дней.\n<i>Лимит 0 или не указан — без ограничений.</i>"), kb_cancel("adm_promos"))
    await ack(call)

@admin_router.message(Admin.waiting_promo, plain_text)
async def adm_promo_add_msg(message: Message, state: FSMContext) -> None:
    parts = message.text.split()
    if len(parts) < 2 or not all(p.isdigit() for p in parts[1:4]) or not re.fullmatch(r"[A-Za-z0-9_-]{3,20}", parts[0]):
        return await message.answer("Формат: <code>КОД ДНИ [ЛИМИТ] [СРОК]</code>. Код — 3–20 символов (буквы, цифры, - и _).")
    code = parts[0].upper()
    days = int(parts[1])
    max_uses = int(parts[2]) if len(parts) > 2 else 0
    valid = int(parts[3]) if len(parts) > 3 else 0
    if not 1 <= days <= 365:
        return await message.answer("Дней должно быть от 1 до 365.")
    if not db.create_promo(code, days, max_uses, valid):
        return await message.answer("Такой промокод уже существует.")
    await state.clear()
    await message.answer(promos_text(), reply_markup=kb_promos())

@admin_router.callback_query(F.data.startswith("delpromo:"))
async def adm_promo_del(call: CallbackQuery) -> None:
    db.delete_promo(call.data.split(":", 1)[1])
    await show(call, promos_text(), kb_promos())
    await ack(call, "Промокод удалён.")

@admin_router.callback_query(F.data == "adm_bc")
async def adm_bc(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_broadcast)
    await show(call, screen("📢 Рассылка", "Отправь сообщение для рассылки (текст, фото, видео).\n<i>Перед отправкой покажу предпросмотр и дам выбрать, кому отправить.</i>"), kb_cancel("admin"))
    await ack(call)

@admin_router.message(Admin.waiting_broadcast, not_command)
async def adm_bc_preview(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.update_data(src_chat=message.chat.id, src_msg=message.message_id)
    n_all = len(db.broadcast_ids("all"))
    n_act = len(db.broadcast_ids("active"))
    n_off = len(db.broadcast_ids("inactive"))
    await bot.copy_message(message.chat.id, message.chat.id, message.message_id)
    await message.answer(screen("📢 Предпросмотр", "Выше — как увидят пользователи.\nКому отправляем?"), reply_markup=kb(btn(f"🚀 Всем ({n_all})", "bc_go:all"), btn(f"💎 Только с подпиской ({n_act})", "bc_go:active"), btn(f"💤 Только без подписки ({n_off})", "bc_go:inactive"), btn("✖️ Отмена", "admin")))

@admin_router.callback_query(Admin.waiting_broadcast, F.data.startswith("bc_go:"))
async def adm_bc_go(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    audience = call.data.split(":", 1)[1]
    data = await state.get_data()
    await state.clear()
    if "src_msg" not in data or audience not in ("all", "active", "inactive"):
        return await ack(call, "Ошибка, начни заново.", True)
    await show(call, screen("🚀 Рассылка запущена", "Пришлю отчёт, когда закончу."))
    spawn(run_broadcast(bot, call.from_user.id, data["src_chat"], data["src_msg"], audience))
    await ack(call)

async def run_broadcast(bot: Bot, admin_id: int, src_chat: int, src_msg: int, audience: str) -> None:
    ok = fail = 0
    for uid in db.broadcast_ids(audience):
        if await safe_copy(bot, uid, src_chat, src_msg):
            ok += 1
        else:
            fail += 1
        await asyncio.sleep(0.05)
    await safe_send(bot, admin_id, screen("✅ Рассылка завершена", f"Доставлено: <b>{ok}</b>\nНе доставлено: <b>{fail}</b>"), kb_admin())

async def send_backup(bot: Bot, chat_id: int, *, pin: bool) -> bool:
    if not chat_id:
        return False
    path = os.path.join(tempfile.gettempdir(), BACKUP_FILENAME)
    try:
        changes = db.changes()
        db.snapshot(path)
        info = db.inspect_backup(path) or {}
        msg = await bot.send_document(chat_id, FSInputFile(path, filename=BACKUP_FILENAME), caption=f"💾 Бэкап базы · {fmt_dt(time.time())}\n👤 {info.get('users', '?')} · 💳 {info.get('payments', '?')}", disable_notification=True)
    except Exception as e:
        log.warning("Бэкап не отправлен: %s", e)
        return False
    if pin:
        RT.last_backup_changes = changes
        RT.last_backup_ts = time.time()
        with suppress(TelegramAPIError):
            await bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
        prev, RT.last_backup_msg_id = RT.last_backup_msg_id, msg.message_id
        if prev and prev != msg.message_id:
            try:
                await bot.delete_message(chat_id, prev)
            except TelegramAPIError:
                with suppress(TelegramAPIError):
                    await bot.unpin_chat_message(chat_id, message_id=prev)
    return True

async def startup_backup_check(bot: Bot) -> str:
    if not BACKUP_CHAT_ID:
        return "disabled"
    doc = None
    pinned = None
    try:
        chat = await bot.get_chat(BACKUP_CHAT_ID)
        pinned = getattr(chat, "pinned_message", None)
        doc = getattr(pinned, "document", None) if pinned else None
    except TelegramAPIError as e:
        log.warning("Не удалось прочитать закреп в чате бэкапов: %s", e)
    is_backup = bool(doc and (doc.file_name or "").startswith("vpn_bot_backup"))
    if is_backup:
        RT.last_backup_msg_id = pinned.message_id
    if db.user_count() > 0:
        return "not_needed"
    if not is_backup:
        return "no_backup"
    path = os.path.join(tempfile.gettempdir(), "restore_" + BACKUP_FILENAME)
    try:
        await bot.download(doc.file_id, destination=path)
        if not db.inspect_backup(path):
            return "error"
        db.restore_from(path)
        apply_plan_overrides()
        RT.last_backup_changes = db.changes()
        return "restored"
    except Exception:
        log.exception("Автовосстановление не удалось")
        return "error"

def backup_text() -> str:
    last = fmt_dt(RT.last_backup_ts) if RT.last_backup_ts else "ещё не было"
    where = f"<code>{BACKUP_CHAT_ID}</code>" if BACKUP_CHAT_ID else "не настроен"
    return screen("💾 Бэкап и восстановление", f"Копия базы отправляется в чат {where} после каждой оплаты и раз в {BACKUP_INTERVAL_MIN} мин при изменениях. Свежий файл закреплён в чате. В копию входят и твои тексты, кнопки, цены и ссылка VPN.\n\nПоследний бэкап: <b>{last}</b>\nФайл базы: <code>{html.escape(db.path)}</code>\n\nЕсли база пропала (перезапуск Render), бот восстановится сам. Если нет — перешли ему файл бэкапа.")

@admin_router.callback_query(F.data == "adm_backup")
async def adm_backup(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(call, backup_text(), kb(btn("💾 Сделать бэкап сейчас", "backup_now"), btn("♻️ Восстановить из файла", "restore"), nav("admin")))
    await ack(call)

@admin_router.callback_query(F.data == "backup_now")
async def adm_backup_now(call: CallbackQuery, bot: Bot) -> None:
    await ack(call, "Делаю бэкап…")
    ok = await send_backup(bot, BACKUP_CHAT_ID, pin=True) if BACKUP_CHAT_ID else False
    if call.from_user.id != BACKUP_CHAT_ID:
        ok = await send_backup(bot, call.from_user.id, pin=False) or ok
    await safe_send(bot, call.from_user.id, "✅ Бэкап отправлен." if ok else "⚠️ Не удалось отправить бэкап.")

@admin_router.callback_query(F.data == "restore")
async def adm_restore(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Admin.waiting_restore)
    await show(call, screen("♻️ Восстановление", "Пришли файл бэкапа (<code>vpn_bot_backup.sqlite3</code>).\n<b>⚠️ Текущая база будет заменена.</b> Перед заменой я покажу, что внутри файла."), kb_cancel("adm_backup"))
    await ack(call)

async def handle_backup_upload(message: Message, state: FSMContext, bot: Bot) -> None:
    doc = message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        return await message.answer("Файл слишком большой (лимит скачивания ботом — 20 МБ).")
    path = os.path.join(tempfile.gettempdir(), f"upload_{message.from_user.id}.sqlite3")
    try:
        await bot.download(doc.file_id, destination=path)
    except TelegramAPIError as e:
        return await message.answer(f"Не удалось скачать файл: {html.escape(str(e))}")
    info = db.inspect_backup(path)
    if not info:
        return await message.answer("❌ Это не похоже на бэкап базы бота.")
    await state.set_state(Admin.waiting_restore)
    await state.update_data(restore_path=path)
    await message.answer(screen("♻️ Подтверди восстановление", f"В файле: <b>{info.get('users', '?')}</b> пользователей, <b>{info.get('payments', '?')}</b> платежей.\n\nНажми кнопку, чтобы заменить текущую базу. Это действие необратимо."), reply_markup=kb(btn("♻️ Да, восстановить", "restore_go"), btn("✖️ Отмена", "adm_backup")))

@admin_router.message(Admin.waiting_restore, is_backup_file)
async def on_backup_upload(message: Message, state: FSMContext, bot: Bot) -> None:
    await handle_backup_upload(message, state, bot)

@admin_router.callback_query(F.data == "restore_go")
async def adm_restore_go(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    path = data.get("restore_path")
    await state.clear()
    if not path or not os.path.exists(path):
        return await ack(call, "Файл потерян. Загрузи его заново.", True)
    try:
        db.restore_from(path)
        apply_plan_overrides()
        await ack(call, "База восстановлена!", True)
        await safe_send(bot, call.from_user.id, screen("✅ Успех", "База данных успешно восстановлена из файла."), kb_admin())
    except Exception as e:
        log.exception("Ошибка восстановления")
        await ack(call, f"Ошибка: {e}", True)

async def on_startup(bot: Bot) -> None:
    log.info("Бот запускается...")
    try:
        me = await bot.get_me()
        RT.bot_username = me.username or ""
    except Exception as e:
        log.error(f"Не удалось получить данные бота: {e}")
    res = await startup_backup_check(bot)
    if res == "restored":
        await notify_admins(bot, "♻️ <b>База данных автоматически восстановлена из бэкапа!</b>")
    if NOTIFY_START:
        text = screen("🚀 Бот запущен", f"Версия: <b>{VERSION}</b>\nБаза: <code>{html.escape(db.path)}</code>\nПользователей: <b>{db.user_count()}</b>")
        await notify_admins(bot, text, kb_admin())
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="help", description="Инструкция"),
            BotCommand(command="menu", description="Вернуться в меню"),
            BotCommand(command="admin", description="Админ-панель"),
            BotCommand(command="myid", description="Мой ID"),
        ])
        for admin_id in ADMIN_IDS:
            with suppress(Exception):
                await bot.set_my_commands([
                    BotCommand(command="admin", description="Админ-панель"),
                    BotCommand(command="start", description="Главное меню"),
                ], scope=BotCommandScopeChat(chat_id=admin_id))
    except Exception as e:
        log.warning(f"Не удалось установить команды: {e}")

async def on_shutdown(bot: Bot) -> None:
    log.info("Бот выключается...")
    if BACKUP_CHAT_ID:
        with suppress(Exception):
            await send_backup(bot, BACKUP_CHAT_ID, pin=True)

async def global_error_handler(event: ErrorEvent) -> None:
    log.error(f"Ошибка: {event.exception}", exc_info=event.exception)
    if isinstance(event.exception, TelegramUnauthorizedError):
        log.critical("НЕВЕРНЫЙ ТОКЕН БОТА. Проверьте BOT_TOKEN.")
        return
    err_str = str(event.exception)
    now = time.time()
    if now - RT.last_error_report.get(err_str, 0) > 600:
        RT.last_error_report[err_str] = now
        for admin_id in ADMIN_IDS:
            with suppress(Exception):
                await event.update.bot.send_message(admin_id, f"⚠️ <b>Ошибка в боте</b>\n<code>{html.escape(err_str[:500])}</code>")

async def health_check(request: web.Request) -> web.Response:
    status = 200 if db.ping() else 500
    return web.Response(text=f"OK. Uptime: {int(time.time() - RT.started)}s. Users: {db.user_count()}", status=status)

async def start_web_server() -> None:
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info(f"Web-сервер запущен на порту {PORT}")

async def self_ping_loop() -> None:
    """Пингует сам себя каждые 8 минут, чтобы Render не засыпал."""
    url = PUBLIC_URL
    if not url:
        log.warning("⚠️ PUBLIC_URL (RENDER_EXTERNAL_URL) не задан! Самопинг отключен.")
        return

    url = url.rstrip("/") + "/health"
    await asyncio.sleep(60)

    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=10) as resp:
                    if resp.status == 200:
                        log.info("💓 Самопинг успешен. Бот бодрствует.")
                    else:
                        log.warning(f"⚠️ Самопинг вернул код {resp.status}")
        except Exception as e:
            log.warning(f"⚠️ Ошибка самопинга: {e}")
        
        await asyncio.sleep(8 * 60)

async def main() -> None:
    if not BOT_TOKEN:
        log.critical("BOT_TOKEN не задан! Бот не может запуститься.")
        return
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS не заданы! Никто не сможет управлять ботом.")
    
    spawn(start_web_server())
    spawn(self_ping_loop())
    
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    
    dp.message.middleware(UserMiddleware())
    dp.callback_query.middleware(UserMiddleware())
    dp.message.middleware(GuardMiddleware())
    dp.callback_query.middleware(GuardMiddleware())
    
    dp.include_router(admin_router)
    dp.include_router(user_router)
    
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    dp.errors.register(global_error_handler)
    
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Запуск polling...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Бот остановлен вручную.")
    except Exception as e:
        log.critical(f"Критическая ошибка при запуске: {e}", exc_info=True)
