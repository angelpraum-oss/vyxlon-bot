import asyncio
import logging
import requests
import urllib.parse
import json
import os
import base64
import random
import time
from flask import Flask
import threading
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import LabeledPrice, PreCheckoutQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.utils.chat_action import ChatActionSender

# ================= НАСТРОЙКИ =================
BOT_TOKEN = "8920709597:AAFmUbX1YlzzsWA-VT1vlMhG3sHIGIMZO3k"
SUPPORT_USERNAME = "Vyx1on"
DB_FILE = "users_db.json"

ADMINS = ["Vyx1on", "zmvmn"] 

BONUS_PER_CHANNEL = 5 
BASE_PHOTO = 3
BASE_VIDEO = 3
BASE_AI = 5
PRICE_STARS = 100

PREMIUM_DAYS = 15 # Дней премиума
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ================= ВЕБ-СЕРВЕР =================
app = Flask(__name__)
@app.route('/')
def health_check(): return "Alive", 200
def run_web_server(): app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 8080)))
threading.Thread(target=run_web_server, daemon=True).start()

# ================= БАЗА =================
def load_db():
    if os.path.exists(DB_FILE):
        with open(DB_FILE, "r", encoding="utf-8") as f: return json.load(f)
    return {"users": {}, "channels": []}

def save_db(db):
    with open(DB_FILE, "w", encoding="utf-8") as f: json.dump(db, f, ensure_ascii=False, indent=4)

db = load_db()
if "users" not in db: db["users"] = {}
if "channels" not in db: db["channels"] = []

def get_user(user_id: int):
    uid = str(user_id)
    if uid not in db["users"]:
        db["users"][uid] = {
            "photo_used": 0, "video_used": 0, "ai_used": 0, 
            "premium_until": 0, "awaiting": None
        }
        save_db(db)
    return db["users"][uid]

def is_admin(username):
    return username in ADMINS

def is_premium_active(user_id):
    user = get_user(user_id)
    return user.get("premium_until", 0) > time.time()

async def check_subs(user_id: int):
    channels = db["channels"]
    if not channels: return True, 0 
    subs = 0
    for ch in channels:
        try:
            member = await bot.get_chat_member(chat_id=ch, user_id=user_id)
            if member.status in ["member", "administrator", "creator"]: subs += 1
        except: pass
    return subs == len(channels), subs

# ================= УМНЫЙ ИИ =================
async def ask_ai(prompt: str, system_prompt: str = "Ты — супер-умный ИИ. Отвечай кратко, четко и по делу.") -> str:
    urls = [
        f"https://text.pollinations.ai/{urllib.parse.quote(prompt)}?model=openai&system={urllib.parse.quote(system_prompt)}",
        f"https://text.pollinations.ai/{urllib.parse.quote(prompt)}?model=mistral&system={urllib.parse.quote(system_prompt)}",
        f"https://text.pollinations.ai/{urllib.parse.quote(prompt)}"
    ]
    for url in urls:
        try:
            res = await asyncio.to_thread(requests.get, url, timeout=40)
            if res.status_code == 200 and len(res.text) > 5: return res.text.strip()
        except: continue
    return "⚠️ Нейросеть сейчас перегружена. Попробуй через минуту."

# ================= ГЕНЕРАЦИИ =================
def gen_image(prompt: str, is_sticker=False) -> bytes:
    p_low = prompt.lower()
    if is_sticker:
        prompt = f"sticker, white background, {prompt}"
        w, h = 512, 512
    elif "аватар" in p_low or "avatar" in p_low or "аву" in p_low:
        prompt = f"profile picture, avatar, masterpiece, {prompt}"
        w, h = 512, 512
    else:
        w, h = 1024, 1024
        
    rand = random.randint(1, 100000)
    url = f"https://image.pollinations.ai/prompt/{urllib.parse.quote(prompt)}?width={w}&height={h}&nologo=true&model=flux&seed={rand}"
    res = requests.get(url, timeout=90)
    if res.status_code == 200 and len(res.content) > 1000: return res.content
    raise Exception("Сервера фото перегружены.")

def gen_video(prompt: str) -> bytes:
    api_url = "https://api.pixazo.ai/v1/video/generate" 
    payload = {"prompt": prompt, "model": "wan-t2v"}
    try:
        res = requests.post(api_url, json=payload, timeout=180)
        if res.status_code == 200:
            data = res.json()
            if "video_url" in data: return requests.get(data["video_url"], timeout=60).content
    except: pass
    raise Exception("Видео-сервер перегружен. Попробуй другой запрос.")

# ================= МЕНЮ =================
def main_menu(user_id, username):
    kb = InlineKeyboardBuilder()
    kb.button(text="🖼 Фото / Аватарка", callback_data="menu_photo")
    kb.button(text="🎬 Видео", callback_data="menu_video")
    kb.button(text="🎨 Стикер", callback_data="menu_sticker")
    kb.button(text="🧠 Умный ИИ", callback_data="menu_ai")
    kb.button(text="💻 Код-Помощник", callback_data="menu_code")
    kb.button(text="👤 Мой профиль", callback_data="menu_profile")
    kb.button(text="🎁 Бонусы", callback_data="menu_subs")
    kb.button(text="💎 Премиум", callback_data="menu_buy")
    if is_admin(username): kb.button(text="⚙️ Админка", callback_data="admin_panel")
    kb.adjust(2, 1, 1, 1, 1, 1)
    return kb.as_markup()

def admin_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить канал", callback_data="admin_add_ch")
    kb.button(text="➖ Удалить канал", callback_data="admin_del_ch")
    kb.button(text="📋 Список каналов", callback_data="admin_list_ch")
    kb.button(text="📢 Рассылка", callback_data="admin_broadcast")
    kb.button(text="🔙 Назад", callback_data="back_menu")
    kb.adjust(1)
    return kb.as_markup()

async def get_stats_text(user_id, username):
    user = get_user(user_id)
    
    if is_admin(username):
        return "👑 <b>Статус:</b> Администратор (Безлимит)\n📸 Фото: ∞ | 🎬 Видео: ∞ | 🧠 ИИ: ∞"
        
    if is_premium_active(user_id):
        days_left = int((user["premium_until"] - time.time()) / 86400) + 1
        return f"💎 <b>Статус:</b> Премиум (осталось {days_left} дн.)\n📸 Фото: ∞ | 🎬 Видео: ∞ | 🧠 ИИ: ∞"
        
    has_sub, subs_count = await check_subs(user_id)
    if not has_sub: return "⚠️ <b>Ты не подписан на каналы!</b> Нажми «Бонусы»."
        
    p = (BASE_PHOTO + subs_count*BONUS_PER_CHANNEL) - user["photo_used"]
    v = (BASE_VIDEO + subs_count*BONUS_PER_CHANNEL) - user["video_used"]
    a = (BASE_AI + subs_count*BONUS_PER_CHANNEL) - user["ai_used"]
    return f"🆓 <b>Статус:</b> Базовый\n📸 Фото: {max(0,p)} | 🎬 Видео: {max(0,v)} | 🧠 ИИ: {max(0,a)}"

# ================= ХЭНДЛЕРЫ =================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    username = message.from_user.username or ""
    stats = await get_stats_text(message.from_user.id, username)
    await message.answer(f"👋 <b>Привет, {message.from_user.first_name}!</b>\n\n{stats}\n\n<i>Выбирай действие:</i>", 
                         reply_markup=main_menu(message.from_user.id, username), parse_mode="HTML")

@dp.callback_query(F.data == "back_menu")
async def back_menu(call: types.CallbackQuery):
    username = call.from_user.username or ""
    user = get_user(call.from_user.id); user["awaiting"] = None; save_db(db)
    stats = await get_stats_text(call.from_user.id, username)
    await call.message.edit_text(f"Главное меню:\n\n{stats}", reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "menu_profile")
async def profile(call: types.CallbackQuery):
    username = call.from_user.username or ""
    stats = await get_stats_text(call.from_user.id, username)
    await call.message.edit_text(f"👤 <b>Твой профиль</b>\n\n{stats}", reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data.startswith("menu_"))
async def menu_handler(call: types.CallbackQuery):
    action = call.data.split("_")[1]
    username = call.from_user.username or ""
    
    if action == "buy":
        await call.message.answer_invoice(
            title=f"Премиум на {PREMIUM_DAYS} дней", 
            description="Безлимит на Фото, Видео и ИИ", 
            payload="buy", 
            provider_token="", 
            currency="XTR", 
            prices=[LabeledPrice(label="Премиум", amount=PRICE_STARS)]
        )
        await call.answer(); return
        
    if action == "subs":
        channels = db["channels"]
        if not channels: await call.answer("Нет обязательных каналов!", show_alert=True); return
        kb = InlineKeyboardBuilder()
        for ch in channels: kb.button(text=f"📢 Подписаться", url=f"https://t.me/{ch.replace('@', '')}")
        kb.button(text="✅ Я подписался", callback_data="check_subs")
        kb.adjust(1)
        await call.message.edit_text("Подпишись на каналы:", reply_markup=kb.as_markup())
        await call.answer(); return
        
    user = get_user(call.from_user.id)
    has_sub, _ = await check_subs(call.from_user.id)
    if not has_sub and not is_admin(username):
        await call.message.answer("❌ Подпишись на каналы!"); return

    user["awaiting"] = action; save_db(db)
    prompts = {
        "photo": "Отправь описание для фото (или напиши 'аватарка'):",
        "video": "Отправь описание для видео (рендер до 2 мин):",
        "sticker": "Отправь описание для стикера (сделаю на белом фоне):",
        "ai": "Напиши свой вопрос или задание для умного ИИ:",
        "code": "Напиши, какой код тебе нужен:"
    }
    await call.message.edit_text(prompts.get(action, "Отправь запрос:"), reply_markup=main_menu(call.from_user.id, username))
    await call.answer()

@dp.callback_query(F.data == "check_subs")
async def check_subs_btn(call: types.CallbackQuery):
    username = call.from_user.username or ""
    stats = await get_stats_text(call.from_user.id, username)
    await call.message.edit_text(f"Проверено!\n\n{stats}", reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer()

# --- АДМИНКА ---
@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    await call.message.edit_text("⚙️ <b>Админ-панель:</b>", reply_markup=admin_menu(), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "admin_list_ch")
async def admin_list(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    text = "📋 <b>Каналы:</b>\n" + ("\n".join(db["channels"]) if db["channels"] else "Пусто.")
    await call.message.edit_text(text, reply_markup=admin_menu(), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "admin_add_ch")
async def admin_add(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    get_user(call.from_user.id)["awaiting"] = "admin_add_ch"; save_db(db)
    await call.message.edit_text("Отправь @канал:", reply_markup=admin_menu())
    await call.answer()

@dp.callback_query(F.data == "admin_del_ch")
async def admin_del(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    if not db["channels"]: await call.answer("Пусто", show_alert=True); return
    kb = InlineKeyboardBuilder()
    for ch in db["channels"]: kb.button(text=f"❌ {ch}", callback_data=f"delch_{ch}")
    kb.button(text="🔙 Назад", callback_data="admin_panel"); kb.adjust(1)
    await call.message.edit_text("Выбери для удаления:", reply_markup=kb.as_markup())
    await call.answer()

@dp.callback_query(F.data.startswith("delch_"))
async def admin_del_exec(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    ch = call.data.split("_")[1]
    if ch in db["channels"]: db["channels"].remove(ch); save_db(db)
    await call.answer("Удален!", show_alert=True)
    await admin_panel(call)

@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    get_user(call.from_user.id)["awaiting"] = "admin_broadcast"; save_db(db)
    await call.message.edit_text("📢 Текст для рассылки:", reply_markup=admin_menu())
    await call.answer()

# --- ОБРАБОТКА ТЕКСТА ---
@dp.message(F.text)
async def handle_text(message: Message):
    user = get_user(message.from_user.id)
    action = user.get("awaiting")
    username = message.from_user.username or ""
    
    if action == "admin_add_ch" and is_admin(username):
        user["awaiting"] = None; ch = message.text.strip()
        if not ch.startswith("@"): ch = "@" + ch
        if ch not in db["channels"]: db["channels"].append(ch); save_db(db)
        await message.answer(f"✅ {ch} добавлен!", reply_markup=main_menu(message.from_user.id, username)); return

    if action == "admin_broadcast" and is_admin(username):
        user["awaiting"] = None; save_db(db)
        count = 0; await message.answer("🚀 Рассылка...")
        for uid in db["users"].keys():
            try:
                await bot.send_message(uid, f"📢 <b>Админ:</b>\n\n{message.text}", parse_mode="HTML")
                count += 1; await asyncio.sleep(0.05)
            except: pass
        await message.answer(f"✅ Доставлено: {count}", reply_markup=main_menu(message.from_user.id, username)); return
    
    if action in ["photo", "video", "sticker", "ai", "code"]:
        user["awaiting"] = None
        is_admin_acc = is_admin(username)
        is_prem = is_premium_active(message.from_user.id) # Проверка по времени
        has_sub, subs_count = await check_subs(message.from_user.id)
        limit = BASE_AI + subs_count*BONUS_PER_CHANNEL

        if action == "photo" or action == "sticker":
            if not (is_admin_acc or is_prem or user["photo_used"] < BASE_PHOTO + subs_count*BONUS_PER_CHANNEL):
                await message.answer("❌ Лимит фото исчерпан!", reply_markup=main_menu(message.from_user.id, username)); return
            msg = await message.answer("⏳ <i>Создаю...</i>", parse_mode="HTML")
            try:
                is_st = (action == "sticker")
                file_bytes = await asyncio.to_thread(gen_image, message.text, is_st)
                if is_st: await message.answer_sticker(types.BufferedInputFile(file_bytes, filename="sticker.webp"), caption="🎨 Готово!")
                else: await message.answer_photo(types.BufferedInputFile(file_bytes, filename="photo.jpg"), caption="🖼 Готово!")
                await msg.delete()
                if not (is_admin_acc or is_prem): user["photo_used"] += 1
            except Exception as e: await msg.edit_text(f"❌ {e}")

        elif action == "video":
            if not (is_admin_acc or is_prem or user["video_used"] < BASE_VIDEO + subs_count*BONUS_PER_CHANNEL):
                await message.answer("❌ Лимит видео исчерпан!", reply_markup=main_menu(message.from_user.id, username)); return
            msg = await message.answer("⏳ <i>Рендерю видео...</i>", parse_mode="HTML")
            try:
                file_bytes = await asyncio.to_thread(gen_video, message.text)
                await message.answer_video(types.BufferedInputFile(file_bytes, filename="video.mp4"), caption="🎬 Готово!")
                await msg.delete()
                if not (is_admin_acc or is_prem): user["video_used"] += 1
            except Exception as e: await msg.edit_text(f"❌ {e}")

        elif action in ["ai", "code"]:
            if not (is_admin_acc or is_prem or user["ai_used"] < limit):
                await message.answer("❌ Лимит ИИ исчерпан!", reply_markup=main_menu(message.from_user.id, username)); return
            msg = await message.answer("🧠 <i>Думаю...</i>", parse_mode="HTML")
            sys_prompt = "Ты — гениальный программист. Пиши чистый код." if action == "code" else "Ты — супер-умный ИИ."
            answer = await ask_ai(message.text, sys_prompt)
            await msg.edit_text(answer[:4000], parse_mode="Markdown")
            if not (is_admin_acc or is_prem): user["ai_used"] += 1
            
        save_db(db)
        stats = await get_stats_text(message.from_user.id, username)
        await message.answer(f"Остаток:\n{stats}", reply_markup=main_menu(message.from_user.id, username), parse_mode="HTML")
        return

    await message.answer("Выбери кнопку 👇", reply_markup=main_menu(message.from_user.id, username))

# ================= ОПЛАТА =================
@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery): await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def success_pay(message: Message):
    user = get_user(message.from_user.id)
    # Ставим премиум на 15 дней от текущего момента
    user["premium_until"] = time.time() + (PREMIUM_DAYS * 86400)
    save_db(db)
    await message.answer(f"✅ <b>Премиум на {PREMIUM_DAYS} дней активирован!</b>\nТеперь у тебя Безлимит на всё.", reply_markup=main_menu(message.from_user.id, message.from_user.username or ""), parse_mode="HTML")

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
