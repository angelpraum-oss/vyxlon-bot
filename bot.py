import asyncio
import logging
import requests
import urllib.parse
import json
import os
import base64
import random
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

# ТВОИ АДМИНЫ (без @)
ADMINS = ["Vyx1on", "zmvmn"] 

BONUS_PER_CHANNEL = 5 
BASE_PHOTO = 3
BASE_VIDEO = 3
BASE_AI = 5
PRICE_STARS = 100
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ================= ВЕБ-СЕРВЕР ДЛЯ RENDER =================
app = Flask(__name__)
@app.route('/')
def health_check(): return "Vyx1on Bot is ALIVE", 200
def run_web_server(): app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 8080)))
threading.Thread(target=run_web_server, daemon=True).start()

# ================= БАЗА ДАННЫХ =================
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
            "is_premium": False, "awaiting": None
        }
        save_db(db)
    return db["users"][uid]

def is_admin(username):
    return username in ADMINS

# ================= ПРОВЕРКА ПОДПИСОК =================
async def check_subs(user_id: int):
    channels = db["channels"]
    if not channels: return True, 0 
    subs = 0
    for ch in channels:
        try:
            member = await bot.get_chat_member(chat_id=ch, user_id=user_id)
            if member.status in ["member", "administrator", "creator"]:
                subs += 1
        except Exception: pass
    return subs == len(channels), subs

# ================= ГЕНЕРАЦИИ =================

# 1. УМНЫЙ ИИ (gpt-4o уровень)
async def ask_ai(prompt: str) -> str:
    # Используем модель openai-large (она умнее обычной) и задаем системный промпт
    system_prompt = urllib.parse.quote("Ты — очень умный и полезный ИИ-ассистент. Отвечай четко, грамотно и по делу. Решай любые задачи.")
    url = f"https://text.pollinations.ai/{urllib.parse.quote(prompt)}?model=openai-large&system={system_prompt}"
    try:
        response = await asyncio.to_thread(requests.get, url, timeout=45)
        return response.text.strip() if response.status_code == 200 else "⚠️ Ошибка ИИ. Попробуй позже."
    except Exception as e: return f"⚠️ Ошибка связи: {e}"

# 2. ГЕНЕРАЦИЯ ФОТО И АВАТАРОК
def gen_image(prompt: str) -> bytes:
    prompt_lower = prompt.lower()
    # Если просят аватарку, делаем квадратное изображение и добавляем теги
    if "аватар" in prompt_lower or "avatar" in prompt_lower or "аву" in prompt_lower:
        prompt = f"profile picture, avatar, centered, masterpiece, high quality, {prompt}"
        width, height = 512, 512
    else:
        width, height = 1024, 1024
        
    rand = random.randint(1, 100000)
    url = f"https://image.pollinations.ai/prompt/{urllib.parse.quote(prompt)}?width={width}&height={height}&nologo=true&model=flux&seed={rand}"
    
    res = requests.get(url, timeout=90)
    if res.status_code == 200 and len(res.content) > 1000: 
        return res.content
    raise Exception("Сервера перегружены. Попробуй еще раз.")

# 3. ГЕНЕРАЦИЯ ВИДЕО (починенный сервер)
def gen_video(prompt: str) -> bytes:
    # Используем новый роутер Hugging Face, чтобы не было ошибки NameResolutionError
    api_url = "https://router.huggingface.co/hf-inference/models/Wan-AI/Wan2.1-T2V-1.3B"
    payload = {"inputs": prompt}
    
    try:
        # Пытаемся получить видео (таймаут увеличен до 3 минут, т.к. видео рендерится долго)
        res = requests.post(api_url, json=payload, timeout=180)
        
        if res.status_code == 200:
            # Если сервер вернул mp4 напрямую
            if res.headers.get("Content-Type") == "video/mp4": 
                return res.content
            # Если сервер вернул JSON с base64
            try:
                b64 = res.json().get("video")
                if b64: return base64.b64decode(b64)
            except: pass
    except Exception as e:
        logging.error(f"Video error: {e}")
        
    raise Exception("Видео-сервер перегружен или недоступен. Попробуй позже.")

# ================= МЕНЮ И КЛАВИАТУРЫ =================
def main_menu(user_id, username):
    kb = InlineKeyboardBuilder()
    kb.button(text="🖼 Фото / Аватарка", callback_data="menu_photo")
    kb.button(text="🎬 Видео", callback_data="menu_video")
    kb.button(text="🧠 Умный ИИ", callback_data="menu_ai")
    kb.button(text="👤 Мой профиль", callback_data="menu_profile")
    kb.button(text="🎁 Бонусы за подписку", callback_data="menu_subs")
    kb.button(text="💎 Купить Премиум", callback_data="menu_buy")
    
    if is_admin(username): 
        kb.button(text="⚙️ Админ-панель", callback_data="admin_panel")
        
    kb.adjust(2, 1, 1, 1, 1) 
    return kb.as_markup()

def admin_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить канал", callback_data="admin_add_ch")
    kb.button(text="➖ Удалить канал", callback_data="admin_del_ch")
    kb.button(text="📋 Список каналов", callback_data="admin_list_ch")
    kb.button(text="📢 Сделать рассылку", callback_data="admin_broadcast")
    kb.button(text="🔙 Назад в меню", callback_data="back_menu")
    kb.adjust(1)
    return kb.as_markup()

async def get_stats_text(user_id, username):
    user = get_user(user_id)
    if is_admin(username):
        return "👑 <b>Статус:</b> Администратор\n📸 Фото: <b>∞ Безлимит</b>\n🎬 Видео: <b>∞ Безлимит</b>\n🧠 ИИ: <b>∞ Безлимит</b>"
        
    channels = db["channels"]
    has_sub, subs_count = await check_subs(user_id)
    
    if not has_sub:
        return "⚠️ <b>Ты не подписан на все каналы!</b>\nНажми «Бонусы за подписку», чтобы получить доступ."
        
    if user.get("is_premium"):
        return "💎 <b>Статус:</b> Премиум\n📸 Фото: <b>∞ Безлимит</b>\n🎬 Видео: <b>∞ Безлимит</b>\n🧠 ИИ: <b>∞ Безлимит</b>"
        
    photo_left = (BASE_PHOTO + subs_count * BONUS_PER_CHANNEL) - user["photo_used"]
    video_left = (BASE_VIDEO + subs_count * BONUS_PER_CHANNEL) - user["video_used"]
    ai_left = (BASE_AI + subs_count * BONUS_PER_CHANNEL) - user["ai_used"]
    
    return (f"🆓 <b>Статус:</b> Базовый\n\n"
            f"📸 Фото: <b>{max(0, photo_left)}</b>\n"
            f"🎬 Видео: <b>{max(0, video_left)}</b>\n"
            f"🧠 ИИ: <b>{max(0, ai_left)}</b>")

# ================= ХЭНДЛЕРЫ =================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    username = message.from_user.username or ""
    stats = await get_stats_text(message.from_user.id, username)
    text = (f"👋 <b>Привет, {message.from_user.first_name}!</b>\n\n"
            f"Я — твой личный нейро-помощник <b>Vyx1on</b>.\n"
            f"Умею создавать фото, аватарки, видео, решать задачи и отвечать на вопросы.\n\n"
            f"{stats}\n\n"
            f"<i>Выбирай действие на панели ниже:</i>")
    await message.answer(text, reply_markup=main_menu(message.from_user.id, username), parse_mode="HTML")

@dp.callback_query(F.data == "back_menu")
async def back_menu_handler(call: types.CallbackQuery):
    username = call.from_user.username or ""
    user = get_user(call.from_user.id)
    user["awaiting"] = None
    save_db(db)
    
    stats = await get_stats_text(call.from_user.id, username)
    text = (f"👋 <b>Главное меню</b>\n\n"
            f"{stats}\n\n"
            f"<i>Выбирай действие:</i> 👇")
    await call.message.edit_text(text, reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "menu_profile")
async def profile_handler(call: types.CallbackQuery):
    username = call.from_user.username or ""
    stats = await get_stats_text(call.from_user.id, username)
    text = f"👤 <b>Твой профиль</b>\n\n{stats}"
    await call.message.edit_text(text, reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer()

# --- АДМИНКА ---
@dp.callback_query(F.data == "admin_panel")
async def admin_panel_handler(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    text = "⚙️ <b>Админ-панель</b>\n\n<i>Управляй ботом и обязательными подписками:</i>"
    await call.message.edit_text(text, reply_markup=admin_menu(), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "admin_list_ch")
async def admin_list_ch_handler(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    channels = db["channels"]
    if not channels:
        text = "📋 <b>Список каналов пуст.</b>\nБот работает без обязательной подписки."
    else:
        text = "📋 <b>Текущие обязательные каналы:</b>\n\n" + "\n".join([f"• <code>{ch}</code>" for ch in channels])
    await call.message.edit_text(text, reply_markup=admin_menu(), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "admin_add_ch")
async def admin_add_ch_handler(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    user = get_user(call.from_user.id)
    user["awaiting"] = "admin_add_ch"
    save_db(db)
    await call.message.edit_text("Отправь мне юзернейм канала (например: <code>@my_channel</code>). Бот должен быть в нём админом!", parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "admin_del_ch")
async def admin_del_ch_handler(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    channels = db["channels"]
    if not channels:
        await call.answer("Список каналов пуст.", show_alert=True)
        return
    
    kb = InlineKeyboardBuilder()
    for ch in channels:
        kb.button(text=f"❌ Удалить {ch}", callback_data=f"delch_{ch}")
    kb.button(text="🔙 Назад", callback_data="admin_panel")
    kb.adjust(1)
    await call.message.edit_text("Выбери канал для удаления:", reply_markup=kb.as_markup())
    await call.answer()

@dp.callback_query(F.data.startswith("delch_"))
async def admin_del_ch_execute(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    ch = call.data.split("_")[1]
    if ch in db["channels"]:
        db["channels"].remove(ch)
        save_db(db)
    await call.answer(f"Канал {ch} удален!", show_alert=True)
    await admin_panel_handler(call)

@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_handler(call: types.CallbackQuery):
    if not is_admin(call.from_user.username or ""): return
    user = get_user(call.from_user.id)
    user["awaiting"] = "admin_broadcast"
    save_db(db)
    await call.message.edit_text("📢 Отправь текст для рассылки всем пользователям бота:")
    await call.answer()

# --- ПОЛЬЗОВАТЕЛЬСКИЕ КНОПКИ ---
@dp.callback_query(F.data.startswith("menu_"))
async def menu_handler(call: types.CallbackQuery):
    action = call.data.split("_")[1]
    username = call.from_user.username or ""
    
    if action == "buy":
        await call.message.answer_invoice(
            title="Премиум (Навсегда)",
            description="Безлимит на Фото, Видео и ИИ",
            payload="buy_premium_pack",
            provider_token="", 
            currency="XTR",
            prices=[LabeledPrice(label="Премиум", amount=PRICE_STARS)],
        )
        await call.answer()
        return
        
    if action == "subs":
        channels = db["channels"]
        if not channels:
            await call.answer("Сейчас нет обязательных каналов!", show_alert=True)
            return
        kb = InlineKeyboardBuilder()
        for ch in channels:
            kb.button(text=f"📢 Подписаться", url=f"https://t.me/{ch.replace('@', '')}")
        kb.button(text="✅ Я подписался", callback_data="check_subs")
        kb.button(text="🔙 Назад", callback_data="back_menu")
        kb.adjust(1)
        await call.message.edit_text("🎁 <b>Подпишись на каналы ниже, чтобы получить бонусы!</b>", reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
        
    user = get_user(call.from_user.id)
    has_sub, _ = await check_subs(call.from_user.id)
    
    if not has_sub and not is_admin(username):
        await call.message.edit_text("❌ <b>Ты не подписан на все обязательные каналы!</b>\nНажми 'Бонусы за подписку'.", reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
        return

    user["awaiting"] = action
    save_db(db)
    
    if action == "photo":
        prompt_text = "✍️ Отправь мне описание для фото или аватарки (напиши слово 'аватарка', чтобы бот сделал квадрат):"
    elif action == "video":
        prompt_text = "✍️ Отправь мне описание для видео (до 2 минут рендера):"
    else:
        prompt_text = "✍️ Отправь свой вопрос или математическое задание для умного ИИ:"

    await call.message.edit_text(prompt_text, reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer()

@dp.callback_query(F.data == "check_subs")
async def check_subs_handler(call: types.CallbackQuery):
    username = call.from_user.username or ""
    stats = await get_stats_text(call.from_user.id, username)
    await call.message.edit_text(f"✅ Проверка завершена!\n\n{stats}", reply_markup=main_menu(call.from_user.id, username), parse_mode="HTML")
    await call.answer("Лимиты обновлены!")

# --- ОБРАБОТКА ТЕКСТА ---
@dp.message(F.text)
async def handle_text(message: Message):
    user = get_user(message.from_user.id)
    action = user.get("awaiting")
    username = message.from_user.username or ""
    
    if action == "admin_add_ch" and is_admin(username):
        user["awaiting"] = None
        ch = message.text.strip()
        if not ch.startswith("@"): ch = "@" + ch
        if ch not in db["channels"]:
            db["channels"].append(ch)
            save_db(db)
            await message.answer(f"✅ Канал <code>{ch}</code> добавлен в обязательные!", reply_markup=main_menu(message.from_user.id, username), parse_mode="HTML")
        else:
            await message.answer("Этот канал уже в списке.", reply_markup=main_menu(message.from_user.id, username))
        return

    if action == "admin_broadcast" and is_admin(username):
        user["awaiting"] = None
        save_db(db)
        count = 0
        await message.answer("🚀 Рассылка запущена...")
        for uid in db["users"].keys():
            try:
                await bot.send_message(chat_id=uid, text=f"📢 <b>Сообщение от администрации:</b>\n\n{message.text}", parse_mode="HTML")
                count += 1
                await asyncio.sleep(0.05) 
            except: pass
        await message.answer(f"✅ Рассылка завершена. Доставлено: {count} чел.", reply_markup=main_menu(message.from_user.id, username))
        return
    
    if action in ["photo", "video", "ai"]:
        user["awaiting"] = None
        
        has_sub, subs_count = await check_subs(message.from_user.id)
        if not has_sub and not is_admin(username):
            await message.answer("❌ Ты отписался от каналов!", reply_markup=main_menu(message.from_user.id, username))
            return

        is_admin_acc = is_admin(username)
        is_prem = user.get("is_premium", False)

        if action == "photo":
            if not (is_admin_acc or is_prem or user["photo_used"] < BASE_PHOTO + subs_count*BONUS_PER_CHANNEL):
                await message.answer("❌ Лимит фото исчерпан!", reply_markup=main_menu(message.from_user.id, username)); return
            
            msg = await message.answer("⏳ <i>Создаю фото... (займет 10-20 сек)</i>", parse_mode="HTML")
            try:
                async with ChatActionSender.upload_photo(bot=bot, chat_id=message.chat.id):
                    file_bytes = await asyncio.to_thread(gen_image, message.text)
                await message.answer_photo(types.BufferedInputFile(file_bytes, filename="photo.jpg"), caption="🖼 <b>Твое изображение готово!</b>", parse_mode="HTML")
                await msg.delete()
                if not (is_admin_acc or is_prem): user["photo_used"] += 1
            except Exception as e: await msg.edit_text(f"❌ <b>Ошибка:</b> {e}", parse_mode="HTML")

        elif action == "video":
            if not (is_admin_acc or is_prem or user["video_used"] < BASE_VIDEO + subs_count*BONUS_PER_CHANNEL):
                await message.answer("❌ Лимит видео исчерпан!", reply_markup=main_menu(message.from_user.id, username)); return
            
            msg = await message.answer("⏳ <i>Рендерю видео... (займет до 2-3 минут)</i>", parse_mode="HTML")
            try:
                async with ChatActionSender.upload_video(bot=bot, chat_id=message.chat.id):
                    file_bytes = await asyncio.to_thread(gen_video, message.text)
                await message.answer_video(types.BufferedInputFile(file_bytes, filename="video.mp4"), caption="🎬 <b>Твое видео готово!</b>", parse_mode="HTML")
                await msg.delete()
                if not (is_admin_acc or is_prem): user["video_used"] += 1
            except Exception as e: await msg.edit_text(f"❌ <b>Ошибка:</b> {e}", parse_mode="HTML")

        elif action == "ai":
            if not (is_admin_acc or is_prem or user["ai_used"] < BASE_AI + subs_count*BONUS_PER_CHANNEL):
                await message.answer("❌ Лимит ИИ исчерпан!", reply_markup=main_menu(message.from_user.id, username)); return
            
            msg = await message.answer("🧠 <i>Умный ИИ думает...</i>", parse_mode="HTML")
            answer = await ask_ai(message.text)
            await msg.edit_text(answer, parse_mode="Markdown")
            if not (is_admin_acc or is_prem): user["ai_used"] += 1
            
        save_db(db)
        stats = await get_stats_text(message.from_user.id, username)
        await message.answer(f"<b>Твой остаток:</b>\n{stats}", reply_markup=main_menu(message.from_user.id, username), parse_mode="HTML")
        return

    await message.answer("Выбери действие на панели 👇", reply_markup=main_menu(message.from_user.id, username))

# ================= ОПЛАТА =================
@dp.pre_checkout_query()
async def pre_checkout_handler(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    user = get_user(message.from_user.id)
    user["is_premium"] = True
    save_db(db)
    await message.answer("✅ <b>Оплата прошла успешно!</b>\nТеперь у тебя Безлимит на все генерации.", reply_markup=main_menu(message.from_user.id, message.from_user.username or ""), parse_mode="HTML")

async def main():
    print("Vyx1on Bot 2.1 запущен.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
