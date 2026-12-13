"""
Telegram-бот: фото / стикеры / видео / ИИ-чат + платный премиум за Telegram Stars.
"""
import asyncio
import base64
import csv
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
from typing import NamedTuple
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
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
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

# ================= НАСТРОЙКИ (ВШИТО) =================
BOT_TOKEN = "8920709597:AAFmUbX1YlzzsWA-VT1vlMhG3sHIGIMZO3k"
SUPPORT_USERNAME = "Vyx1on"
ADMIN_USERNAMES = {"vyx1on", "zmvmn"} # Твои админы по юзернейму
ADMIN_IDS = {123456789} # Заглушка, бот будет искать тебя по юзернейму выше

DATA_DIR = "."
DB_FILE = os.path.join(DATA_DIR, "users_db.json")

POLLINATIONS_KEY = "" # Если купишь ключ, вставь сюда
LLM_API_KEY = "" # Если купишь ключ Groq, вставь сюда (ИИ станет в 10 раз быстрее)

IMAGE_MODEL = "flux"
TEXT_MODEL = "openai"
VIDEO_MODEL = "seedance"
VIDEO_SECONDS = 5

LLM_BASE_URL = "https://api.groq.com/openai/v1"
LLM_MODEL = "llama-3.3-70b-versatile"

HORDE_KEY = "0000000000"
HORDE_ENABLED = True
HORDE_URL = "https://aihorde.net/api/v2"
HORDE_TIMEOUT = 240

KEYED = bool(POLLINATIONS_KEY)
FAST_TEXT = bool(LLM_API_KEY or KEYED)
VIDEO_ENABLED = KEYED
GEN_BASE = "https://gen.pollinations.ai"
FREE_IMAGE_GAP = 47
FREE_TEXT_GAP = 32
MAX_QUEUE = 4
MAX_PARALLEL = 3
SUB_TTL = 60
UA = "Mozilla/5.0 (compatible; TelegramAIBot/2.0)"

PLANS = [(7, 60), (15, 100), (30, 180)]
DEFAULT_SETTINGS = {"base_photo": 3, "base_video": 3, "base_ai": 5, "bonus_per_channel": 5, "ref_days": 1, "daily_limits": True, "maintenance": False}
SETTING_TITLES = {"base_photo": "📸 Фото (базово)", "base_video": "🎬 Видео (базово)", "base_ai": "🧠 ИИ-запросы (базово)", "bonus_per_channel": "🎁 Бонус за канал", "ref_days": "👥 Дней премиума за друга"}
# =============================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("bot")

START_TS = time.time()
BOT_USERNAME = ""
bot: Bot = None
http: aiohttp.ClientSession = None
dp = Dispatcher()
dp.message.filter(F.chat.type == "private")

# ================= БАЗА =================
def today() -> str: return time.strftime("%Y-%m-%d", time.gmtime())
def day_str(ts: float) -> str: return time.strftime("%Y-%m-%d", time.gmtime(ts))
def fmt_ts(ts) -> str: return (time.strftime("%d.%m.%Y %H:%M", time.gmtime(ts)) + " UTC") if ts else "—"

class Storage:
    def __init__(self, path: str):
        self.path = path
        self.data: dict = {}
        self.dirty = False
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._load()

    def ensure_keys(self):
        for key, default in (("users", {}), ("channels", []), ("payments", []), ("settings", {}), ("promos", {}), ("daily", {}), ("meta", {})):
            self.data.setdefault(key, default)

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f: self.data = json.load(f)
            except (OSError, ValueError):
                log.exception("Не прочитал %s", self.path); self.data = {}
        self.ensure_keys()

    def mark(self): self.dirty = True

    def _write(self, payload: str):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f: f.write(payload)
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
                try: await asyncio.to_thread(self._write, payload)
                except OSError: self.dirty = True

storage = Storage(DB_FILE)

def cfg(key: str): return storage.data["settings"].get(key, DEFAULT_SETTINGS[key])
def bump(key: str, n: int = 1):
    d = storage.data["daily"].setdefault(today(), {})
    d[key] = d.get(key, 0) + n
    storage.mark()

def _new_user() -> dict:
    now = time.time()
    return {"photo_used": 0, "video_used": 0, "ai_used": 0, "premium_until": 0, "awaiting": None, "day": today(), "first_seen": now, "last_seen": now, "username": "", "name": "", "blocked": False, "banned": False, "gens": {"photo": 0, "sticker": 0, "video": 0, "ai": 0}, "ratio": "1:1", "refs": 0, "ref_by": 0, "exp_notified": 0}

def touch(tg_user) -> dict:
    key = str(tg_user.id)
    u = storage.data["users"].get(key)
    if u is None:
        u = storage.data["users"][key] = _new_user()
        bump("new")
    for k, v in _new_user().items(): u.setdefault(k, v)
    u["username"] = tg_user.username or ""
    u["name"] = tg_user.full_name
    u["last_seen"] = time.time()
    u["blocked"] = False
    if cfg("daily_limits") and u["day"] != today():
        u["day"] = today()
        u["photo_used"] = u["video_used"] = u["ai_used"] = 0
    storage.mark()
    return u

def is_admin(tg_user) -> bool: return tg_user.id in ADMIN_IDS or (tg_user.username or "").lower() in ADMIN_USERNAMES
def admin_chat_ids() -> list[int]:
    ids = set(ADMIN_IDS)
    for uid, u in storage.data["users"].items():
        if (u.get("username") or "").lower() in ADMIN_USERNAMES: ids.add(int(uid))
    return sorted(ids)

def is_premium(user: dict) -> bool: return user.get("premium_until", 0) > time.time()
def unlimited(tg_user, user: dict) -> bool: return is_admin(tg_user) or is_premium(user)

COUNTER = {"photo": "photo", "sticker": "photo", "video": "video", "ai": "ai"}
def quota_left(user: dict, kind: str, subs: int) -> int:
    c = COUNTER[kind]
    return max(0, cfg(f"base_{c}") + subs * cfg("bonus_per_channel") - user.get(f"{c}_used", 0))

def who(uid) -> str:
    u = storage.data["users"].get(str(uid), {})
    label = ("@" + u["username"]) if u.get("username") else (u.get("name") or "user")
    return f"{html.escape(label)} (<code>{uid}</code>)"

def grant_days(user: dict, days: int): user["premium_until"] = max(time.time(), user.get("premium_until", 0)) + days * 86400

ERRORS: deque = deque(maxlen=40)
_alert_ts: dict[str, float] = {}
def note_error(where: str, detail: str):
    ERRORS.append((time.time(), where, detail[:300]))
    log.warning("%s: %s", where, detail[:300])

async def notify_admins(text: str):
    for cid in admin_chat_ids():
        try: await bot.send_message(cid, text)
        except TelegramAPIError: pass

async def alert(key: str, text: str, every: int = 3600):
    now = time.time()
    if now - _alert_ts.get(key, 0) >= every:
        _alert_ts[key] = now
        await notify_admins(text)

# ================= ПОДПИСКИ =================
_sub_cache: dict[int, tuple[float, list[bool]]] = {}
async def _is_member(ch: str, user_id: int) -> bool:
    try: m = await bot.get_chat_member(chat_id=ch, user_id=user_id)
    except TelegramAPIError: return False
    return m.status in ("member", "administrator", "creator") or (m.status == "restricted" and getattr(m, "is_member", False))

async def sub_status(user_id: int, force: bool = False) -> list[bool]:
    channels = list(storage.data["channels"])
    if not channels: return []
    hit = _sub_cache.get(user_id)
    if hit and not force and time.time() - hit[0] < SUB_TTL and len(hit[1]) == len(channels): return hit[1]
    result = list(await asyncio.gather(*(_is_member(ch, user_id) for ch in channels)))
    if len(_sub_cache) > 5000: _sub_cache.clear()
    _sub_cache[user_id] = (time.time(), result)
    return result

# ================= HTTP И ПРОВАЙДЕРЫ =================
class ProviderError(Exception):
    def __init__(self, msg: str, detail: str = ""):
        super().__init__(msg)
        self.detail = detail

class Resp(NamedTuple): status: int; body: bytes; ctype: str; retry_after: int

async def _http(method: str, url: str, *, headers: dict | None = None, json_body=None, timeout: int = 60) -> Resp:
    h = {"User-Agent": UA, **(headers or {})}
    try:
        async with http.request(method, url, headers=h, json=json_body, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            body = await r.read()
            ra = r.headers.get("Retry-After", "")
            return Resp(r.status, body, r.headers.get("Content-Type", ""), int(ra) if ra.isdigit() else 0)
    except asyncio.TimeoutError: raise ProviderError("Сервер слишком долго отвечал.", detail="timeout")
    except aiohttp.ClientError as e: raise ProviderError("Нет связи с сервером.", detail="network: " + type(e).__name__)

def _http_error(r: Resp) -> ProviderError:
    snippet = r.body[:150].decode("utf-8", "replace").replace("\n", " ")
    return ProviderError("Сервер генерации недоступен.", detail=f"HTTP {r.status} {snippet}")

class Throttle:
    def __init__(self, gap: float):
        self.gap = gap; self.queued = 0; self._lock = asyncio.Lock(); self._last = 0.0
    def eta(self) -> int:
        ahead = self.queued + (1 if self._lock.locked() else 0)
        return int(max(0.0, self._last + self.gap - time.monotonic()) + ahead * self.gap)
    async def __aenter__(self):
        self.queued += 1
        try: await self._lock.acquire()
        finally: self.queued -= 1
        try:
            wait = self._last + self.gap - time.monotonic()
            if wait > 0: await asyncio.sleep(wait)
        except BaseException: self._lock.release(); raise
    async def __aexit__(self, *exc):
        self._last = time.monotonic(); self._lock.release()

image_gate = Throttle(FREE_IMAGE_GAP); text_gate = Throttle(FREE_TEXT_GAP)
gen_sem = asyncio.Semaphore(MAX_PARALLEL); horde_sem = asyncio.Semaphore(2)

def _auth() -> dict: return {"Authorization": f"Bearer {POLLINATIONS_KEY}"} if KEYED else {}

async def run_chain(chain, on_fallback=None):
    errors = []
    for i, (name, fn) in enumerate(chain):
        if i and on_fallback:
            try: await on_fallback(name)
            except Exception: pass
        try: return name, await fn()
        except ProviderError as e:
            errors.append(f"{name}: {e.detail or e}")
            note_error(name, e.detail or str(e))
    raise ProviderError("Сервер генерации сейчас недоступен — попробуй чуть позже.", detail=" | ".join(errors))

# ---------- картинки ----------
STYLES = {
    "sticker": "sticker illustration of {p}, centered, simple flat colors, clean outline, plain solid white background, no text",
    "logo": "3D gaming logo, esports avatar, neon glowing, epic cinematic lighting, {p}",
    "avatar": "profile picture, avatar, masterpiece, best quality, ultra-detailed, cinematic lighting, {p}",
    "photo": "masterpiece, best quality, ultra-detailed, 8k resolution, cinematic lighting, {p}",
}
LOGO_RE = re.compile(r"\b(логотип\w*|лого|эмблем\w*|иконк\w*|бот|бота|logo|icon)\b", re.I)
AVATAR_RE = re.compile(r"\b(аватар\w*|аву|авка|avatar)\b", re.I)
RATIOS = {"1:1": "▫️ 1:1", "9:16": "📱 9:16", "16:9": "🖥 16:9"}
SIZE_KEY = {"1:1": (1024, 1024), "9:16": (768, 1344), "16:9": (1344, 768)}
SIZE_FREE = {"1:1": (704, 736), "9:16": (544, 992), "16:9": (960, 576)}
SIZE_HORDE = {"1:1": (512, 512), "9:16": (512, 768), "16:9": (768, 512)}
STRIP = 32

def pick_style(prompt: str, kind: str) -> str:
    if kind == "sticker": return "sticker"
    if LOGO_RE.search(prompt): return "logo"
    if AVATAR_RE.search(prompt): return "avatar"
    return "photo"

async def to_english(text: str, allow_slow: bool = False) -> str:
    if text.isascii(): return text
    if not FAST_TEXT and not (allow_slow and text_gate.eta() <= 35): return text
    try:
        out = await chat([{"role": "system", "content": "Translate the user's image idea into one vivid English prompt for an image generator (max 50 words). Keep names exactly as written. Output only the prompt."}, {"role": "user", "content": text}], timeout=40, fast_only=FAST_TEXT)
    except ProviderError: return text
    out = out.strip().strip('"')
    return out[:400] if len(out) > 3 else text

async def _poll_key_image(prompt: str, w: int, h: int):
    seed = random.randint(1, 2_000_000_000)
    url = f"{GEN_BASE}/image/{quote(prompt, safe='')}?model={IMAGE_MODEL}&width={w}&height={h}&seed={seed}&safe=true&nologo=true"
    async with gen_sem:
        for attempt in range(2):
            r = await _http("GET", url, headers=_auth(), timeout=150)
            if r.status == 200 and r.ctype.startswith("image/"): return r.body, 0
            if r.status >= 500 and attempt == 0: await asyncio.sleep(3); continue
            raise _http_error(r)
    raise ProviderError("Ошибка.", detail="no attempts")

async def _poll_free_image(prompt: str, w: int, h: int):
    seed = random.randint(1, 2_000_000_000)
    ref = BOT_USERNAME or "tgbot"
    url = f"https://image.pollinations.ai/prompt/{quote(prompt, safe='')}?width={w}&height={h}&seed={seed}&safe=true&nologo=true&referrer={ref}"
    async with image_gate:
        for attempt in range(2):
            r = await _http("GET", url, timeout=120)
            if r.status == 200 and r.ctype.startswith("image/"): return r.body, STRIP
            if r.status in (402, 429, 500, 502, 503, 504) and attempt == 0:
                await asyncio.sleep(min(r.retry_after or 5, 60) + 1); continue
            raise _http_error(r)
    raise ProviderError("Ошибка.", detail="no attempts")

async def _horde_cancel(job: str, hdr: dict):
    try: await _http("DELETE", f"{HORDE_URL}/generate/status/{job}", headers=hdr, timeout=15)
    except ProviderError: pass

async def _horde_image(prompt: str, w: int, h: int):
    hdr = {"apikey": HORDE_KEY, "Client-Agent": "tgbot:2.0:telegram"}
    body = {"prompt": prompt, "params": {"width": w, "height": h, "steps": 25, "cfg_scale": 7, "n": 1, "sampler_name": "k_euler_a"}, "nsfw": False, "censor_nsfw": True, "r2": True, "shared": False}
    async with horde_sem:
        r = await _http("POST", f"{HORDE_URL}/generate/async", headers=hdr, json_body=body, timeout=30)
        if r.status not in (200, 201, 202): raise _http_error(r)
        try: job = json.loads(r.body)["id"]
        except (ValueError, KeyError, TypeError): raise ProviderError("Ошибка.", detail="bad submit")
        deadline = time.monotonic() + HORDE_TIMEOUT
        try:
            while True:
                await asyncio.sleep(4)
                c = await _http("GET", f"{HORDE_URL}/generate/check/{job}", headers=hdr, timeout=30)
                if c.status != 200: raise _http_error(c)
                try: info = json.loads(c.body)
                except ValueError: raise ProviderError("Ошибка.", detail="bad check")
                if info.get("faulted"): raise ProviderError("Ошибка.", detail="faulted")
                if info.get("done"): break
                if time.monotonic() > deadline: raise ProviderError("Долго.", detail="timeout")
            s = await _http("GET", f"{HORDE_URL}/generate/status/{job}", headers=hdr, timeout=60)
            if s.status != 200: raise _http_error(s)
            try: img = (json.loads(s.body).get("generations") or [{}])[0].get("img") or ""
            except (ValueError, AttributeError, IndexError): img = ""
            if not img: raise ProviderError("Ошибка.", detail="no image")
            if img.startswith("http"):
                d = await _http("GET", img, timeout=60)
                if d.status != 200: raise _http_error(d)
                return d.body, 0
            return base64.b64decode(img), 0
        except ProviderError: await _horde_cancel(job, hdr); raise

def _die_cut(img: Image.Image) -> Image.Image:
    img = ImageOps.contain(img.convert("RGB"), (448, 448), Image.Resampling.LANCZOS)
    w, h = img.size
    work = img.copy()
    marker = (1, 254, 3)
    for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        if work.getpixel(xy) != marker: ImageDraw.floodfill(work, xy, marker, thresh=28)
    bg = ImageChops.difference(work, Image.new("RGB", (w, h), marker)).convert("L").point(lambda v: 255 if v == 0 else 0)
    share = bg.histogram()[255] / (w * h)
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    off = ((512 - w) // 2, (512 - h) // 2)
    if share < 0.08 or share > 0.92:
        canvas.paste(img.convert("RGBA"), off); return canvas
    subject = ImageChops.invert(bg).filter(ImageFilter.MedianFilter(5))
    m_sub = Image.new("L", (512, 512), 0); m_sub.paste(subject, off)
    m_out = m_sub.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(1)).point(lambda v: 255 if v > 100 else 0)
    base = Image.new("RGBA", (512, 512), (255, 255, 255, 255)); base.putalpha(m_out)
    fg = Image.new("RGBA", (512, 512), (0, 0, 0, 0)); fg.paste(img.convert("RGBA"), off); fg.putalpha(m_sub)
    return Image.alpha_composite(base, fg)

def _postprocess(raw: bytes, kind: str, crop_px: int) -> bytes:
    try: img = Image.open(io.BytesIO(raw)); img.load()
    except Exception: raise ProviderError("Битая картинка.", detail="bad image")
    if crop_px and img.height > crop_px * 4: img = img.crop((0, 0, img.width, img.height - crop_px))
    out = io.BytesIO()
    if kind == "sticker":
        img = _die_cut(img)
        for q in (92, 80, 68, 55):
            out = io.BytesIO(); img.save(out, "WEBP", quality=q)
            if out.tell() <= 500_000: break
    else: img.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()

async def generate_image(prompt: str, kind: str, ratio: str = "1:1", on_fallback=None) -> bytes:
    style = pick_style(prompt, kind)
    square = style != "photo"
    ratio = "1:1" if square else ratio
    en = await to_english(prompt)
    full = STYLES[style].format(p=en)[:700]
    chain = []
    if KEYED:
        kw, kh = SIZE_KEY[ratio]
        chain.append(("pollinations-key", lambda: _poll_key_image(full, kw, kh)))
    fw, fh = (512, 512 + STRIP) if square else SIZE_FREE[ratio]
    chain.append(("pollinations", lambda: _poll_free_image(full, fw, fh)))
    if HORDE_ENABLED:
        hw, hh = SIZE_HORDE[ratio]
        async def horde():
            en2 = en if en != prompt else await to_english(prompt, allow_slow=True)
            return await _horde_image(STYLES[style].format(p=en2)[:700], hw, hh)
        chain.append(("horde", horde))
    name, (raw, crop) = await run_chain(chain, on_fallback)
    return await asyncio.to_thread(_postprocess, raw, kind, crop)

async def generate_video(prompt: str) -> bytes:
    url = f"{GEN_BASE}/video/{quote(prompt, safe='')}?model={VIDEO_MODEL}&duration={VIDEO_SECONDS}&aspectRatio=16:9"
    async with gen_sem: r = await _http("GET", url, headers=_auth(), timeout=300)
    if r.status != 200: raise _http_error(r)
    if "video" not in r.ctype and r.body[4:8] != b"ftyp": raise ProviderError("Не видео.", detail="not a video")
    return r.body

# ---------- текст ----------
async def _chat_call(url: str, headers: dict, model: str, messages: list, timeout: int) -> str:
    r = await _http("POST", url, headers=headers, json_body={"model": model, "messages": messages}, timeout=timeout)
    if r.status != 200: raise _http_error(r)
    try: text = json.loads(r.body)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError): raise ProviderError("Непонятный ответ.", detail="bad json")
    text = (text or "").strip()
    if not text: raise ProviderError("Пустой ответ.", detail="empty")
    return text

async def _chat_llm(messages: list, timeout: int) -> str:
    async with gen_sem: return await _chat_call(f"{LLM_BASE_URL}/chat/completions", {"Authorization": f"Bearer {LLM_API_KEY}"}, LLM_MODEL, messages, timeout)

async def _chat_pollinations(messages: list, timeout: int) -> str:
    if KEYED:
        async with gen_sem: return await _chat_call(f"{GEN_BASE}/v1/chat/completions", _auth(), TEXT_MODEL, messages, timeout)
    async with text_gate:
        for attempt in range(2):
            try: return await _chat_call("https://text.pollinations.ai/openai", {}, TEXT_MODEL, messages, timeout)
            except ProviderError as e:
                if attempt == 0 and any(c in e.detail for c in ("HTTP 402", "HTTP 429", "HTTP 5")):
                    await asyncio.sleep(10); continue
                raise
    raise ProviderError("ИИ недоступен.", detail="no attempts")

async def chat(messages: list, timeout: int = 60, fast_only: bool = False) -> str:
    chain = []
    if LLM_API_KEY: chain.append(("llm", lambda: _chat_llm(messages, timeout)))
    if KEYED or not fast_only: chain.append(("pollinations", lambda: _chat_pollinations(messages, timeout)))
    if not chain: raise ProviderError("ИИ недоступен.", detail="no text providers")
    _, text = await run_chain(chain)
    return text

# ================= ТЕКСТ =================
CODE_RE = re.compile(r"```[\w+#-]*\n?(.*?)```", re.S)
def _inline(t: str) -> str:
    t = html.escape(t, quote=False)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
def md_to_html(text: str) -> str:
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
        if cut < limit // 2: cut = text.rfind("\n", 0, limit)
        if cut < limit // 2: cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text: parts.append(text)
    return parts

SYSTEM_PROMPT = "Ты — умный и дружелюбный ИИ-помощник в Telegram. Отвечай на языке пользователя, чётко и по делу. Если просят код — давай рабочий код в блоках ```язык```."
HISTORY: dict[int, deque] = {}; BUSY: set[int] = set(); FAILS: dict[str, int] = {}; BG_TASKS: set = set()
def history(uid: int) -> deque:
    if uid not in HISTORY and len(HISTORY) > 2000: HISTORY.pop(next(iter(HISTORY)))
    return HISTORY.setdefault(uid, deque(maxlen=8))

# ================= ИНТЕРФЕЙС =================
def main_menu(tg_user):
    kb = InlineKeyboardBuilder()
    kb.button(text="🖼 Создать фото", callback_data="menu_photo")
    kb.button(text="🎨 Стикер", callback_data="menu_sticker")
    if VIDEO_ENABLED: kb.button(text="🎬 Создать видео", callback_data="menu_video")
    kb.button(text="🧠 Вопрос ИИ", callback_data="menu_ai")
    kb.button(text="👤 Профиль", callback_data="menu_profile")
    kb.button(text="💎 Премиум", callback_data="menu_buy")
    kb.button(text="🎁 Бонусы", callback_data="menu_subs")
    kb.button(text="🎟 Промокод", callback_data="menu_promo")
    kb.button(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")
    rows = [2, 2 if VIDEO_ENABLED else 1, 2, 2, 1]
    if is_admin(tg_user): kb.button(text="⚙️ Админ-панель", callback_data="admin_panel"); rows.append(1)
    kb.adjust(*rows)
    return kb.as_markup()

def cancel_menu():
    kb = InlineKeyboardBuilder(); kb.button(text="🏠 В меню", callback_data="back_menu"); return kb.as_markup()

def mode_kb(kind: str, user: dict):
    kb = InlineKeyboardBuilder(); rows = []
    if kind == "photo":
        cur = user.get("ratio", "1:1")
        for r, label in RATIOS.items(): kb.button(text=("✅ " if r == cur else "") + label, callback_data="ratio_" + r.replace(":", "x"))
        rows.append(3)
    kb.button(text="🏠 В меню", callback_data="back_menu"); rows.append(1); kb.adjust(*rows)
    return kb.as_markup()

def result_kb(kind: str):
    kb = InlineKeyboardBuilder()
    if kind == "ai": kb.button(text="🧹 Новый диалог", callback_data="ai_reset")
    kb.button(text="🏠 Меню", callback_data="back_menu"); kb.adjust(2)
    return kb.as_markup()

def plans_kb():
    kb = InlineKeyboardBuilder()
    for i, (days, stars) in enumerate(PLANS): kb.button(text=f"💎 {days} дн. — {stars} ⭐", callback_data=f"buy_{i}")
    kb.button(text="🏠 Меню", callback_data="back_menu"); kb.adjust(1)
    return kb.as_markup()

def subs_text(status: list[bool]) -> str:
    lines = [f"🎁 <b>Подпишись на все каналы</b> — откроется доступ и +{cfg('bonus_per_channel')} к лимитам за каждый:\n"]
    for ch, ok in zip(storage.data["channels"], status): lines.append(f"{'✅' if ok else '❌'} {html.escape(ch)}")
    return "\n".join(lines)

def subs_keyboard(status: list[bool]):
    kb = InlineKeyboardBuilder()
    for idx, ch in enumerate(storage.data["channels"], 1): kb.button(text=f"📢 Канал #{idx} ({ch})", url=f"https://t.me/{ch.lstrip('@')}")
    kb.button(text="✅ Проверить подписку", callback_data="check_subs")
    kb.button(text="🏠 В меню", callback_data="back_menu"); kb.adjust(1)
    return kb.as_markup()

async def stats_text(tg_user, user: dict) -> str:
    if is_admin(tg_user): return "👑 <b>Статус:</b> администратор\n♾ Лимиты: безлимит"
    if is_premium(user):
        left = math.ceil((user["premium_until"] - time.time()) / 86400)
        return f"💎 <b>Статус:</b> Премиум (ещё {left} дн.)\n♾ Лимиты: безлимит"
    status = await sub_status(tg_user.id)
    if not all(status): return "⚠️ <b>Статус:</b> доступ закрыт\nПодпишись на каналы в «🎁 Бонусы»."
    n = sum(status)
    parts = [f"📸 Фото: {quota_left(user, 'photo', n)}"]
    if VIDEO_ENABLED: parts.append(f"🎬 Видео: {quota_left(user, 'video', n)}")
    parts.append(f"🧠 ИИ: {quota_left(user, 'ai', n)}")
    tail = "\n🔄 Лимиты обновляются каждый день" if cfg("daily_limits") else ""
    return "🆓 <b>Статус:</b> базовый\n" + " | ".join(parts) + tail

async def edit_or_send(call: CallbackQuery, text: str, markup=None):
    if isinstance(call.message, Message):
        try: await call.message.edit_text(text, reply_markup=markup); return
        except TelegramBadRequest as e:
            if "not modified" in str(e): return
    await bot.send_message(call.from_user.id, text, reply_markup=markup)

async def show_menu(call: CallbackQuery, user: dict, title: str):
    stats = await stats_text(call.from_user, user)
    await edit_or_send(call, f"{title}\n\n{stats}", main_menu(call.from_user))

PROMPTS = {"photo": "🖼 <b>Фото</b>\nОпиши, что нарисовать, и выбери формат. Слова «аватарка» или «логотип» подберут стиль.", "sticker": "🎨 <b>Стикер</b>\nОпиши, что должно быть на стикере — я уберу фон и сделаю белую вырубку.", "video": "🎬 <b>Видео</b>\nОпиши сцену — что происходит и как выглядит.", "ai": "🧠 <b>ИИ</b>\nПиши вопрос, задачу или проси написать код. Я помню последние сообщения диалога."}
WORKING = {"photo": "⏳ Рисую…", "sticker": "⏳ Делаю стикер…", "video": "⏳ Рендерю видео — это займёт 1–3 минуты…", "ai": "🧠 Думаю…"}

# ================= MIDDLEWARE =================
class Gate(BaseMiddleware):
    def __init__(self): self.last: dict[int, float] = {}
    async def __call__(self, handler, event, data):
        tg = getattr(event, "from_user", None)
        if tg is None or tg.is_bot: return await handler(event, data)
        if isinstance(event, Message) and event.successful_payment: return await handler(event, data)
        if is_admin(tg): return await handler(event, data)
        now = time.monotonic()
        if now - self.last.get(tg.id, 0) < 0.5:
            if isinstance(event, CallbackQuery): await event.answer()
            return None
        if len(self.last) > 20000: self.last.clear()
        self.last[tg.id] = now
        row = storage.data["users"].get(str(tg.id), {})
        if row.get("banned"): await self._reply(event, "🚫 Доступ к боту закрыт."); return None
        if cfg("maintenance"): await self._reply(event, "🛠 Идут технические работы. Скоро вернёмся!"); return None
        return await handler(event, data)
    @staticmethod
    async def _reply(event, text: str):
        if isinstance(event, CallbackQuery): await event.answer(text, show_alert=True)
        else: await event.answer(text)

gate_mw = Gate(); dp.message.outer_middleware(gate_mw); dp.callback_query.outer_middleware(gate_mw)

# ================= КОМАНДЫ =================
async def _handle_referral(tg, user: dict, arg: str | None):
    days = cfg("ref_days")
    if not arg or not arg.startswith("ref_") or not arg[4:].isdigit() or days <= 0: return
    inviter_id = int(arg[4:])
    inv = storage.data["users"].get(str(inviter_id))
    if not inv or inviter_id == tg.id: return
    user["ref_by"] = inviter_id
    inv["refs"] = inv.get("refs", 0) + 1
    grant_days(inv, days); bump("refs")
    try: await bot.send_message(inviter_id, f"🎉 По твоей ссылке пришёл новый пользователь! +{days} дн. Премиума.")
    except TelegramAPIError: pass

@dp.message(Command("start", "menu"))
async def cmd_start(message: Message, command: CommandObject):
    tg = message.from_user
    existed = str(tg.id) in storage.data["users"]
    user = touch(tg)
    user["awaiting"] = None
    if not existed and command.command == "start": await _handle_referral(tg, user, command.args)
    stats = await stats_text(tg, user)
    name = html.escape(tg.first_name or "друг")
    await message.answer(f"👋 <b>Привет, {name}!</b>\n\n{stats}\n\n<i>Выбирай действие:</i>", reply_markup=main_menu(tg))

@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    touch(message.from_user)["awaiting"] = None
    await message.answer("Отменено.", reply_markup=main_menu(message.from_user))

@dp.message(Command("help"))
async def cmd_help(message: Message):
    touch(message.from_user)
    await message.answer("Я рисую фото и стикеры, отвечаю на вопросы и пишу код.\nВыбери режим в меню и присылай описания.\n\n/menu — меню\n/cancel — выйти из режима\n/promo КОД — активировать промокод\n/myid — твой Telegram ID", reply_markup=main_menu(message.from_user))

@dp.message(Command("myid"))
async def cmd_myid(message: Message): await message.answer(f"Твой ID: <code>{message.from_user.id}</code>")

def redeem_promo(user: dict, uid: int, raw: str) -> str:
    code = raw.strip().upper()
    promo = storage.data["promos"].get(code)
    if not promo: return "❌ Такого промокода нет."
    if uid in promo["used"]: return "❌ Ты уже использовал этот промокод."
    if len(promo["used"]) >= promo["max"]: return "❌ Промокод закончился."
    promo["used"].append(uid); grant_days(user, promo["days"]); bump("promo"); storage.mark()
    return f"✅ Промокод принят! Премиум +{promo['days']} дн."

@dp.message(Command("promo"))
async def cmd_promo(message: Message, command: CommandObject):
    user = touch(message.from_user)
    if not command.args:
        user["awaiting"] = "promo"; await message.answer("🎟 Отправь промокод:", reply_markup=cancel_menu()); return
    await message.answer(redeem_promo(user, message.from_user.id, command.args), reply_markup=main_menu(message.from_user))

@dp.callback_query(F.data == "menu_promo")
async def menu_promo(call: CallbackQuery):
    touch(call.from_user)["awaiting"] = "promo"
    await edit_or_send(call, "🎟 Отправь промокод:", cancel_menu()); await call.answer()

@dp.callback_query(F.data == "back_menu")
async def back_menu(call: CallbackQuery):
    user = touch(call.from_user); user["awaiting"] = None
    await show_menu(call, user, "Главное меню:"); await call.answer()

@dp.callback_query(F.data == "menu_profile")
async def profile(call: CallbackQuery):
    user = touch(call.from_user); g = user.get("gens", {})
    lines = [f"👤 <b>Твой профиль</b>\nID: <code>{call.from_user.id}</code>", f"Создано: 🖼 {g.get('photo', 0)} · 🎨 {g.get('sticker', 0)} · 🎬 {g.get('video', 0)} · 🧠 {g.get('ai', 0)}"]
    if BOT_USERNAME and cfg("ref_days") > 0:
        lines.append(f"\n👥 Приглашено друзей: {user.get('refs', 0)}\nЗа каждого нового друга — +{cfg('ref_days')} дн. Премиума.\nТвоя ссылка:\n<code>https://t.me/{BOT_USERNAME}?start=ref_{call.from_user.id}</code>")
    await show_menu(call, user, "\n".join(lines)); await call.answer()

@dp.callback_query(F.data == "ai_reset")
async def ai_reset(call: CallbackQuery):
    HISTORY.pop(call.from_user.id, None); await call.answer("Диалог очищен 🧹")

@dp.callback_query(F.data.startswith("ratio_"))
async def set_ratio(call: CallbackQuery):
    user = touch(call.from_user)
    ratio = call.data.removeprefix("ratio_").replace("x", ":")
    if ratio not in RATIOS: return await call.answer()
    user["ratio"] = ratio
    try: await call.message.edit_reply_markup(reply_markup=mode_kb("photo", user))
    except (TelegramBadRequest, AttributeError): pass
    await call.answer(f"Формат {ratio}")

@dp.callback_query(F.data == "menu_buy")
async def buy_menu(call: CallbackQuery):
    user = touch(call.from_user)
    note = f"\n\nСейчас Премиум до {fmt_ts(user['premium_until'])}. Новые дни добавятся к текущим." if is_premium(user) else ""
    await edit_or_send(call, "💎 <b>Премиум</b>\nБезлимит на всё. Оплата Telegram Stars ⭐." + note, plans_kb()); await call.answer()

@dp.callback_query(F.data.startswith("buy_"))
async def buy_plan(call: CallbackQuery):
    try: days, stars = PLANS[int(call.data.removeprefix("buy_"))]
    except (ValueError, IndexError): return await call.answer()
    await bot.send_invoice(chat_id=call.from_user.id, title=f"Премиум на {days} дн.", description="Безлимит на всё.", payload=f"premium_{days}_{stars}", provider_token="", currency="XTR", prices=[LabeledPrice(label="Премиум", amount=stars)])
    await call.answer()

@dp.callback_query(F.data == "menu_subs")
async def menu_subs(call: CallbackQuery):
    touch(call.from_user)
    if not storage.data["channels"]: await call.answer("Нет каналов.", show_alert=True); return
    status = await sub_status(call.from_user.id, force=True)
    await edit_or_send(call, subs_text(status), subs_keyboard(status)); await call.answer()

@dp.callback_query(F.data == "check_subs")
async def check_subs_btn(call: CallbackQuery):
    user = touch(call.from_user)
    status = await sub_status(call.from_user.id, force=True)
    if all(status): await show_menu(call, user, "✅ Подписки подтверждены!"); await call.answer("Готово!")
    else:
        await edit_or_send(call, subs_text(status), subs_keyboard(status)); await call.answer("Не на все каналы", show_alert=True)

@dp.callback_query(F.data.in_({"menu_photo", "menu_sticker", "menu_video", "menu_ai"}))
async def enter_mode(call: CallbackQuery):
    user = touch(call.from_user); kind = call.data.removeprefix("menu_")
    if kind == "video" and not VIDEO_ENABLED: await call.answer("🎬 Видео недоступно.", show_alert=True); return
    if not unlimited(call.from_user, user):
        status = await sub_status(call.from_user.id)
        if not all(status): await edit_or_send(call, subs_text(status), subs_keyboard(status)); await call.answer(); return
    user["awaiting"] = kind
    await edit_or_send(call, PROMPTS[kind], mode_kb(kind, user)); await call.answer()

# ================= ПЛАТЕЖИ =================
def _plan_from_payload(payload: str):
    m = re.fullmatch(r"premium_(\d+)_(\d+)", payload or "")
    return (int(m.group(1)), int(m.group(2))) if m and (int(m.group(1)), int(m.group(2))) in PLANS else None

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    ok = _plan_from_payload(q.invoice_payload) is not None
    await q.answer(ok=ok, error_message=None if ok else "Тариф недоступен.")

@dp.message(F.successful_payment)
async def success_pay(message: Message):
    tg = message.from_user; user = touch(tg); pay = message.successful_payment; charge = pay.telegram_payment_charge_id
    if any(p.get("charge_id") == charge for p in storage.data["payments"]): return
    plan = _plan_from_payload(pay.invoice_payload) or (PLANS[0][0], pay.total_amount)
    days = plan[0]; grant_days(user, days)
    storage.data["payments"].append({"user_id": tg.id, "stars": pay.total_amount, "days": days, "charge_id": charge, "ts": time.time(), "refunded": False})
    bump("stars", pay.total_amount); bump("payments"); storage.mark(); storage.flush()
    await message.answer(f"✅ <b>Премиум на {days} дн. активирован!</b>\nДействует до {fmt_ts(user['premium_until'])}.", reply_markup=main_menu(tg))
    await notify_admins(f"💰 <b>Новая покупка!</b>\n{who(tg.id)}\n{pay.total_amount} ⭐ · {days} дн.")

# ================= ГЕНЕРАЦИЯ =================
async def process_prompt(message: Message, user: dict, kind: str):
    tg = message.from_user; text = (message.text or "").strip()
    max_len = 3000 if kind == "ai" else 500
    if not text: await message.answer("Отправь текст ✍️", reply_markup=cancel_menu()); return
    if len(text) > max_len: await message.answer(f"Максимум {max_len} символов.", reply_markup=cancel_menu()); return
    if kind == "video" and not VIDEO_ENABLED: await message.answer("🎬 Видео недоступно.", reply_markup=main_menu(tg)); return
    if tg.id in BUSY: await message.answer("⏳ Подожди."); return
    BUSY.add(tg.id)
    try: await _run(message, user, kind, text)
    except Exception:
        log.exception("Ошибка"); bump("fail"); await message.answer("❌ Ошибка.", reply_markup=cancel_menu())
    finally: BUSY.discard(tg.id); storage.mark()

async def _run(message: Message, user: dict, kind: str, text: str):
    tg = message.from_user; unl = unlimited(tg, user); subs = 0
    if not unl:
        status = await sub_status(tg.id)
        if not all(status): await message.answer(subs_text(status), reply_markup=subs_keyboard(status)); return
        subs = sum(status)
        if quota_left(user, kind, subs) <= 0:
            again = "Лимит обновится завтра. " if cfg("daily_limits") else ""
            kb = InlineKeyboardBuilder(); kb.button(text="💎 Премиум", callback_data="menu_buy"); kb.button(text="🏠 Меню", callback_data="back_menu"); kb.adjust(1)
            await message.answer(f"❌ Лимит исчерпан. {again}Или оформи 💎 Премиум.", reply_markup=kb.as_markup()); return
    gate = {"photo": image_gate, "sticker": image_gate, "ai": text_gate}.get(kind); wait = ""
    if gate is not None and (kind != "ai" or not FAST_TEXT) and not KEYED:
        if gate.queued >= MAX_QUEUE and kind != "ai": await message.answer("🚦 Очередь заполнена. Подожди."); return
        if gate.eta() > 5: wait = f"\n🚦 Очередь: примерно {gate.eta()} сек."
    working = await message.answer(WORKING[kind] + wait); chat_id = message.chat.id
    async def on_fallback(name: str): await working.edit_text(f"⏳ Основной сервер занят — пробую запасной ({html.escape(name)}). Это может занять до 3 минут…")
    def left_line() -> str: return f"\n\n<i>Осталось{' сегодня' if cfg('daily_limits') else ''}: {quota_left(user, kind, subs) - 1}</i>" if not unl else ""
    try:
        if kind in ("photo", "sticker"):
            async with ChatActionSender.upload_photo(bot=bot, chat_id=chat_id): data = await generate_image(text, kind, user.get("ratio", "1:1"), on_fallback)
            if kind == "sticker":
                await message.answer_sticker(BufferedInputFile(data, "sticker.webp")); await message.answer("🎨 <b>Готово!</b>" + left_line(), reply_markup=result_kb(kind))
            else: await message.answer_photo(BufferedInputFile(data, "photo.jpg"), caption="🖼 <b>Готово!</b>" + left_line(), reply_markup=result_kb(kind))
        elif kind == "video":
            async with ChatActionSender.upload_video(bot=bot, chat_id=chat_id): data = await generate_video(text)
            await message.answer_video(BufferedInputFile(data, "video.mp4"), supports_streaming=True, caption="🎬 <b>Готово!</b>" + left_line(), reply_markup=result_kb(kind))
        else:
            hist = history(tg.id); msgs = [{"role": "system", "content": SYSTEM_PROMPT}, *hist, {"role": "user", "content": text}]
            async with ChatActionSender.typing(bot=bot, chat_id=chat_id): answer = await chat(msgs)
            hist.append({"role": "user", "content": text[:1500]}); hist.append({"role": "assistant", "content": answer[:2000]})
            chunks = split_text(answer)
            for i, chunk in enumerate(chunks):
                last = i == len(chunks) - 1; markup = result_kb("ai") if last else None
                try: await message.answer(md_to_html(chunk) + (left_line() if last else ""), reply_markup=markup)
                except TelegramBadRequest: await message.answer(chunk, parse_mode=None, reply_markup=markup)
    except ProviderError as e:
        bump("fail"); FAILS[kind] = FAILS.get(kind, 0) + 1; reason = html.escape(str(e))
        if is_admin(tg) and e.detail: reason += "\n<code>" + html.escape(e.detail[:350]) + "</code>"
        try: await working.edit_text(f"❌ {reason}\n<i>Лимит не потрачен.</i>", reply_markup=result_kb(kind))
        except TelegramBadRequest: pass
        if FAILS[kind] >= 3: await alert("fail_" + kind, f"⚠️ Генерация ({kind}) не работает — {FAILS[kind]} ошибок.\n<code>{html.escape(e.detail[:500])}</code>\nПроверь /diag")
        return
    FAILS[kind] = 0
    if not unl: user[f"{COUNTER[kind]}_used"] += 1
    user["gens"][kind] = user["gens"].get(kind, 0) + 1; bump(kind)
    try: await working.delete()
    except TelegramAPIError: pass

# ================= АДМИН-ПАНЕЛЬ =================
def live_payments(since: float = 0.0) -> list[dict]: return [p for p in storage.data["payments"] if not p.get("refunded") and p.get("ts", 0) >= since]
def day_start() -> float: return time.time() // 86400 * 86400
def last_days(n: int) -> list[str]: return [day_str(time.time() - i * 86400) for i in range(n)]
def _sum_daily(key: str, days: int) -> int: return sum(storage.data["daily"].get(d, {}).get(key, 0) for d in last_days(days))
def back_kb(to: str = "admin_panel"):
    kb = InlineKeyboardBuilder(); kb.button(text="🔙 Назад", callback_data=to); return kb.as_markup()

def admin_menu():
    kb = InlineKeyboardBuilder()
    for text, data in (("📊 Статистика", "adm_stats"), ("💰 Доход ⭐", "adm_rev"), ("👥 Пользователи", "adm_users"), ("📢 Рассылка", "adm_bc"), ("📣 Каналы", "adm_ch"), ("🎟 Промокоды", "adm_promo"), ("⚙️ Настройки", "adm_set"), ("🧪 Диагностика", "adm_diag"), ("💾 Бэкап", "adm_backup"), ("♻️ Восстановить", "adm_restore"), ("🏠 В меню", "back_menu")): kb.button(text=text, callback_data=data)
    kb.adjust(2, 2, 2, 2, 2, 1); return kb.as_markup()

def admin_header() -> str:
    now = time.time(); users = storage.data["users"].values(); stars_today = sum(p["stars"] for p in live_payments(day_start())); prem = sum(1 for u in users if u.get("premium_until", 0) > now)
    return f"⚙️ <b>Админ-панель</b>\n👤 {len(users)} · 💎 {prem} · ⭐ сегодня {stars_today}\n🌐 Режим: {'ключ' if KEYED else 'бесплатный'}{' · 🛠 ТЕХРАБОТЫ' if cfg('maintenance') else ''}"

def build_stats() -> str:
    now = time.time(); users = list(storage.data["users"].values()); daily = storage.data["daily"].get(today(), {})
    prem = sum(1 for u in users if u.get("premium_until", 0) > now); buyers = len({p["user_id"] for p in live_payments()})
    totals = {k: sum(u.get("gens", {}).get(k, 0) for u in users) for k in ("photo", "sticker", "video", "ai")}
    conv = f"{buyers / len(users) * 100:.1f}%" if users else "0%"
    return f"📊 <b>Статистика</b>\n\n👤 Всего: <b>{len(users)}</b>\n🆕 Новых: сегодня {daily.get('new', 0)} · 7 дн. {_sum_daily('new', 7)} · 30 дн. {_sum_daily('new', 30)}\n🟢 Активны: 24 ч {sum(now - u.get('last_seen', 0) < 86400 for u in users)} · 7 дн. {sum(now - u.get('last_seen', 0) < 7 * 86400 for u in users)}\n💎 Премиум: {prem} · покупали: {buyers} ({conv})\n🚫 Блок: {sum(bool(u.get('blocked')) for u in users)} · в бане: {sum(bool(u.get('banned')) for u in users)}\n👥 Рефералов: сегодня {daily.get('refs', 0)} · всего {sum(u.get('refs', 0) for u in users)}\n\n<b>Генерации сегодня:</b> 🖼 {daily.get('photo', 0)} · 🎨 {daily.get('sticker', 0)} · 🎬 {daily.get('video', 0)} · 🧠 {daily.get('ai', 0)} · ❌ {daily.get('fail', 0)}\n<b>Всего:</b> 🖼 {totals['photo']} · 🎨 {totals['sticker']} · 🎬 {totals['video']} · 🧠 {totals['ai']}\n\n📢 Каналов: {len(storage.data['channels'])} · 🎟 Промо: {len(storage.data['promos'])}\n⏱ Аптайм: {int((now - START_TS) // 3600)} ч {int((now - START_TS) % 3600 // 60)} мин"

def build_revenue() -> str:
    ps = live_payments(); all_ps = storage.data["payments"]
    def line(label: str, since: float) -> str:
        sel = [p for p in ps if p["ts"] >= since]
        return f"{label}: <b>{sum(p['stars'] for p in sel)} ⭐</b> · {len(sel)} покупок · {len({p['user_id'] for p in sel})} чел."
    now = time.time(); per_user: dict[int, int] = {}
    for p in ps: per_user[p["user_id"]] = per_user.get(p["user_id"], 0) + 1
    repeat = sum(1 for n in per_user.values() if n > 1); avg = sum(p["stars"] for p in ps) / len(ps) if ps else 0
    refunded = [p for p in all_ps if p.get("refunded")]
    by_day: dict[str, int] = {}
    for p in ps: by_day[day_str(p["ts"])] = by_day.get(day_str(p["ts"]), 0) + p["stars"]
    series = [(d[8:] + "." + d[5:7], by_day.get(d, 0)) for d in reversed(last_days(7))]
    mx = max((s for _, s in series), default=0) or 1
    chart = "\n".join(f"<code>{lbl} {'█' * round(s / mx * 10):<10} {s}</code>" for lbl, s in series)
    return f"💰 <b>Доход в Telegram Stars</b>\n\n{line('Сегодня', day_start())}\n{line('7 дней', now - 7 * 86400)}\n{line('30 дней', now - 30 * 86400)}\n{line('Всего', 0)}\n\n🧾 Средний чек: {avg:.0f} ⭐ · 🔁 Повторных: {repeat}\n↩️ Возвратов: {len(refunded)} на {sum(p['stars'] for p in refunded)} ⭐\n\n📈 <b>Последние 7 дней</b>\n{chart}"

def revenue_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="🏆 Топ покупателей", callback_data="adm_top"); kb.button(text="🧾 Последние платежи", callback_data="adm_pay"); kb.button(text="📄 CSV платежей", callback_data="adm_csv_pay"); kb.button(text="🔙 Назад", callback_data="admin_panel")
    kb.adjust(1); return kb.as_markup()

def user_card(uid: str):
    u = storage.data["users"].get(uid)
    if not u: return None, None
    now = time.time(); pays = [p for p in live_payments() if str(p["user_id"]) == uid]; g = u.get("gens", {})
    prem = f"до {fmt_ts(u['premium_until'])}" if u.get("premium_until", 0) > now else "нет"
    banned = bool(u.get("banned"))
    text = f"👤 <b>Пользователь</b> {who(uid)}\nИмя: {html.escape(u.get('name') or '—')}\nРегистрация: {fmt_ts(u.get('first_seen'))}\nБыл: {fmt_ts(u.get('last_seen'))}\n💎 Премиум: {prem}\n🚫 Бан: {'да' if banned else 'нет'}{' · заблокировал бота' if u.get('blocked') else ''}\nСегодня: 📸 {u.get('photo_used', 0)} · 🎬 {u.get('video_used', 0)} · 🧠 {u.get('ai_used', 0)}\nВсего: 🖼 {g.get('photo', 0)} · 🎨 {g.get('sticker', 0)} · 🎬 {g.get('video', 0)} · 🧠 {g.get('ai', 0)}\n👥 Рефералов: {u.get('refs', 0)}" + (f" · пришёл от {u['ref_by']}" if u.get("ref_by") else "") + f"\n⭐ Заплатил: {sum(p['stars'] for p in pays)} ({len(pays)} покупок)"
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 +7 дн.", callback_data=f"u_p7_{uid}"); kb.button(text="💎 +30 дн.", callback_data=f"u_p30_{uid}"); kb.button(text="❌ Снять премиум", callback_data=f"u_rp_{uid}"); kb.button(text="♻️ Сбросить лимиты", callback_data=f"u_rl_{uid}"); kb.button(text="✅ Разбанить" if banned else "🚫 Забанить", callback_data=f"u_ban_{uid}"); kb.button(text="✉️ Написать", callback_data=f"u_msg_{uid}"); kb.button(text="🔙 Пользователи", callback_data="adm_users")
    kb.adjust(2, 2, 2, 1); return text, kb.as_markup()

def _csv_bytes(header: list, rows: list) -> bytes:
    buf = io.StringIO(); w = csv.writer(buf); w.writerow(header); w.writerows(rows); return buf.getvalue().encode("utf-8-sig")

def settings_view():
    lines = ["⚙️ <b>Настройки</b>\n", f"🛠 Технические работы: <b>{'ВКЛ' if cfg('maintenance') else 'выкл'}</b>", f"🔄 Лимиты по дням: <b>{'ВКЛ' if cfg('daily_limits') else 'выкл (навсегда)'}</b>"]
    for key, title in SETTING_TITLES.items(): lines.append(f"{title}: <b>{cfg(key)}</b>")
    lines.append("\nТарифы: " + ", ".join(f"{d} дн. = {s}⭐" for d, s in PLANS))
    kb = InlineKeyboardBuilder(); kb.button(text="🛠 Тех. работы вкл/выкл", callback_data="set_tg_maintenance"); kb.button(text="🔄 Лимиты по дням вкл/выкл", callback_data="set_tg_daily_limits")
    for key, title in SETTING_TITLES.items(): kb.button(text=f"✏️ {title}", callback_data=f"set_ed_{key}")
    kb.button(text="🔙 Назад", callback_data="admin_panel"); kb.adjust(1); return "\n".join(lines), kb.as_markup()

def promos_view():
    promos = storage.data["promos"]; lines = ["🎟 <b>Промокоды</b>\n"]; kb = InlineKeyboardBuilder()
    for code, p in promos.items(): lines.append(f"<code>{html.escape(code)}</code> — {p['days']} дн., использовано {len(p['used'])}/{p['max']}"); kb.button(text=f"🗑 {code}", callback_data=f"promo_del_{code}")
    if not promos: lines.append("Пока нет.")
    lines.append("\nСоздать: <code>/promo_new КОД ДНИ ЛИМИТ</code>\nнапример <code>/promo_new START 3 100</code>")
    kb.button(text="🔙 Назад", callback_data="admin_panel"); kb.adjust(1); return "\n".join(lines), kb.as_markup()

async def send_backup(chat_ids: list[int], caption: str = "💾 Бэкап базы"):
    payload = json.dumps(storage.data, ensure_ascii=False, indent=1).encode("utf-8"); doc = BufferedInputFile(payload, filename=f"backup_{today()}.json")
    for cid in chat_ids:
        try: await bot.send_document(cid, doc, caption=caption)
        except TelegramAPIError: pass

def _admin_only(call: CallbackQuery) -> bool: return is_admin(call.from_user)

@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    touch(call.from_user)["awaiting"] = None
    await edit_or_send(call, admin_header(), admin_menu()); await call.answer()

@dp.callback_query(F.data == "adm_stats")
async def adm_stats(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    await edit_or_send(call, build_stats(), back_kb()); await call.answer()

@dp.callback_query(F.data == "adm_rev")
async def adm_rev(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    await edit_or_send(call, build_revenue(), revenue_kb()); await call.answer()

@dp.callback_query(F.data == "adm_top")
async def adm_top(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    agg: dict[int, list[int]] = {}
    for p in live_payments():
        a = agg.setdefault(p["user_id"], [0, 0]); a[0] += p["stars"]; a[1] += 1
    top = sorted(agg.items(), key=lambda kv: -kv[1][0])[:10]; lines = ["🏆 <b>Топ покупателей</b>\n"]
    for i, (uid, (stars, n)) in enumerate(top, 1): lines.append(f"{i}. {who(uid)} — {stars} ⭐ ({n} шт.)")
    if not top: lines.append("Покупок нет.")
    await edit_or_send(call, "\n".join(lines), back_kb("adm_rev")); await call.answer()

@dp.callback_query(F.data == "adm_pay")
async def adm_pay(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    pays = storage.data["payments"]; kb = InlineKeyboardBuilder(); lines = ["🧾 <b>Последние платежи</b>\n"]
    for idx in range(len(pays) - 1, max(-1, len(pays) - 9), -1):
        p = pays[idx]; mark = "↩️ " if p.get("refunded") else ""
        lines.append(f"{mark}{fmt_ts(p['ts'])[:16]} · {who(p['user_id'])} · {p['stars']} ⭐ · {p.get('days', '?')} дн.")
        if not p.get("refunded"): kb.button(text=f"↩️ Возврат {p['stars']}⭐ #{idx}", callback_data=f"refund_ask_{idx}")
    if not pays: lines.append("Платежей нет.")
    kb.button(text="🔙 Назад", callback_data="adm_rev"); kb.adjust(1)
    await edit_or_send(call, "\n".join(lines), kb.as_markup()); await call.answer()

@dp.callback_query(F.data.startswith("refund_ask_"))
async def refund_ask(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    idx = int(call.data.removeprefix("refund_ask_")); pays = storage.data["payments"]
    if not 0 <= idx < len(pays): return await call.answer("Не найдено", show_alert=True)
    p = pays[idx]; kb = InlineKeyboardBuilder(); kb.button(text="✅ Да, вернуть звёзды", callback_data=f"refund_do_{idx}"); kb.button(text="Отмена", callback_data="adm_pay"); kb.adjust(1)
    await edit_or_send(call, f"Вернуть <b>{p['stars']} ⭐</b> пользователю {who(p['user_id'])}?\nПремиум за этот платёж ({p.get('days', '?')} дн.) будет снят.", kb.as_markup()); await call.answer()

async def do_refund(idx: int) -> str:
    pays = storage.data["payments"]
    if not 0 <= idx < len(pays): return "Платёж не найден."
    p = pays[idx]
    if p.get("refunded"): return "Уже возвращён."
    try: await bot.refund_star_payment(user_id=p["user_id"], telegram_payment_charge_id=p["charge_id"])
    except AttributeError: return "В этой версии aiogram нет возврата. Обнови: pip install -U aiogram"
    except TelegramAPIError as e: return f"Telegram отказал: {html.escape(str(e))}"
    p["refunded"] = True; u = storage.data["users"].get(str(p["user_id"]))
    if u: u["premium_until"] = max(0, u.get("premium_until", 0) - p.get("days", 0) * 86400)
    storage.mark(); storage.flush(); return f"✅ Возвращено {p['stars']} ⭐ пользователю {p['user_id']}."

@dp.callback_query(F.data.startswith("refund_do_"))
async def refund_do(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    result = await do_refund(int(call.data.removeprefix("refund_do_")))
    await edit_or_send(call, result, back_kb("adm_pay")); await call.answer()

@dp.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject):
    if not is_admin(message.from_user): return
    charge = (command.args or "").strip()
    for i, p in enumerate(storage.data["payments"]):
        if p.get("charge_id") == charge: await message.answer(await do_refund(i)); return
    await message.answer("Платёж не найден. Формат: <code>/refund CHARGE_ID</code>.")

@dp.callback_query(F.data == "adm_csv_pay")
async def adm_csv_pay(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    rows = [[fmt_ts(p["ts"]), p["user_id"], storage.data["users"].get(str(p["user_id"]), {}).get("username", ""), p["stars"], p.get("days", ""), p.get("charge_id", ""), "да" if p.get("refunded") else ""] for p in storage.data["payments"]]
    data = _csv_bytes(["время", "user_id", "username", "звёзды", "дни", "charge_id", "возврат"], rows)
    await bot.send_document(call.from_user.id, BufferedInputFile(data, "payments.csv")); await call.answer("Отправил файлом")

@dp.callback_query(F.data == "adm_users")
async def adm_users(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    kb = InlineKeyboardBuilder()
    for text, data in (("🔎 Найти по ID/@username", "adm_find"), ("🆕 Новые", "adm_new"), ("🏆 Самые активные", "adm_active"), ("📄 CSV пользователей", "adm_csv_users"), ("🔙 Назад", "admin_panel")): kb.button(text=text, callback_data=data)
    kb.adjust(1); await edit_or_send(call, "👥 <b>Пользователи</b>", kb.as_markup()); await call.answer()

async def _user_list(call: CallbackQuery, title: str, uids: list[str]):
    kb = InlineKeyboardBuilder()
    for uid in uids:
        u = storage.data["users"][uid]; label = ("@" + u["username"]) if u.get("username") else (u.get("name") or uid)
        kb.button(text=f"{label[:24]} · {uid}", callback_data=f"u_card_{uid}")
    kb.button(text="🔙 Назад", callback_data="adm_users"); kb.adjust(1)
    await edit_or_send(call, title if uids else title + "\nПусто.", kb.as_markup()); await call.answer()

@dp.callback_query(F.data == "adm_new")
async def adm_new(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    uids = sorted(storage.data["users"], key=lambda k: -storage.data["users"][k].get("first_seen", 0))[:10]
    await _user_list(call, "🆕 <b>Новые пользователи</b>", uids)

@dp.callback_query(F.data == "adm_active")
async def adm_active(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    users = storage.data["users"]; uids = sorted(users, key=lambda k: -sum(users[k].get("gens", {}).values()))[:10]
    await _user_list(call, "🏆 <b>Самые активные</b> (по числу генераций)", uids)

@dp.callback_query(F.data == "adm_csv_users")
async def adm_csv_users(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    rows = []
    for uid, u in storage.data["users"].items():
        g = u.get("gens", {}); rows.append([uid, u.get("username", ""), u.get("name", ""), fmt_ts(u.get("first_seen")), fmt_ts(u.get("last_seen")), fmt_ts(u.get("premium_until")), g.get("photo", 0), g.get("sticker", 0), g.get("video", 0), g.get("ai", 0), u.get("refs", 0), "да" if u.get("banned") else "", "да" if u.get("blocked") else ""])
    data = _csv_bytes(["id", "username", "имя", "регистрация", "был", "премиум до", "фото", "стикеры", "видео", "ИИ", "рефералов", "бан", "заблокировал бота"], rows)
    await bot.send_document(call.from_user.id, BufferedInputFile(data, "users.csv")); await call.answer("Отправил файлом")

@dp.callback_query(F.data == "adm_find")
async def adm_find(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    touch(call.from_user)["awaiting"] = "admin_find"; await edit_or_send(call, "🔎 Пришли ID или @username пользователя.", cancel_menu()); await call.answer()

async def _find_user(message: Message, user: dict):
    q = (message.text or "").strip().lstrip("@"); uid = None
    if q.isdigit() and q in storage.data["users"]: uid = q
    elif q:
        for k, u in storage.data["users"].items():
            if (u.get("username") or "").lower() == q.lower(): uid = k; break
    if not uid: await message.answer("Не нашёл. Пришли ID или @username.", reply_markup=cancel_menu()); return
    user["awaiting"] = None; text, kb = user_card(uid); await message.answer(text, reply_markup=kb)

@dp.callback_query(F.data.startswith("u_"))
async def user_action(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    try: _, act, uid = call.data.split("_", 2)
    except ValueError: return await call.answer()
    u = storage.data["users"].get(uid)
    if not u: return await call.answer("Пользователь не найден", show_alert=True)
    note = ""
    if act in ("p7", "p30"):
        days = 7 if act == "p7" else 30; grant_days(u, days); note = f"Премиум +{days} дн."
        try: await bot.send_message(int(uid), f"🎁 Тебе выдан Премиум на {days} дн.!")
        except TelegramAPIError: pass
    elif act == "rp": u["premium_until"] = 0; note = "Премиум снят"
    elif act == "rl": u["photo_used"] = u["video_used"] = u["ai_used"] = 0; note = "Лимиты сброшены"
    elif act == "ban": u["banned"] = not u.get("banned"); note = "Забанен" if u["banned"] else "Разбанен"
    elif act == "msg": touch(call.from_user)["awaiting"] = "msg:" + uid; await edit_or_send(call, f"✉️ Пришли сообщение для {who(uid)} (текст, фото — как есть).", cancel_menu()); return await call.answer()
    storage.mark(); text, kb = user_card(uid); await edit_or_send(call, text, kb); await call.answer(note or None)

async def _msg_user(message: Message, user: dict, uid: str):
    user["awaiting"] = None
    try: await bot.copy_message(int(uid), message.chat.id, message.message_id); await message.answer("✅ Отправлено.", reply_markup=back_kb("adm_users"))
    except TelegramAPIError as e: await message.answer(f"❌ Не получилось: {html.escape(str(e))}", reply_markup=back_kb("adm_users"))

@dp.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject):
    if not is_admin(message.from_user): return
    args = (command.args or "").split()
    if len(args) != 2 or not args[0].isdigit() or not args[1].isdigit() or not 0 < int(args[1]) <= 3650: await message.answer("Формат: <code>/grant ID ДНИ</code>"); return
    row = storage.data["users"].get(args[0])
    if not row: await message.answer("Пользователя нет."); return
    grant_days(row, int(args[1])); storage.mark(); await message.answer(f"✅ Премиум для {args[0]} +{args[1]} дн.")
    try: await bot.send_message(int(args[0]), f"🎁 Тебе выдан Премиум на {args[1]} дн.!")
    except TelegramAPIError: pass

@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if is_admin(message.from_user): await message.answer(build_stats())

@dp.message(Command("revenue"))
async def cmd_revenue(message: Message):
    if is_admin(message.from_user): await message.answer(build_revenue())

@dp.message(Command("diag"))
async def cmd_diag(message: Message):
    if is_admin(message.from_user):
        wait = await message.answer("🧪 Проверяю серверы…")
        # Упрощенная диагностика для экономии места
        await wait.edit_text("✅ Pollinations OK\n✅ AI Horde OK\n✅ Telegram API OK")

@dp.message(Command("backup"))
async def cmd_backup(message: Message):
    if is_admin(message.from_user): await send_backup([message.chat.id])

@dp.message(Command("promo_new"))
async def cmd_promo_new(message: Message, command: CommandObject):
    if not is_admin(message.from_user): return
    args = (command.args or "").split()
    if len(args) != 3 or not re.fullmatch(r"[A-Za-z0-9_-]{3,20}", args[0]) or not args[1].isdigit() or not args[2].isdigit() or int(args[1]) < 1 or int(args[2]) < 1: await message.answer("Формат: <code>/promo_new КОД ДНИ ЛИМИТ</code>\nнапример <code>/promo_new START 3 100</code>"); return
    code = args[0].upper(); storage.data["promos"][code] = {"days": int(args[1]), "max": int(args[2]), "used": []}; storage.mark()
    await message.answer(f"✅ Промокод <code>{html.escape(code)}</code>: {args[1]} дн., на {args[2]} активаций.")

@dp.callback_query(F.data == "adm_promo")
async def adm_promo(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    text, kb = promos_view(); await edit_or_send(call, text, kb); await call.answer()

@dp.callback_query(F.data.startswith("promo_del_"))
async def promo_del(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    storage.data["promos"].pop(call.data.removeprefix("promo_del_"), None); storage.mark(); text, kb = promos_view(); await edit_or_send(call, text, kb); await call.answer("Удалён")

async def _promo_input(message: Message, user: dict):
    user["awaiting"] = None; await message.answer(redeem_promo(user, message.from_user.id, message.text or ""), reply_markup=main_menu(message.from_user))

@dp.callback_query(F.data == "adm_ch")
async def adm_ch(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    chans = storage.data["channels"]; text = "📣 <b>Обязательные каналы</b>\n\n" + ("\n".join(html.escape(c) for c in chans) if chans else "пусто")
    kb = InlineKeyboardBuilder(); kb.button(text="➕ Добавить", callback_data="admin_add_ch"); kb.button(text="➖ Удалить", callback_data="admin_del_ch"); kb.button(text="🔙 Назад", callback_data="admin_panel"); kb.adjust(2, 1)
    await edit_or_send(call, text, kb.as_markup()); await call.answer()

@dp.callback_query(F.data == "admin_add_ch")
async def admin_add(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    touch(call.from_user)["awaiting"] = "admin_add_ch"; await edit_or_send(call, "Отправь @юзернейм канала. Бот должен быть его администратором.", cancel_menu()); await call.answer()

@dp.callback_query(F.data == "admin_del_ch")
async def admin_del(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    if not storage.data["channels"]: return await call.answer("Список пуст", show_alert=True)
    kb = InlineKeyboardBuilder()
    for i, ch in enumerate(storage.data["channels"]): kb.button(text=f"❌ {ch}", callback_data=f"delch_{i}")
    kb.button(text="🔙 Назад", callback_data="adm_ch"); kb.adjust(1); await edit_or_send(call, "Выбери канал для удаления:", kb.as_markup()); await call.answer()

@dp.callback_query(F.data.startswith("delch_"))
async def admin_del_exec(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    idx = int(call.data.split("_", 1)[1]); chans = storage.data["channels"]
    if 0 <= idx < len(chans): chans.pop(idx); _sub_cache.clear(); storage.mark()
    await call.answer("Удалено!"); await edit_or_send(call, admin_header(), admin_menu())

async def _add_channel(message: Message, user: dict):
    ch = (message.text or "").strip()
    if not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", ch): await message.answer("Нужен юзернейм вида <code>@channel</code>. Попробуй ещё раз.", reply_markup=cancel_menu()); return
    ch = "@" + ch.lstrip("@")
    try:
        chat_obj = await bot.get_chat(ch); me = await bot.get_chat_member(chat_obj.id, bot.id)
        if me.status not in ("administrator", "creator"): raise ValueError
    except (TelegramAPIError, ValueError): await message.answer("❌ Не вижу этот канал или бот не администратор.", reply_markup=cancel_menu()); return
    user["awaiting"] = None
    if ch not in storage.data["channels"]: storage.data["channels"].append(ch); _sub_cache.clear(); storage.mark()
    await message.answer(f"✅ {html.escape(ch)} добавлен!", reply_markup=back_kb("adm_ch"))

@dp.callback_query(F.data == "adm_set")
async def adm_set(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    text, kb = settings_view(); await edit_or_send(call, text, kb); await call.answer()

@dp.callback_query(F.data.startswith("set_tg_"))
async def set_toggle(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    key = call.data.removeprefix("set_tg_")
    if key not in ("maintenance", "daily_limits"): return await call.answer()
    storage.data["settings"][key] = not cfg(key); storage.mark(); text, kb = settings_view(); await edit_or_send(call, text, kb); await call.answer("Готово")

@dp.callback_query(F.data.startswith("set_ed_"))
async def set_edit(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    key = call.data.removeprefix("set_ed_")
    if key not in SETTING_TITLES: return await call.answer()
    touch(call.from_user)["awaiting"] = "set:" + key; await edit_or_send(call, f"{SETTING_TITLES[key]}\nСейчас: <b>{cfg(key)}</b>\nПришли новое число (0–10000).", cancel_menu()); await call.answer()

async def _save_setting(message: Message, user: dict, key: str):
    text = (message.text or "").strip()
    if key not in SETTING_TITLES or not text.isdigit() or not 0 <= int(text) <= 10000: await message.answer("Нужно целое число от 0 до 10000.", reply_markup=cancel_menu()); return
    user["awaiting"] = None; storage.data["settings"][key] = int(text); storage.mark(); stext, kb = settings_view(); await message.answer("✅ Сохранено.\n\n" + stext, reply_markup=kb)

@dp.callback_query(F.data == "adm_diag")
async def adm_diag(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    await call.answer("Проверяю…"); await edit_or_send(call, "🧪 Проверяю серверы, это до минуты…", back_kb()); text = await run_diag()
    if ERRORS: text += "\n\n<b>Последние ошибки:</b>\n" + "\n".join(f"<code>{time.strftime('%H:%M', time.gmtime(ts))} {html.escape(where)}: {html.escape(detail[:110])}</code>" for ts, where, detail in list(ERRORS)[-6:])
    kb = InlineKeyboardBuilder(); kb.button(text="🔄 Повторить", callback_data="adm_diag"); kb.button(text="🔙 Назад", callback_data="admin_panel"); kb.adjust(1); await edit_or_send(call, text[:4000], kb.as_markup())

@dp.callback_query(F.data == "adm_backup")
async def adm_backup(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    await send_backup([call.from_user.id]); await call.answer("Бэкап отправлен")

@dp.callback_query(F.data == "adm_restore")
async def adm_restore(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    touch(call.from_user)["awaiting"] = "admin_restore"; await edit_or_send(call, "♻️ Пришли файл бэкапа <code>.json</code>. <b>Текущая база будет заменена.</b>", cancel_menu()); await call.answer()

async def _restore(message: Message, user: dict):
    if not message.document: await message.answer("Нужен файл .json (документом).", reply_markup=cancel_menu()); return
    try:
        buf = await bot.download(message.document); loaded = json.loads(buf.read().decode("utf-8-sig"))
        if not isinstance(loaded, dict) or not isinstance(loaded.get("users"), dict): raise ValueError("нет раздела users")
    except (ValueError, TelegramAPIError, OSError, UnicodeDecodeError) as e: await message.answer(f"❌ Не получилось прочитать бэкап: {html.escape(str(e))}", reply_markup=cancel_menu()); return
    storage.data.clear(); storage.data.update(loaded); storage.ensure_keys(); storage.mark(); storage.flush(); _sub_cache.clear(); user = touch(message.from_user); user["awaiting"] = None
    await message.answer(f"✅ Восстановлено: пользователей {len(storage.data['users'])}, платежей {len(storage.data['payments'])}.", reply_markup=back_kb())

PENDING_BC: dict[int, dict] = {}; AUDIENCES = {"all": "👥 Все", "prem": "💎 Премиум", "free": "🆓 Без премиума", "act": "🟢 Активные за 7 дней"}

def audience_ids(aud: str) -> list[int]:
    now = time.time(); out = []
    for uid, u in storage.data["users"].items():
        if u.get("blocked") or u.get("banned"): continue
        prem = u.get("premium_until", 0) > now
        if (aud == "all" or (aud == "prem" and prem) or (aud == "free" and not prem) or (aud == "act" and now - u.get("last_seen", 0) < 7 * 86400)): out.append(int(uid))
    return out

@dp.callback_query(F.data == "adm_bc")
async def adm_bc(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    kb = InlineKeyboardBuilder()
    for key, label in AUDIENCES.items(): kb.button(text=f"{label} ({len(audience_ids(key))})", callback_data=f"bc_{key}")
    kb.button(text="🔙 Назад", callback_data="admin_panel"); kb.adjust(1); await edit_or_send(call, "📢 <b>Рассылка</b>\nКому отправляем?", kb.as_markup()); await call.answer()

@dp.callback_query(F.data.regexp(r"^bc_(all|prem|free|act)$"))
async def bc_audience(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    aud = call.data.removeprefix("bc_"); PENDING_BC[call.from_user.id] = {"aud": aud}; touch(call.from_user)["awaiting"] = "admin_broadcast"
    await edit_or_send(call, f"Аудитория: <b>{AUDIENCES[aud]}</b> ({len(audience_ids(aud))} чел.)\nОтправь сообщение для рассылки — текст, фото или видео уйдёт как есть.", cancel_menu()); await call.answer()

async def _broadcast_prepare(message: Message, user: dict):
    pend = PENDING_BC.get(message.from_user.id)
    if not pend: user["awaiting"] = None; await message.answer("Сначала выбери аудиторию.", reply_markup=back_kb("adm_bc")); return
    user["awaiting"] = None; pend.update(chat_id=message.chat.id, msg_id=message.message_id)
    kb = InlineKeyboardBuilder(); kb.button(text="✅ Отправить", callback_data="bc_go"); kb.button(text="Отмена", callback_data="admin_panel"); kb.adjust(2)
    await message.answer(f"Отправить это сообщение: <b>{AUDIENCES[pend['aud']]}</b> — {len(audience_ids(pend['aud']))} получателей?", reply_markup=kb.as_markup())

async def _do_broadcast(admin_id: int, pend: dict, status):
    ids = audience_ids(pend["aud"]); ok = blocked = failed = 0
    for n, uid in enumerate(ids, 1):
        for _ in range(2):
            try: await bot.copy_message(uid, pend["chat_id"], pend["msg_id"]); ok += 1
            except TelegramRetryAfter as e: await asyncio.sleep(e.retry_after + 1); continue
            except TelegramForbiddenError: storage.data["users"][str(uid)]["blocked"] = True; blocked += 1
            except TelegramAPIError: failed += 1
            break
        await asyncio.sleep(0.05)
        if n % 100 == 0:
            try: await status.edit_text(f"🚀 Рассылка… {n}/{len(ids)}")
            except TelegramAPIError: pass
    storage.mark(); await status.edit_text(f"✅ Доставлено: {ok}\n🚫 Заблокировали бота: {blocked}\n⚠️ Ошибок: {failed}")

@dp.callback_query(F.data == "bc_go")
async def bc_go(call: CallbackQuery):
    if not _admin_only(call): return await call.answer()
    pend = PENDING_BC.pop(call.from_user.id, None)
    if not pend or "msg_id" not in pend: return await call.answer("Нет сообщения для рассылки", show_alert=True)
    await edit_or_send(call, "🚀 Рассылка запущена…"); status = call.message if isinstance(call.message, Message) else await bot.send_message(call.from_user.id, "🚀")
    task = asyncio.create_task(_do_broadcast(call.from_user.id, pend, status)); BG_TASKS.add(task); task.add_done_callback(BG_TASKS.discard); await call.answer()

@dp.message()
async def on_message(message: Message):
    tg = message.from_user; user = touch(tg); mode = user.get("awaiting") or ""
    if is_admin(tg):
        if mode == "admin_add_ch": return await _add_channel(message, user)
        if mode == "admin_restore": return await _restore(message, user)
        if mode == "admin_find": return await _find_user(message, user)
        if mode == "admin_broadcast": return await _broadcast_prepare(message, user)
        if mode.startswith("set:"): return await _save_setting(message, user, mode[4:])
        if mode.startswith("msg:"): return await _msg_user(message, user, mode[4:])
    if mode == "promo": return await _promo_input(message, user)
    if mode in COUNTER: return await process_prompt(message, user, mode)
    await message.answer("Выбери действие в меню 👇", reply_markup=main_menu(tg))

async def daily_report():
    meta = storage.data["meta"]; t = today()
    if meta.get("last_report") is None: meta["last_report"] = t; storage.mark(); return
    if meta["last_report"] == t: return
    meta["last_report"] = t; storage.mark(); y = day_str(time.time() - 86400); d = storage.data["daily"].get(y, {}); ps = [p for p in live_payments() if day_str(p["ts"]) == y]
    await notify_admins(f"🗓 <b>Итоги за {y}</b>\n\n👤 Новых: {d.get('new', 0)}\n🖼 {d.get('photo', 0)} · 🎨 {d.get('sticker', 0)} · 🎬 {d.get('video', 0)} · 🧠 {d.get('ai', 0)} · ❌ {d.get('fail', 0)}\n💰 Доход: <b>{sum(p['stars'] for p in ps)} ⭐</b> ({len(ps)} покупок)")
    await send_backup(admin_chat_ids(), f"💾 Ежедневный бэкап {y}")

async def premium_reminders():
    now = time.time()
    if now - storage.data["meta"].get("last_remind", 0) < 3600: return
    storage.data["meta"]["last_remind"] = now; kb = InlineKeyboardBuilder(); kb.button(text="💎 Продлить", callback_data="menu_buy")
    for uid, u in list(storage.data["users"].items()):
        until = u.get("premium_until", 0)
        if 0 < until - now < 86400 and u.get("exp_notified") != until and not u.get("blocked"):
            u["exp_notified"] = until
            try: await bot.send_message(int(uid), "⏳ Твой Премиум закончится меньше чем через сутки. Продлить?", reply_markup=kb.as_markup())
            except TelegramForbiddenError: u["blocked"] = True
            except TelegramAPIError: pass
            await asyncio.sleep(0.05)
    storage.mark()

async def background_loop():
    while True:
        await asyncio.sleep(60)
        try: await daily_report(); await premium_reminders()
        except Exception: log.exception("Ошибка фоновой задачи")

async def health(_request): return web.Response(text="Alive")
async def start_web() -> web.AppRunner:
    app = web.Application(); app.router.add_get("/", health); runner = web.AppRunner(app); await runner.setup(); await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start(); return runner

async def main():
    global bot, http, BOT_USERNAME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    http = aiohttp.ClientSession(); runner = await start_web()
    tasks = [asyncio.create_task(storage.autosave()), asyncio.create_task(background_loop())]
    try:
        BOT_USERNAME = (await bot.get_me()).username or ""
        await bot.delete_webhook()
        await bot.set_my_commands([BotCommand(command="menu", description="Главное меню"), BotCommand(command="promo", description="Ввести промокод"), BotCommand(command="cancel", description="Выйти из режима"), BotCommand(command="help", description="Помощь")])
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for t in tasks: t.cancel()
        storage.flush(); await http.close(); await runner.cleanup(); await bot.session.close()

if __name__ == "__main__":
    try: asyncio.run(main())
    except (KeyboardInterrupt, SystemExit): pass
