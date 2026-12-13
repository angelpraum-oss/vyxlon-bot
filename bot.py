"""
Telegram-бот: фото / стикеры / видео / ИИ-чат.   Python 3.10+, aiogram 3.7+

Переменные окружения:
  BOT_TOKEN          токен от @BotFather (обязательно, в коде НЕ хранить)
  ADMIN_IDS          числовые ID админов через запятую (свой ID — команда /myid)
  ADMIN_USERNAMES    запасной вариант: юзернеймы админов (менее надёжно, чем ID)
  POLLINATIONS_KEY   ключ с enter.pollinations.ai. Без него бот работает в бесплатном
                     режиме: очередь, малый размер картинок, нет видео
  IMAGE_MODEL / TEXT_MODEL / VIDEO_MODEL / VIDEO_SECONDS   необязательно
  SUPPORT_USERNAME, DATA_DIR, PORT                         необязательно
"""
import asyncio
import html
import io
import json
import logging
import math
import os
import random
import re
import time
from collections import deque
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.chat_action import ChatActionSender
from aiogram.utils.keyboard import InlineKeyboardBuilder
from PIL import Image, ImageOps

# ================= НАСТРОЙКИ =================
def _env_list(name: str, default: str = "") -> list[str]:
    return [x.strip().lstrip("@") for x in os.getenv(name, default).split(",") if x.strip()]


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "Vyx1on")
ADMIN_IDS = {int(x) for x in _env_list("ADMIN_IDS") if x.isdigit()}
ADMIN_USERNAMES = {x.lower() for x in _env_list("ADMIN_USERNAMES", "Vyx1on,zmvmn")}

DATA_DIR = os.getenv("DATA_DIR", ".")
DB_FILE = os.path.join(DATA_DIR, "users_db.json")

POLLINATIONS_KEY = os.getenv("POLLINATIONS_KEY", "")
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "flux")
TEXT_MODEL = os.getenv("TEXT_MODEL", "openai")
VIDEO_MODEL = os.getenv("VIDEO_MODEL", "seedance")
VIDEO_SECONDS = int(os.getenv("VIDEO_SECONDS", "5"))  # seedance: 2-10, veo: 4/6/8

BONUS_PER_CHANNEL = 5
BASE_PHOTO = 3
BASE_VIDEO = 3
BASE_AI = 5
DAILY_LIMITS = True        # True — лимиты обновляются каждый день; False — как раньше, навсегда
PRICE_STARS = 100
PREMIUM_DAYS = 15

KEYED = bool(POLLINATIONS_KEY)
VIDEO_ENABLED = KEYED
GEN_BASE = "https://gen.pollinations.ai"
FREE_IMAGE_GAP = 47        # бесплатный API: не чаще 1 картинки в 45 с (на весь IP)
FREE_TEXT_GAP = 32         # и 1 текста в 30 с
MAX_QUEUE = 4              # макс. людей в очереди бесплатного режима
MAX_PARALLEL = 3           # одновременных генераций с ключом
SUB_TTL = 60               # кэш проверки подписок, сек
# =============================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("bot")

bot: Bot = None  # type: ignore  # создаётся в main()
http: aiohttp.ClientSession = None  # type: ignore
dp = Dispatcher()
dp.message.filter(F.chat.type == "private")


# ================= БАЗА =================
def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


class Storage:
    """JSON-файл с атомарной записью и отложенным сохранением."""

    def __init__(self, path: str):
        self.path = path
        self.data: dict = {"users": {}, "channels": [], "payments": []}
        self.dirty = False
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.data.update(json.load(f))
            except (OSError, ValueError):
                log.exception("Не прочитал %s — сохраняю как .broken и начинаю с чистой базы", self.path)
                try:
                    os.replace(self.path, self.path + ".broken")
                except OSError:
                    pass
        for key, default in (("users", {}), ("channels", []), ("payments", [])):
            self.data.setdefault(key, default)

    def mark(self):
        self.dirty = True

    def _write(self, payload: str):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, self.path)

    def flush(self):
        if self.dirty:
            self.dirty = False
            self._write(json.dumps(self.data, ensure_ascii=False))

    async def autosave(self, every: int = 10):
        while True:
            await asyncio.sleep(every)
            if self.dirty:
                self.dirty = False
                payload = json.dumps(self.data, ensure_ascii=False)
                try:
                    await asyncio.to_thread(self._write, payload)
                except OSError:
                    self.dirty = True
                    log.exception("Не удалось сохранить базу")


storage = Storage(DB_FILE)


def _new_user() -> dict:
    now = time.time()
    return {
        "photo_used": 0, "video_used": 0, "ai_used": 0, "premium_until": 0,
        "awaiting": None, "day": today(), "first_seen": now, "last_seen": now,
        "username": "", "name": "", "blocked": False,
    }


def touch(tg_user) -> dict:
    """Находит/создаёт пользователя, обновляет профиль и сбрасывает дневные лимиты."""
    key = str(tg_user.id)
    u = storage.data["users"].setdefault(key, _new_user())
    for k, v in _new_user().items():
        u.setdefault(k, v)
    u["username"] = tg_user.username or ""
    u["name"] = tg_user.full_name
    u["last_seen"] = time.time()
    u["blocked"] = False
    if DAILY_LIMITS and u["day"] != today():
        u["day"] = today()
        u["photo_used"] = u["video_used"] = u["ai_used"] = 0
    storage.mark()
    return u


def is_admin(tg_user) -> bool:
    return tg_user.id in ADMIN_IDS or (tg_user.username or "").lower() in ADMIN_USERNAMES


def is_premium(user: dict) -> bool:
    return user.get("premium_until", 0) > time.time()


def unlimited(tg_user, user: dict) -> bool:
    return is_admin(tg_user) or is_premium(user)


COUNTER = {"photo": "photo", "sticker": "photo", "video": "video", "ai": "ai"}
BASE = {"photo": BASE_PHOTO, "video": BASE_VIDEO, "ai": BASE_AI}


def quota_left(user: dict, kind: str, subs: int) -> int:
    c = COUNTER[kind]
    return max(0, BASE[c] + subs * BONUS_PER_CHANNEL - user.get(f"{c}_used", 0))


# ================= ПОДПИСКИ =================
_sub_cache: dict[int, tuple[float, list[bool]]] = {}


async def _is_member(ch: str, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(chat_id=ch, user_id=user_id)
    except TelegramAPIError as e:
        log.warning("Не могу проверить подписку на %s (бот — админ канала?): %s", ch, e)
        return False
    return m.status in ("member", "administrator", "creator") or (
        m.status == "restricted" and getattr(m, "is_member", False)
    )


async def sub_status(user_id: int, force: bool = False) -> list[bool]:
    """Список True/False по каждому обязательному каналу (с кэшем)."""
    channels = list(storage.data["channels"])
    if not channels:
        return []
    hit = _sub_cache.get(user_id)
    if hit and not force and time.time() - hit[0] < SUB_TTL and len(hit[1]) == len(channels):
        return hit[1]
    result = list(await asyncio.gather(*(_is_member(ch, user_id) for ch in channels)))
    if len(_sub_cache) > 5000:
        _sub_cache.clear()
    _sub_cache[user_id] = (time.time(), result)
    return result


# ================= ПРОВАЙДЕР ГЕНЕРАЦИИ =================
class ProviderError(Exception):
    """Текст ошибки можно безопасно показать пользователю."""


class Throttle:
    """Очередь с минимальным интервалом — для бесплатного API (лимит на IP)."""

    def __init__(self, gap: float):
        self.gap = gap
        self.queued = 0
        self._lock = asyncio.Lock()
        self._last = 0.0

    def eta(self) -> int:
        ahead = self.queued + (1 if self._lock.locked() else 0)
        return int(max(0.0, self._last + self.gap - time.monotonic()) + ahead * self.gap)

    async def __aenter__(self):
        self.queued += 1
        try:
            await self._lock.acquire()
        finally:
            self.queued -= 1
        try:
            wait = self._last + self.gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        except BaseException:
            self._lock.release()
            raise

    async def __aexit__(self, *exc):
        self._last = time.monotonic()
        self._lock.release()


image_gate = Throttle(FREE_IMAGE_GAP)
text_gate = Throttle(FREE_TEXT_GAP)
gen_sem = asyncio.Semaphore(MAX_PARALLEL)


def _auth() -> dict:
    return {"Authorization": f"Bearer {POLLINATIONS_KEY}"} if KEYED else {}


def _retry_after(resp) -> int:
    try:
        return max(1, min(int(resp.headers.get("Retry-After", "30")), 60))
    except ValueError:
        return 30


async def _fetch(url: str, *, method: str = "GET", json_body=None, timeout: int = 120) -> tuple[bytes, str]:
    t = aiohttp.ClientTimeout(total=timeout)
    for attempt in range(2):
        try:
            async with http.request(method, url, headers=_auth(), json=json_body, timeout=t) as r:
                if r.status == 402:
                    if KEYED:
                        log.error("Pollinations: 402 — похоже, закончились кредиты (pollen)")
                        raise ProviderError("Сервис генерации временно недоступен.")
                    if attempt == 0:  # бесплатный лимит по IP — ждём и повторяем один раз
                        await asyncio.sleep(_retry_after(r) + 1)
                        continue
                    raise ProviderError("Бесплатный сервер сейчас перегружен, попробуй через минуту.")
                if r.status != 200:
                    log.warning("Провайдер ответил %s на %s", r.status, url.split("?")[0][:80])
                    raise ProviderError("Сервер генерации сейчас недоступен, попробуй позже.")
                return await r.read(), r.headers.get("Content-Type", "")
        except asyncio.TimeoutError:
            raise ProviderError("Сервер слишком долго отвечал, попробуй ещё раз.")
        except aiohttp.ClientError:
            log.exception("Сетевая ошибка")
            raise ProviderError("Нет связи с сервером генерации.")
    raise ProviderError("Сервер перегружен, попробуй через минуту.")


async def chat(messages: list[dict], timeout: int = 60) -> str:
    url = f"{GEN_BASE}/v1/chat/completions" if KEYED else "https://text.pollinations.ai/openai"
    raw, _ = await _fetch(url, method="POST", json_body={"model": TEXT_MODEL, "messages": messages}, timeout=timeout)
    try:
        text = json.loads(raw)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError("Нейросеть вернула непонятный ответ, попробуй ещё раз.")
    text = (text or "").strip()
    if not text:
        raise ProviderError("Нейросеть вернула пустой ответ, попробуй переформулировать.")
    return text


STYLES = {
    "sticker": "die-cut vector sticker, isolated on solid white background, thick white border, cute, {p}",
    "logo": "3D gaming logo, esports avatar, neon glowing, epic cinematic lighting, {p}",
    "avatar": "profile picture, avatar, masterpiece, best quality, ultra-detailed, cinematic lighting, {p}",
    "photo": "masterpiece, best quality, ultra-detailed, 8k resolution, cinematic lighting, {p}",
}
LOGO_RE = re.compile(r"\b(логотип\w*|лого|эмблем\w*|иконк\w*|бот|бота|logo|icon)\b", re.I)
AVATAR_RE = re.compile(r"\b(аватар\w*|аву|авка|avatar)\b", re.I)


def pick_style(prompt: str, kind: str) -> str:
    if kind == "sticker":
        return "sticker"
    if LOGO_RE.search(prompt):
        return "logo"
    if AVATAR_RE.search(prompt):
        return "avatar"
    return "photo"


async def to_english(text: str) -> str:
    """Генераторы картинок лучше понимают английский. Работает только с ключом (в бесплатном режиме лимит на текст)."""
    if not KEYED or text.isascii():
        return text
    try:
        out = await chat([
            {"role": "system", "content": "Translate the user's image idea into one vivid English prompt for an image "
                                          "generator (max 50 words). Keep names and nicknames exactly as written. "
                                          "Output only the prompt."},
            {"role": "user", "content": text},
        ], timeout=30)
    except ProviderError:
        return text
    out = out.strip().strip('"')
    return out[:400] if len(out) > 3 else text


def _postprocess(raw: bytes, sticker: bool, crop_px: int) -> bytes:
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:
        raise ProviderError("Сервер вернул битую картинку, попробуй ещё раз.")
    if crop_px and img.height > crop_px * 4:  # срезаем полосу с логотипом бесплатного API
        img = img.crop((0, 0, img.width, img.height - crop_px))
    out = io.BytesIO()
    if sticker:
        img = ImageOps.contain(img.convert("RGBA"), (512, 512), Image.Resampling.LANCZOS)
        for q in (92, 80, 68, 55):  # лимит стикера в Telegram — 512 КБ
            out = io.BytesIO()
            img.save(out, "WEBP", quality=q)
            if out.tell() <= 500_000:
                break
    else:
        img.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


async def generate_image(prompt: str, kind: str) -> bytes:
    style = pick_style(prompt, kind)
    full = STYLES[style].format(p=await to_english(prompt))[:700]
    if KEYED:
        w = h = 1024
        crop = 0
        base = f"{GEN_BASE}/image/{quote(full, safe='')}?model={IMAGE_MODEL}&"
    else:  # бесплатный API: максимум 768x768 по площади + логотип снизу
        w, h = (704, 736) if style == "photo" else (512, 544)
        crop = 32
        base = f"https://image.pollinations.ai/prompt/{quote(full, safe='')}?"
    url = f"{base}width={w}&height={h}&seed={random.randint(1, 2_000_000_000)}&safe=true&nologo=true"
    async with (gen_sem if KEYED else image_gate):
        raw, ctype = await _fetch(url, timeout=120)
    if not ctype.startswith("image/"):
        raise ProviderError("Не получилось создать картинку, попробуй другое описание.")
    return await asyncio.to_thread(_postprocess, raw, kind == "sticker", crop)


async def generate_video(prompt: str) -> bytes:
    url = (f"{GEN_BASE}/video/{quote(prompt, safe='')}?model={VIDEO_MODEL}"
           f"&duration={VIDEO_SECONDS}&aspectRatio=16:9")
    async with gen_sem:
        raw, ctype = await _fetch(url, timeout=300)
    if "video" not in ctype and raw[4:8] != b"ftyp":
        raise ProviderError("Видео не получилось, попробуй другое описание.")
    return raw


# ================= ТЕКСТ =================
CODE_RE = re.compile(r"```[\w+#-]*\n?(.*?)```", re.S)


def _inline(t: str) -> str:
    t = html.escape(t, quote=False)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)


def md_to_html(text: str) -> str:
    """Безопасно превращает markdown-ответ ИИ в HTML для Telegram."""
    parts, last = [], 0
    for m in CODE_RE.finditer(text):
        parts.append(_inline(text[last:m.start()]))
        parts.append(f"<pre>{html.escape(m.group(1).strip(), quote=False)}</pre>")
        last = m.end()
    parts.append(_inline(text[last:]))
    return "".join(parts)


def split_text(text: str, limit: int = 3000) -> list[str]:
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


SYSTEM_PROMPT = (
    "Ты — умный и дружелюбный ИИ-помощник в Telegram. Отвечай на языке пользователя, чётко и по делу. "
    "Если просят код — давай рабочий код в блоках ```язык```."
)
HISTORY: dict[int, deque] = {}
BUSY: set[int] = set()


def history(uid: int) -> deque:
    if uid not in HISTORY and len(HISTORY) > 2000:
        HISTORY.pop(next(iter(HISTORY)))
    return HISTORY.setdefault(uid, deque(maxlen=8))


# ================= ИНТЕРФЕЙС =================
def main_menu(tg_user):
    kb = InlineKeyboardBuilder()
    kb.button(text="🖼 Создать фото", callback_data="menu_photo")
    kb.button(text="🎨 Стикер", callback_data="menu_sticker")
    if VIDEO_ENABLED:
        kb.button(text="🎬 Создать видео", callback_data="menu_video")
    kb.button(text="🧠 Вопрос ИИ", callback_data="menu_ai")
    kb.button(text="👤 Профиль", callback_data="menu_profile")
    kb.button(text="💎 Премиум", callback_data="menu_buy")
    kb.button(text="🎁 Бонусы за подписку", callback_data="menu_subs")
    kb.button(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")
    rows = [2, 2 if VIDEO_ENABLED else 1, 2, 1, 1]
    if is_admin(tg_user):
        kb.button(text="⚙️ Админ-панель", callback_data="admin_panel")
        rows.append(1)
    kb.adjust(*rows)
    return kb.as_markup()


def cancel_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="🏠 В меню", callback_data="back_menu")
    return kb.as_markup()


def result_kb(kind: str):
    kb = InlineKeyboardBuilder()
    if kind == "ai":
        kb.button(text="🧹 Новый диалог", callback_data="ai_reset")
    kb.button(text="🏠 Меню", callback_data="back_menu")
    kb.adjust(2)
    return kb.as_markup()


def limit_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text=f"💎 Премиум за {PRICE_STARS} ⭐", callback_data="menu_buy")
    kb.button(text="🏠 Меню", callback_data="back_menu")
    kb.adjust(1)
    return kb.as_markup()


def subs_text(status: list[bool]) -> str:
    lines = [f"🎁 <b>Подпишись на все каналы</b> — откроется доступ и +{BONUS_PER_CHANNEL} к лимитам за каждый:\n"]
    for ch, ok in zip(storage.data["channels"], status):
        lines.append(f"{'✅' if ok else '❌'} {html.escape(ch)}")
    return "\n".join(lines)


def subs_keyboard(status: list[bool]):
    kb = InlineKeyboardBuilder()
    for idx, ch in enumerate(storage.data["channels"], 1):
        kb.button(text=f"📢 Канал #{idx} ({ch})", url=f"https://t.me/{ch.lstrip('@')}")
    kb.button(text="✅ Проверить подписку", callback_data="check_subs")
    kb.button(text="🏠 В меню", callback_data="back_menu")
    kb.adjust(1)
    return kb.as_markup()


def admin_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить канал", callback_data="admin_add_ch")
    kb.button(text="➖ Удалить канал", callback_data="admin_del_ch")
    kb.button(text="📋 Список каналов", callback_data="admin_list_ch")
    kb.button(text="📊 Статистика", callback_data="admin_stats")
    kb.button(text="📢 Рассылка", callback_data="admin_broadcast")
    kb.button(text="🏠 В меню", callback_data="back_menu")
    kb.adjust(2, 2, 1, 1)
    return kb.as_markup()


async def stats_text(tg_user, user: dict) -> str:
    if is_admin(tg_user):
        return "👑 <b>Статус:</b> администратор\n♾ Лимиты: безлимит"
    if is_premium(user):
        left = math.ceil((user["premium_until"] - time.time()) / 86400)
        return f"💎 <b>Статус:</b> Премиум (ещё {left} дн.)\n♾ Лимиты: безлимит"
    status = await sub_status(tg_user.id)
    if not all(status):
        return "⚠️ <b>Статус:</b> доступ закрыт\nПодпишись на каналы в «🎁 Бонусы за подписку»."
    n = sum(status)
    parts = [f"📸 Фото: {quota_left(user, 'photo', n)}"]
    if VIDEO_ENABLED:
        parts.append(f"🎬 Видео: {quota_left(user, 'video', n)}")
    parts.append(f"🧠 ИИ: {quota_left(user, 'ai', n)}")
    tail = "\n🔄 Лимиты обновляются каждый день" if DAILY_LIMITS else ""
    return "🆓 <b>Статус:</b> базовый\n" + " | ".join(parts) + tail


async def edit_or_send(call: CallbackQuery, text: str, markup=None):
    if isinstance(call.message, Message):
        try:
            await call.message.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
    await bot.send_message(call.from_user.id, text, reply_markup=markup)


async def show_menu(call: CallbackQuery, user: dict, title: str):
    stats = await stats_text(call.from_user, user)
    await edit_or_send(call, f"{title}\n\n{stats}", main_menu(call.from_user))


PROMPTS = {
    "photo": "🖼 <b>Фото</b>\nОпиши, что нарисовать. Слова «аватарка» или «логотип» подберут нужный стиль.",
    "sticker": "🎨 <b>Стикер</b>\nОпиши, что должно быть на стикере.",
    "video": "🎬 <b>Видео</b>\nОпиши сцену — что происходит и как выглядит.",
    "ai": "🧠 <b>ИИ</b>\nПиши вопрос, задачу или проси написать код. Я помню последние сообщения диалога.",
}
WORKING = {
    "photo": "⏳ Рисую…", "sticker": "⏳ Делаю стикер…",
    "video": "⏳ Рендерю видео — это займёт 1–3 минуты…", "ai": "🧠 Думаю…",
}


# ================= КОМАНДЫ И МЕНЮ =================
@dp.message(Command("start", "menu"))
async def cmd_start(message: Message):
    user = touch(message.from_user)
    user["awaiting"] = None
    stats = await stats_text(message.from_user, user)
    name = html.escape(message.from_user.first_name or "друг")
    await message.answer(f"👋 <b>Привет, {name}!</b>\n\n{stats}\n\n<i>Выбирай действие:</i>",
                         reply_markup=main_menu(message.from_user))


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    user = touch(message.from_user)
    user["awaiting"] = None
    await message.answer("Отменено.", reply_markup=main_menu(message.from_user))


@dp.message(Command("help"))
async def cmd_help(message: Message):
    touch(message.from_user)
    await message.answer(
        "Я рисую фото и стикеры, отвечаю на вопросы и пишу код.\n"
        "Выбери режим в меню и присылай описания — режим держится, пока не нажмёшь «🏠 Меню».\n\n"
        "/menu — меню\n/cancel — выйти из режима\n/myid — твой Telegram ID",
        reply_markup=main_menu(message.from_user))


@dp.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"Твой ID: <code>{message.from_user.id}</code>")


@dp.callback_query(F.data == "back_menu")
async def back_menu(call: CallbackQuery):
    user = touch(call.from_user)
    user["awaiting"] = None
    await show_menu(call, user, "Главное меню:")
    await call.answer()


@dp.callback_query(F.data == "menu_profile")
async def profile(call: CallbackQuery):
    user = touch(call.from_user)
    await show_menu(call, user, f"👤 <b>Твой профиль</b>\nID: <code>{call.from_user.id}</code>")
    await call.answer()


@dp.callback_query(F.data == "ai_reset")
async def ai_reset(call: CallbackQuery):
    HISTORY.pop(call.from_user.id, None)
    await call.answer("Диалог очищен 🧹")


@dp.callback_query(F.data == "menu_buy")
async def buy(call: CallbackQuery):
    await call.message.answer_invoice(
        title=f"Премиум на {PREMIUM_DAYS} дней",
        description="Безлимит на фото, стикеры, видео и вопросы ИИ. Дни суммируются при повторной покупке.",
        payload=f"premium_{PREMIUM_DAYS}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="Премиум", amount=PRICE_STARS)],
    )
    await call.answer()


@dp.callback_query(F.data == "menu_subs")
async def menu_subs(call: CallbackQuery):
    touch(call.from_user)
    if not storage.data["channels"]:
        await call.answer("Сейчас нет каналов для бонусов.", show_alert=True)
        return
    status = await sub_status(call.from_user.id, force=True)
    await edit_or_send(call, subs_text(status), subs_keyboard(status))
    await call.answer()


@dp.callback_query(F.data == "check_subs")
async def check_subs_btn(call: CallbackQuery):
    user = touch(call.from_user)
    status = await sub_status(call.from_user.id, force=True)
    if all(status):
        await show_menu(call, user, "✅ Подписки подтверждены!")
        await call.answer("Готово!")
    else:
        await edit_or_send(call, subs_text(status), subs_keyboard(status))
        await call.answer("Подписка есть не на все каналы", show_alert=True)


@dp.callback_query(F.data.in_({"menu_photo", "menu_sticker", "menu_video", "menu_ai"}))
async def enter_mode(call: CallbackQuery):
    user = touch(call.from_user)
    kind = call.data.removeprefix("menu_")
    if kind == "video" and not VIDEO_ENABLED:
        await call.answer("🎬 Видео сейчас недоступно.", show_alert=True)
        return
    if not unlimited(call.from_user, user):
        status = await sub_status(call.from_user.id)
        if not all(status):
            await edit_or_send(call, subs_text(status), subs_keyboard(status))
            await call.answer()
            return
    user["awaiting"] = kind
    await edit_or_send(call, PROMPTS[kind], cancel_menu())
    await call.answer()


# ================= АДМИНКА =================
def _admin_only(call: CallbackQuery) -> bool:
    return is_admin(call.from_user)


@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    await edit_or_send(call, "⚙️ <b>Админ-панель</b>", admin_menu())
    await call.answer()


@dp.callback_query(F.data == "admin_list_ch")
async def admin_list(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    chans = storage.data["channels"]
    text = "📋 <b>Каналы:</b>\n" + ("\n".join(html.escape(c) for c in chans) if chans else "пусто")
    await edit_or_send(call, text, admin_menu())
    await call.answer()


@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    now = time.time()
    users = storage.data["users"].values()
    pays = storage.data["payments"]
    text = (
        "📊 <b>Статистика</b>\n\n"
        f"👤 Пользователей: {len(users)}\n"
        f"🟢 Активны за 24 ч: {sum(now - u.get('last_seen', 0) < 86400 for u in users)}\n"
        f"💎 Премиум сейчас: {sum(u.get('premium_until', 0) > now for u in users)}\n"
        f"🚫 Заблокировали бота: {sum(bool(u.get('blocked')) for u in users)}\n"
        f"⭐ Платежей: {len(pays)} на {sum(p.get('stars', 0) for p in pays)} ⭐\n"
        f"📢 Каналов: {len(storage.data['channels'])}\n"
        f"⚙️ Режим: {'с ключом Pollinations' if KEYED else 'бесплатный (очередь)'}"
    )
    await edit_or_send(call, text, admin_menu())
    await call.answer()


@dp.callback_query(F.data == "admin_add_ch")
async def admin_add(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    touch(call.from_user)["awaiting"] = "admin_add_ch"
    await edit_or_send(call, "Отправь @юзернейм канала. Бот должен быть его администратором.", cancel_menu())
    await call.answer()


@dp.callback_query(F.data == "admin_del_ch")
async def admin_del(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    if not storage.data["channels"]:
        return await call.answer("Список пуст", show_alert=True)
    kb = InlineKeyboardBuilder()
    for i, ch in enumerate(storage.data["channels"]):
        kb.button(text=f"❌ {ch}", callback_data=f"delch_{i}")
    kb.button(text="🔙 Назад", callback_data="admin_panel")
    kb.adjust(1)
    await edit_or_send(call, "Выбери канал для удаления:", kb.as_markup())
    await call.answer()


@dp.callback_query(F.data.startswith("delch_"))
async def admin_del_exec(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    idx = int(call.data.split("_", 1)[1])
    chans = storage.data["channels"]
    if 0 <= idx < len(chans):
        chans.pop(idx)
        _sub_cache.clear()
        storage.mark()
    await call.answer("Удалено!")
    await edit_or_send(call, "⚙️ <b>Админ-панель</b>", admin_menu())


@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(call: CallbackQuery):
    if not _admin_only(call):
        return await call.answer()
    touch(call.from_user)["awaiting"] = "admin_broadcast"
    await edit_or_send(call, "📢 Отправь сообщение для рассылки (текст, фото или видео — уйдёт как есть).",
                       cancel_menu())
    await call.answer()


@dp.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject):
    """/grant <user_id> <дни> — выдать премиум вручную."""
    if not is_admin(message.from_user):
        return
    args = (command.args or "").split()
    if len(args) != 2 or not args[0].isdigit() or not args[1].isdigit() or not 0 < int(args[1]) <= 3650:
        await message.answer("Формат: <code>/grant ID ДНИ</code>")
        return
    row = storage.data["users"].get(args[0])
    if not row:
        await message.answer("Такого пользователя нет в базе (он должен хотя бы раз нажать /start).")
        return
    row["premium_until"] = max(time.time(), row.get("premium_until", 0)) + int(args[1]) * 86400
    storage.mark()
    await message.answer(f"✅ Премиум для {args[0]} +{args[1]} дн.")
    try:
        await bot.send_message(int(args[0]), f"🎁 Тебе выдан Премиум на {args[1]} дн.!")
    except TelegramAPIError:
        pass


async def _add_channel(message: Message, user: dict):
    ch = (message.text or "").strip()
    if not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", ch):
        await message.answer("Нужен публичный юзернейм вида <code>@channel</code>. Попробуй ещё раз.",
                             reply_markup=cancel_menu())
        return
    ch = "@" + ch.lstrip("@")
    try:
        chat_obj = await bot.get_chat(ch)
        me = await bot.get_chat_member(chat_obj.id, bot.id)
        if me.status not in ("administrator", "creator"):
            raise ValueError
    except (TelegramAPIError, ValueError):
        await message.answer("❌ Не вижу этот канал или бот не администратор в нём. "
                             "Добавь бота админом и отправь юзернейм снова.", reply_markup=cancel_menu())
        return
    user["awaiting"] = None
    if ch not in storage.data["channels"]:
        storage.data["channels"].append(ch)
        _sub_cache.clear()
        storage.mark()
    await message.answer(f"✅ {html.escape(ch)} добавлен!", reply_markup=admin_menu())


async def _broadcast(message: Message, user: dict):
    user["awaiting"] = None
    status = await message.answer("🚀 Рассылка запущена…")
    ok = blocked = failed = 0
    for n, (uid, row) in enumerate(list(storage.data["users"].items()), 1):
        if row.get("blocked"):
            continue
        for _ in range(2):
            try:
                await bot.copy_message(int(uid), message.chat.id, message.message_id)
                ok += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                continue
            except TelegramForbiddenError:
                row["blocked"] = True
                blocked += 1
            except TelegramAPIError:
                failed += 1
            break
        await asyncio.sleep(0.05)
        if n % 100 == 0:
            try:
                await status.edit_text(f"🚀 Рассылка… обработано {n}")
            except TelegramBadRequest:
                pass
    storage.mark()
    await status.edit_text(f"✅ Доставлено: {ok}\n🚫 Заблокировали бота: {blocked}\n⚠️ Ошибок: {failed}")


# ================= ГЕНЕРАЦИЯ =================
async def process_prompt(message: Message, user: dict, kind: str):
    tg = message.from_user
    text = (message.text or "").strip()
    max_len = 3000 if kind == "ai" else 500
    if not text:
        await message.answer("Отправь описание текстом ✍️", reply_markup=cancel_menu())
        return
    if len(text) > max_len:
        await message.answer(f"Слишком длинно — максимум {max_len} символов.", reply_markup=cancel_menu())
        return
    if kind == "video" and not VIDEO_ENABLED:
        await message.answer("🎬 Видео сейчас недоступно.", reply_markup=main_menu(tg))
        return
    if tg.id in BUSY:
        await message.answer("⏳ Предыдущий запрос ещё выполняется — дождись результата.")
        return
    BUSY.add(tg.id)
    try:
        await _run(message, user, kind, text)
    except Exception:
        log.exception("Ошибка при обработке запроса")
        await message.answer("❌ Что-то пошло не так. Попробуй ещё раз.", reply_markup=cancel_menu())
    finally:
        BUSY.discard(tg.id)
        storage.mark()


async def _run(message: Message, user: dict, kind: str, text: str):
    tg = message.from_user
    unl = unlimited(tg, user)
    subs = 0
    if not unl:
        status = await sub_status(tg.id)
        if not all(status):
            await message.answer(subs_text(status), reply_markup=subs_keyboard(status))
            return
        subs = sum(status)
        if quota_left(user, kind, subs) <= 0:
            again = "Лимит обновится завтра (00:00 UTC). " if DAILY_LIMITS else ""
            await message.answer(f"❌ Лимит исчерпан. {again}Или оформи 💎 Премиум — без ограничений.",
                                 reply_markup=limit_kb())
            return

    gate = {"photo": image_gate, "sticker": image_gate, "ai": text_gate}.get(kind)
    wait = ""
    if gate and not KEYED:
        if gate.queued >= MAX_QUEUE:
            await message.answer("🚦 Сейчас много запросов, очередь заполнена. Попробуй через пару минут.")
            return
        if gate.eta() > 5:
            wait = f"\n🚦 Очередь: примерно {gate.eta()} сек."
    working = await message.answer(WORKING[kind] + wait)
    chat_id = message.chat.id

    def left_line() -> str:
        if unl:
            return ""
        return f"\n\n<i>Осталось{' сегодня' if DAILY_LIMITS else ''}: {quota_left(user, kind, subs) - 1}</i>"

    try:
        if kind in ("photo", "sticker"):
            async with ChatActionSender.upload_photo(bot=bot, chat_id=chat_id):
                data = await generate_image(text, kind)
            if kind == "sticker":
                await message.answer_sticker(BufferedInputFile(data, "sticker.webp"))
                await message.answer("🎨 <b>Готово!</b>" + left_line(), reply_markup=result_kb(kind))
            else:
                await message.answer_photo(BufferedInputFile(data, "photo.jpg"),
                                           caption="🖼 <b>Готово!</b>" + left_line(), reply_markup=result_kb(kind))
        elif kind == "video":
            async with ChatActionSender.upload_video(bot=bot, chat_id=chat_id):
                data = await generate_video(text)
            await message.answer_video(BufferedInputFile(data, "video.mp4"), supports_streaming=True,
                                       caption="🎬 <b>Готово!</b>" + left_line(), reply_markup=result_kb(kind))
        else:
            hist = history(tg.id)
            msgs = [{"role": "system", "content": SYSTEM_PROMPT}, *hist, {"role": "user", "content": text}]
            async with ChatActionSender.typing(bot=bot, chat_id=chat_id):
                async with (gen_sem if KEYED else text_gate):
                    answer = await chat(msgs)
            hist.append({"role": "user", "content": text[:1500]})
            hist.append({"role": "assistant", "content": answer[:2000]})
            chunks = split_text(answer)
            for i, chunk in enumerate(chunks):
                last = i == len(chunks) - 1
                markup = result_kb("ai") if last else None
                try:
                    await message.answer(md_to_html(chunk) + (left_line() if last else ""), reply_markup=markup)
                except TelegramBadRequest:  # на случай кривой разметки — отправляем простым текстом
                    await message.answer(chunk, parse_mode=None, reply_markup=markup)
    except ProviderError as e:
        try:
            await working.edit_text(f"❌ {html.escape(str(e))}\n<i>Лимит не потрачен.</i>", reply_markup=result_kb(kind))
        except TelegramBadRequest:
            pass
        return

    if not unl:
        user[f"{COUNTER[kind]}_used"] += 1
    try:
        await working.delete()
    except TelegramAPIError:
        pass


@dp.message(F.successful_payment)
async def success_pay(message: Message):
    user = touch(message.from_user)
    pay = message.successful_payment
    charge = pay.telegram_payment_charge_id
    if any(p.get("charge_id") == charge for p in storage.data["payments"]):
        return  # повторная доставка апдейта
    user["premium_until"] = max(time.time(), user.get("premium_until", 0)) + PREMIUM_DAYS * 86400
    storage.data["payments"].append({
        "user_id": message.from_user.id, "stars": pay.total_amount, "charge_id": charge, "ts": time.time(),
    })
    storage.mark()
    storage.flush()  # платежи сохраняем сразу
    await message.answer(f"✅ <b>Премиум на {PREMIUM_DAYS} дней активирован!</b>",
                         reply_markup=main_menu(message.from_user))


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    ok = q.invoice_payload.startswith("premium_")
    await q.answer(ok=ok, error_message=None if ok else "Неизвестный товар")


@dp.message()
async def on_message(message: Message):
    tg = message.from_user
    user = touch(tg)
    mode = user.get("awaiting")
    if mode == "admin_add_ch" and is_admin(tg):
        return await _add_channel(message, user)
    if mode == "admin_broadcast" and is_admin(tg):
        return await _broadcast(message, user)
    if mode in COUNTER:
        return await process_prompt(message, user, mode)
    await message.answer("Выбери действие в меню 👇", reply_markup=main_menu(tg))


# ================= ЗАПУСК =================
async def health(_request):
    return web.Response(text="Alive")


async def start_web() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()
    return runner


async def main():
    global bot, http
    if not BOT_TOKEN:
        raise SystemExit("Задай переменную окружения BOT_TOKEN (токен из @BotFather).")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS не задан — админы определяются по юзернейму. Это менее надёжно: "
                    "задай ADMIN_IDS (свой ID покажет /myid).")
    if not KEYED:
        log.warning("POLLINATIONS_KEY не задан — бесплатный режим: очередь, маленькие картинки, без видео.")

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    http = aiohttp.ClientSession()
    runner = await start_web()
    saver = asyncio.create_task(storage.autosave())
    try:
        await bot.delete_webhook()  # без drop_pending_updates: чтобы не потерять оплаты, пока бот был офлайн
        await bot.set_my_commands([
            BotCommand(command="menu", description="Главное меню"),
            BotCommand(command="cancel", description="Выйти из режима"),
            BotCommand(command="help", description="Помощь"),
        ])
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        saver.cancel()
        storage.flush()
        await http.close()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
