import asyncio
import logging
import os
import unicodedata
import joblib
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise ValueError("Не задано змінну оточення BOT_TOKEN!")

bot = Bot(token=TOKEN)
dp = Dispatcher()

# Завантажуємо локальну ML-модель у пам'ять
ml_model = joblib.load("model.joblib")

# 1. Захист від обходу фільтрів (невидимі символи, дивні шрифти, спам-простирадла)
def sanitize_text(text: str) -> str:
    text = text[:1500]
    text = unicodedata.normalize("NFKC", text)
    text = "".join(
        ch for ch in text
        if unicodedata.category(ch) not in ("Cf", "Cc") or ch in ("\n", "\t")
    )
    return text.lower().strip()

# 2. Перевірка тексту локальною ML-моделлю
def check_is_scam(raw_text: str) -> tuple[bool, float]:
    clean_text = sanitize_text(raw_text)
    if not clean_text:
        return False, 0.0
    
    prob = float(ml_model.predict_proba([clean_text])[0][1])
    return prob > 0.72, prob  # Поріг спрацювання 72%

# 3. Перехоплення нових ТА редагованих повідомлень у групах
@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text)
@dp.edited_message(F.chat.type.in_({"group", "supergroup"}), F.text)
async def handle_group_message(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return

    # Адмінів не чіпаємо
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        if member.status in ("administrator", "creator"):
            return
    except Exception:
        pass

    is_scam, prob = check_is_scam(message.text)
    if is_scam:
        try:
            await message.delete()
            await bot.ban_chat_member(
                chat_id=message.chat.id,
                user_id=message.from_user.id
            )
            logging.info(f"Забанено {message.from_user.id} (впевненість: {prob:.2f})")
        except Exception as e:
            logging.error(f"Помилка бану (перевірте права адміна у бота): {e}")

# 4. Веб-сервер для Render та UptimeRobot
async def health_check(request):
    return web.Response(text="Bot is alive!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def main():
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
