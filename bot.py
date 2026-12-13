import asyncio
import logging
import requests
import urllib.parse
import json
import os
import base64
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

# ⚠️ СЮДА ВПИШИ СВОИ КАНАЛЫ (через запятую в кавычках)
CHANNELS = ["@channel_1"] 
BONUS_PER_CHANNEL = 5 

# Базовые лимиты
BASE_PHOTO = 3
BASE_VIDEO = 3
BASE_AI = 5

# Премиум пакет
PRICE_STARS = 100
PAID_PHOTO = 5
PAID_VIDEO = 3
PAID_AI = 20
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ================= ВЕБ-СЕРВЕР ДЛЯ RENDER =================
app = Flask(__name__)

@app.route('/')
def health_check():
    return "Vyx1on bot is alive!", 200

def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)

threading.Thread(target=run_web_server, daemon=True).start()
# =========================================================

# ================= БАЗА ДАННЫХ =================
def load_db():
    if os.path.exists(DB_FILE):
        with open(DB_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_db(db):
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=4)

users_db = load_db()

def get_user(user_id: int):
    uid = str(user_id)
    if uid not in users_db:
        users_db[uid] = {"photo_used": 0, "video_used": 0, "ai_used": 0,
                         "photo_paid": 0, "video_paid": 0, "ai_paid": 0, "awaiting": None}
        save_db(users_db)
    else:
        for k in ["photo_used", "video_used", "ai_used", "photo_paid", "video_paid", "ai_paid", "awaiting"]:
            if k not in users_db[uid]: users_db[uid][k] = 0 if k != "awaiting" else None
    return users_db[uid]

# ================= ПРОВЕРКА ПОДПИСОК =================
async def get_bonus_limits(user_id: int):
    subs = 0
    for ch in CHANNELS:
        try:
            member = await bot.get_chat_member(chat_id=ch, user_id=user_id)
            if member.status in ["member", "administrator", "creator"]:
                subs += 1
        except Exception:
            pass 
    
    bonus = subs * BONUS_PER_CHANNEL
    return {
        "photo_max": BASE_PHOTO + bonus,
        "video_max": BASE_VIDEO + bonus,
        "ai_max": BASE_AI + bonus,
        "subs_count": subs
    }

# ================= ГЕНЕРАЦИИ =================
async def ask_ai(prompt: str) -> str:
    url = f"https://text.pollinations.ai/{urllib.parse.quote(prompt)}?model=openai"
    try:
        response = await asyncio.to_thread(requests.get, url, timeout=30)
        return response.text.strip() if response.status_code == 200 else "Ошибка ИИ. Попробуй позже."
    except Exception as e:
        return f"Ошибка связи: {e}"

def gen_image(prompt: str) -> bytes:
    url = f"https://image.pollinations.ai/prompt/{urllib.parse.quote(prompt)}?width=1024&height=1024&nologo=true&model=flux"
    res = requests.get(url, timeout=60)
    if res.status_code == 200: return res.content
    raise Exception("Сервера перегружены. Попробуй еще раз.")

def gen_video(prompt: str) -> bytes:
    url = "https://inferenceport.ai/v1/videos/generations"
    res = requests.post(url, headers={"Content-Type": "application/json"}, 
                        json={"model": "wan-fast", "prompt": prompt}, timeout=120)
    if res.status_code == 200:
        b64 = res.json().get("data", [{}])[0].get("b64_json")
        if b64: return base64.b64decode(b64)
    raise Exception("Видео-сервер перегружен. Попробуй другой запрос.")

# ================= КЛАВИАТУРЫ =================
def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="🖼 Фото", callback_data="menu_photo")
    kb.button(text="🎬 Видео", callback_data="menu_video")
    kb.button(text="🧠 ИИ", callback_data="menu_ai")
    kb.button(text="🎁 Бонусы за подписку", callback_data="menu_subs")
    kb.button(text="💎 Премиум (100 ⭐)", callback_data="menu_buy")
    kb.button(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")
    kb.adjust(2, 1, 1, 1)
    return kb.as_markup()

async def get_stats_text(user_id):
    user = get_user(user_id)
    limits = await get_bonus_limits(user_id)
    
    photo_left = (limits["photo_max"] - user["photo_used"]) + user["photo_paid"]
    video_left = (limits["video_max"] - user["video_used"]) + user["video_paid"]
    ai_left = (limits["ai_max"] - user["ai_used"]) + user["ai_paid"]
    
    return (f"📸 Фото: {max(0, photo_left)}\n"
            f"🎬 Видео: {max(0, video_left)}\n"
            f"🧠 ИИ: {max(0, ai_left)}\n"
            f"🎁 Бонусных каналов: {limits['subs_count']} (+{limits['subs_count']*BONUS_PER_CHANNEL} к лимитам)")

# ================= ХЭНДЛЕРЫ =================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    stats = await get_stats_text(message.from_user.id)
    await message.answer(f"Привет, {message.from_user.first_name}!\n\nТвои лимиты:\n{stats}\n\nВыбирай действие:", 
                         reply_markup=main_menu(), parse_mode="Markdown")

@dp.callback_query(F.data == "menu_subs")
async def menu_subs(call: types.CallbackQuery):
    limits = await get_bonus_limits(call.from_user.id)
    if limits['subs_count'] == len(CHANNELS):
        await call.answer("Ты подписан на все каналы! Бонусы на максимуме.", show_alert=True)
        return
    
    kb = InlineKeyboardBuilder()
    for ch in CHANNELS:
        kb.button(text=f"📢 Подписаться", url=f"https://t.me/{ch.replace('@', '')}")
    kb.button(text="✅ Я подписался", callback_data="check_subs")
    kb.adjust(1)
    await call.message.answer("Подпишись на каналы ниже, чтобы получить +5 к лимитам за каждый канал. Отпишешься — бонусы сгорят!", reply_markup=kb.as_markup())
    await call.answer()

@dp.callback_query(F.data == "check_subs")
async def check_subs_handler(call: types.CallbackQuery):
    limits = await get_bonus_limits(call.from_user.id)
    stats = await get_stats_text(call.from_user.id)
    await call.message.answer(f"Проверка завершена!\nАктивных подписок: {limits['subs_count']}\n\nТвои лимиты:\n{stats}", reply_markup=main_menu())
    await call.answer("Лимиты обновлены!")

@dp.callback_query(F.data.startswith("menu_"))
async def menu_handler(call: types.CallbackQuery):
    action = call.data.split("_")[1]
    if action in ["subs", "buy"]: 
        if action == "buy":
            await call.message.answer_invoice(
                title="Премиум пакет",
                description=f"+{PAID_PHOTO} Фото, +{PAID_VIDEO} Видео, +{PAID_AI} ИИ запросов",
                payload="buy_premium_pack",
                provider_token="", 
                currency="XTR",
                prices=[LabeledPrice(label="Премиум пакет", amount=PRICE_STARS)],
            )
            await call.answer()
        return
    
    user = get_user(call.from_user.id)
    limits = await get_bonus_limits(call.from_user.id)
    
    if action == "ai":
        left = (limits["ai_max"] - user["ai_used"]) + user["ai_paid"]
        if left <= 0:
            await call.message.answer("❌ Лимит ИИ исчерпан! Купи премиум или подпишись.", reply_markup=main_menu())
            return
        user["awaiting"] = "ai"
    elif action == "photo":
        left = (limits["photo_max"] - user["photo_used"]) + user["photo_paid"]
        if left <= 0:
            await call.message.answer("❌ Лимит фото исчерпан!", reply_markup=main_menu())
            return
        user["awaiting"] = "photo"
    elif action == "video":
        left = (limits["video_max"] - user["video_used"]) + user["video_paid"]
        if left <= 0:
            await call.message.answer("❌ Лимит видео исчерпан!", reply_markup=main_menu())
            return
        user["awaiting"] = "video"
        
    save_db(users_db)
    await call.message.answer(f"Отправь описание для {action if action != 'ai' else 'вопроса'}.")
    await call.answer()

@dp.message(F.text)
async def handle_text(message: Message):
    user = get_user(message.from_user.id)
    action = user.get("awaiting")
    
    if action in ["photo", "video", "ai"]:
        user["awaiting"] = None
        limits = await get_bonus_limits(message.from_user.id)
        
        if action == "photo":
            if user["photo_used"] < limits["photo_max"]: user["photo_used"] += 1
            elif user["photo_paid"] > 0: user["photo_paid"] -= 1
            else:
                await message.answer("❌ Бонусные лимиты сгорели. Подпишись снова!", reply_markup=main_menu())
                return
            save_db(users_db)
            msg = await message.answer("⏳ Создаю фото...")
            try:
                async with ChatActionSender.upload_photo(bot=bot, chat_id=message.chat.id):
                    file_bytes = await asyncio.to_thread(gen_image, message.text)
                await message.answer_photo(types.BufferedInputFile(file_bytes, filename="photo.jpg"), caption="Готово!")
                await msg.delete()
            except Exception as e: await msg.edit_text(f"❌ {e}")

        elif action == "video":
            if user["video_used"] < limits["video_max"]: user["video_used"] += 1
            elif user["video_paid"] > 0: user["video_paid"] -= 1
            else:
                await message.answer("❌ Бонусные лимиты сгорели!", reply_markup=main_menu())
                return
            save_db(users_db)
            msg = await message.answer("⏳ Рендерю видео (до 2 минут)...")
            try:
                async with ChatActionSender.upload_video(bot=bot, chat_id=message.chat.id):
                    file_bytes = await asyncio.to_thread(gen_video, message.text)
                await message.answer_video(types.BufferedInputFile(file_bytes, filename="video.mp4"), caption="Готово!")
                await msg.delete()
            except Exception as e: await msg.edit_text(f"❌ {e}")

        elif action == "ai":
            if user["ai_used"] < limits["ai_max"]: user["ai_used"] += 1
            elif user["ai_paid"] > 0: user["ai_paid"] -= 1
            else:
                await message.answer("❌ Лимиты ИИ сгорели!", reply_markup=main_menu())
                return
            save_db(users_db)
            msg = await message.answer("🧠 Думаю...")
            answer = await ask_ai(message.text)
            await msg.edit_text(answer)
            
        stats = await get_stats_text(message.from_user.id)
        await message.answer(f"Остаток:\n{stats}", reply_markup=main_menu())
        return

    await message.answer("Нажми кнопку в меню 👇", reply_markup=main_menu())

# ================= ОПЛАТА =================
@dp.pre_checkout_query()
async def pre_checkout_handler(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    user = get_user(message.from_user.id)
    user["photo_paid"] += PAID_PHOTO
    user["video_paid"] += PAID_VIDEO
    user["ai_paid"] += PAID_AI
    save_db(users_db)
    await message.answer("✅ Оплата прошла! Премиум-лимиты начислены.", reply_markup=main_menu())

async def main():
    print("Vyx1on Bot запущен. Полный цинк.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
