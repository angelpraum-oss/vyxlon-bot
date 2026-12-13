import asyncio
import logging
import os
import json
import time
import html
import threading
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import LabeledPrice, PreCheckoutQuery, Message, CallbackQuery, BotCommand
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

# ================= НАСТРОЙКИ =================
BOT_TOKEN = "8920709597:AAFmUbX1YlzzsWA-VT1vlMhG3sHIGIMZO3k"
ADMINS = ["vyx1on", "zmvmn"]
SUPPORT = "Vyx1on"

# ТВОЯ ССЫЛКА НА ВПН (которую мы сделали)
VPN_LINK = "vless://d342d11e-d424-4583-b36e-524ab1f0afa4@vyxlon.varitlovislam02.workers.dev:443?encryption=none&security=tls&type=ws&host=vyxlon.varitlovislam02.workers.dev&path=%2F#Vyx1on"

PLANS = {
    "7_days": {"title": "7 дней", "stars": 50, "days": 7},
    "30_days": {"title": "30 дней", "stars": 150, "days": 30}
}
DB_FILE = "vpn_users.json"
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ================= БАЗА =================
def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f: return json.load(f)
        except: pass
    return {"users": {}, "payments": []}

def save_db(db):
    with open(DB_FILE, "w", encoding="utf-8") as f: json.dump(db, f, ensure_ascii=False, indent=4)

db = load_db()

def get_user(uid):
    uid = str(uid)
    if uid not in db["users"]:
        db["users"][uid] = {"sub_until": 0, "name": "", "username": ""}
        save_db(db)
    return db["users"][uid]

def is_admin(tg):
    return (tg.username or "").lower() in ADMINS

def is_premium(uid):
    return get_user(uid).get("sub_until", 0) > time.time()

# ================= ВЕБ-СЕРВЕР =================
app = web.Application()
async def health(req): return web.Response(text="VPN Bot is ALIVE")
app.router.add_get("/", health)

def run_web():
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)), print=None)

threading.Thread(target=run_web, daemon=True).start()

# ================= ИНТЕРФЕЙС =================
def main_menu(tg):
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Купить VPN", callback_data="buy_menu")
    kb.button(text="👤 Мой профиль", callback_data="profile")
    kb.button(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT}")
    if is_admin(tg):
        kb.button(text="⚙️ Админка", callback_data="admin_panel")
    kb.adjust(1, 1, 1, 1)
    return kb.as_markup()

def buy_kb():
    kb = InlineKeyboardBuilder()
    for key, p in PLANS.items():
        kb.button(text=f"💎 {p['title']} — {p['stars']} ⭐", callback_data=f"buy_{key}")
    kb.button(text="🏠 Назад", callback_data="back")
    kb.adjust(1)
    return kb.as_markup()

# ================= ХЭНДЛЕРЫ =================
@dp.message(Command("start"))
async def start(message: Message):
    user = get_user(message.from_user.id)
    user["name"] = message.from_user.full_name
    user["username"] = message.from_user.username or ""
    save_db(db)
    
    await message.answer(
        f"👋 <b>Привет, {html.escape(message.from_user.first_name)}!</b>\n\n"
        "Этот бот продает быстрый и безопасный VPN.\n"
        "Он обходит блокировки и скрывает твой IP-адрес.\n\n"
        "<i>Выбери действие ниже:</i>",
        reply_markup=main_menu(message.from_user)
    )

@dp.callback_query(F.data == "back")
async def back(call: CallbackQuery):
    await call.message.edit_text("Главное меню:", reply_markup=main_menu(call.from_user))
    await call.answer()

@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    user = get_user(call.from_user.id)
    if is_admin(call.from_user):
        status = "👑 Администратор"
    elif is_premium(call.from_user.id):
        left = int((user["sub_until"] - time.time()) / 86400) + 1
        status = f"✅ Активен (осталось {left} дн.)"
    else:
        status = "❌ Не активен"
        
    text = (f"👤 <b>Твой профиль</b>\n\n"
            f"🆔 ID: <code>{call.from_user.id}</code>\n"
            f"📡 Статус VPN: {status}")
            
    kb = InlineKeyboardBuilder()
    if is_premium(call.from_user.id) or is_admin(call.from_user):
        kb.button(text="🔗 Получить ссылку", callback_data="get_link")
    kb.button(text="🏠 Назад", callback_data="back")
    kb.adjust(1)
    
    await call.message.edit_text(text, reply_markup=kb.as_markup())
    await call.answer()

@dp.callback_query(F.data == "get_link")
async def get_link(call: CallbackQuery):
    if not is_premium(call.from_user.id) and not is_admin(call.from_user):
        return await call.answer("У тебя нет активной подписки!", show_alert=True)
        
    await call.message.answer(
        "🔗 <b>Твоя ссылка для подключения:</b>\n\n"
        f"<code>{VPN_LINK}</code>\n\n"
        "Скопируй её и вставь в приложение <b>Happ</b> (или v2rayNG).",
        parse_mode="HTML"
    )
    await call.answer("Ссылка отправлена!")

# ================= ПОКУПКА =================
@dp.callback_query(F.data == "buy_menu")
async def buy_menu(call: CallbackQuery):
    await call.message.edit_text("💎 <b>Выбери тарифный план:</b>\n\nОплата проходит через Telegram Stars (⭐).", reply_markup=buy_kb())
    await call.answer()

@dp.callback_query(F.data.startswith("buy_"))
async def process_buy(call: CallbackQuery):
    plan_key = call.data.split("_", 1)[1]
    plan = PLANS.get(plan_key)
    if not plan: return await call.answer("Ошибка", show_alert=True)
    
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"VPN на {plan['title']}",
        description="Безлимитный доступ к быстрому VPN.",
        payload=f"vpn_{plan_key}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="VPN", amount=plan["stars"])]
    )
    await call.answer()

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    ok = q.invoice_payload.startswith("vpn_")
    await q.answer(ok=ok, error_message=None if ok else "Ошибка тарифа.")

@dp.message(F.successful_payment)
async def success_pay(message: Message):
    pay = message.successful_payment
    payload = pay.invoice_payload
    plan_key = payload.split("_")[1]
    plan = PLANS[plan_key]
    
    user = get_user(message.from_user.id)
    user["sub_until"] = max(time.time(), user.get("sub_until", 0)) + (plan["days"] * 86400)
    save_db(db)
    
    db["payments"].append({"uid": message.from_user.id, "stars": pay.total_amount, "ts": time.time()})
    save_db(db)
    
    await message.answer(
        f"✅ <b>Оплата прошла успешно!</b>\n\n"
        f"Твой VPN активирован на {plan['days']} дней.\n\n"
        f"🔗 <b>Твоя ссылка:</b>\n<code>{VPN_LINK}</code>\n\n"
        f"Скопируй её в приложение Happ.",
        reply_markup=main_menu(message.from_user)
    )
    # Уведомление админу
    for admin in ADMINS:
        pass

# ================= АДМИНКА =================
@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if not is_admin(call.from_user): return await call.answer()
    
    users_count = len(db["users"])
    prem_count = sum(1 for u in db["users"].values() if u.get("sub_until", 0) > time.time())
    stars = sum(p["stars"] for p in db["payments"])
    
    kb = InlineKeyboardBuilder()
    kb.button(text="📢 Рассылка", callback_data="admin_bc")
    kb.button(text="🏠 Назад", callback_data="back")
    kb.adjust(1)
    
    await call.message.edit_text(
        f"⚙️ <b>Админ-панель</b>\n\n"
        f"👤 Всего юзеров: {users_count}\n"
        f"💎 Активных подписок: {prem_count}\n"
        f"⭐ Заработано звезд: {stars}",
        reply_markup=kb.as_markup()
    )
    await call.answer()

@dp.callback_query(F.data == "admin_bc")
async def admin_bc(call: CallbackQuery):
    if not is_admin(call.from_user): return await call.answer()
    await call.message.answer("Отправь текст для рассылки всем пользователям:")
    # Логика ожидания сообщения опущена для краткости, но ты можешь использовать простой state

# ================= ЗАПУСК =================
async def main():
    await bot.delete_webhook()
    await bot.set_my_commands([BotCommand(command="start", description="Главное меню")])
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
