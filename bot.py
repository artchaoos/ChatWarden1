import asyncio
import logging
import os
import joblib
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from train_fixed import sanitize_text, build_and_save_model

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise ValueError("Не задано змінну оточення BOT_TOKEN!")

bot = Bot(token=TOKEN)
dp = Dispatcher()

# Load model - try /tmp first (persists on Render), fallback to repo
model_path = "/tmp/model.joblib" if os.path.exists("/tmp/model.joblib") else "model.joblib"
ml_model = joblib.load(model_path)
logging.info(f"📦 Модель завантажена з {model_path}")

extra_scam_examples: list[str] = []

# Кеш репутації учасників з лімітом на 2500 юзерів (LRU-логіка)
user_message_counts: dict[int, int] = {}
MAX_TRACKED_USERS = 2500
IMMUNITY_THRESHOLD = 10

# Кеш ID прив'язаних каналів для супергруп
linked_channels_cache: dict[int, int | None] = {}

# Rate limiting for /train command (admin_id -> last_timestamp)
train_cooldown: dict[int, float] = {}
TRAIN_COOLDOWN_SECONDS = 30

def record_user_activity(user_id: int, new_count: int):
    """Оновлює лічильник повідомлень юзера і чистить найстаріших, якщо юзерів > 2500"""
    if user_id in user_message_counts:
        del user_message_counts[user_id]
    user_message_counts[user_id] = new_count

    if len(user_message_counts) > MAX_TRACKED_USERS:
        oldest_user_id = next(iter(user_message_counts))
        del user_message_counts[oldest_user_id]

def check_is_scam(raw_text: str) -> tuple[bool, float]:
    """Перевіряє текст на спам. Повертає (is_scam, probability).
    Threshold: 0.65 (lowered from 0.78 for better recall)"""
    clean_text = sanitize_text(raw_text)
    if not clean_text:
        return False, 0.0
    prob = float(ml_model.predict_proba([clean_text])[0][1])
    return prob > 0.65, prob

def has_links_or_mentions(message: Message) -> bool:
    entities = message.entities or message.caption_entities or []
    for entity in entities:
        if entity.type in ("url", "text_link", "mention"):
            return True
    return False

async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False

async def get_linked_channel_id(chat_id: int) -> int | None:
    """Отримує ID основного каналу, якщо група використовується для коментарів"""
    if chat_id not in linked_channels_cache:
        try:
            chat = await bot.get_chat(chat_id)
            linked_channels_cache[chat_id] = chat.linked_chat_id
        except Exception:
            linked_channels_cache[chat_id] = None
    return linked_channels_cache[chat_id]

async def ban_user(chat_id: int, user_id: int, user_name: str, reason: str):
    try:
        await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        logging.info(f"🔨 ЗАБАНЕНО: {user_name} (ID: {user_id}) | Причина: {reason}")
    except Exception as e:
        logging.error(f"❌ Не вдалося забанити {user_id}: {e}")

# --- КОМАНДА /train (ТІЛЬКИ ДЛЯ АДМІНІВ) ---
@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("train"))
async def cmd_train_spam(message: Message):
    global ml_model
    if not message.from_user:
        return

    if not await is_chat_admin(message.chat.id, message.from_user.id):
        return

    # Rate limit /train per admin
    import time
    now = time.time()
    admin_id = message.from_user.id
    if admin_id in train_cooldown and now - train_cooldown[admin_id] < TRAIN_COOLDOWN_SECONDS:
        await message.reply(f"⏳ Зачекайте {TRAIN_COOLDOWN_SECONDS}с перед наступним /train")
        return
    train_cooldown[admin_id] = now

    try:
        await message.delete()
    except Exception:
        pass

    target = message.reply_to_message
    if not target:
        return

    spam_text = target.text or target.caption or ""

    # Якщо адмін зробив реплай /train на спам від імені каналу — банимо канал
    if target.sender_chat and target.sender_chat.id != message.chat.id:
        try:
            await target.delete()
            await bot.ban_chat_sender_chat(chat_id=message.chat.id, sender_chat_id=target.sender_chat.id)
            logging.info(f"🔨 ЗАБАНЕНО КАНАЛ через /train: {target.sender_chat.title}")
        except Exception as e:
            logging.error(f"❌ Не вдалося забанити канал: {e}")
    elif target.from_user:
        if await is_chat_admin(message.chat.id, target.from_user.id):
            return
        try:
            await target.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, target.from_user.id, target.from_user.full_name, "Ручний бан через /train")

    if spam_text.strip():
        extra_scam_examples.extend([spam_text] * 3)
        # Run retraining in thread pool to avoid blocking event loop
        loop = asyncio.get_running_loop()
        ml_model = await loop.run_in_executor(None, build_and_save_model, extra_scam_examples)
        logging.info(f"🧠 Модель донавчена на новій фразі: {spam_text[:45]}")
        try:
            await message.reply("✅ Модель оновлено")
        except Exception:
            pass

# --- ОСНОВНИЙ ФІЛЬТР ПОВІДОМЛЕНЬ ---
@dp.message(F.chat.type.in_({"group", "supergroup"}))
@dp.edited_message(F.chat.type.in_({"group", "supergroup"}))
async def handle_group_message(message: Message):
    # 1. БЛОК СПАМУ ВІД ІМЕНІ СТОРОННІХ КАНАЛІВ (sender_chat)
    if message.sender_chat:
        sender_id = message.sender_chat.id
        linked_id = await get_linked_channel_id(message.chat.id)

        # Пропускаємо, якщо це сама група (анонімний адмін) або її офіційний прив'язаний канал
        if sender_id not in (message.chat.id, linked_id):
            try:
                await message.delete()
                await bot.ban_chat_sender_chat(chat_id=message.chat.id, sender_chat_id=sender_id)
                logging.info(f"🔨 ЗАБАНЕНО СТОРОННІЙ КАНАЛ: {message.sender_chat.title} (ID: {sender_id})")
            except Exception as e:
                logging.error(f"❌ Помилка бану каналу {sender_id}: {e}")
        return

    # Далі працюємо лише з повідомленнями від реальних користувачів із текстом або підписом
    if not message.from_user or message.from_user.is_bot:
        return

    text = message.text or message.caption or ""
    if not text:
        return

    user_id = message.from_user.id

    if text.startswith("/"):
        return
    if await is_chat_admin(message.chat.id, user_id):
        return

    # 2. Перевірка імунітету (10+ нормальних повідомлень)
    msg_count = user_message_counts.get(user_id, 0)
    if msg_count >= IMMUNITY_THRESHOLD:
        record_user_activity(user_id, msg_count)  # Оновлюємо активність у кеші
        return

    # 3. Блок репостів від новачків
    if message.forward_origin is not None:
        try:
            await message.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, user_id, message.from_user.full_name, "Репост від новачка")
        return

    # 4. Блок посилань/згадок від новачків
    if has_links_or_mentions(message):
        try:
            await message.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, user_id, message.from_user.full_name, f"Посилання від новачка: {text[:30]}")
        return

    # 5. Перевірка ML-моделлю
    is_scam, prob = check_is_scam(text)
    logging.info(f"Юзер: {message.from_user.full_name} [{msg_count}/{IMMUNITY_THRESHOLD}] | Скам: {prob:.2f} | Текст: {text[:35]}")

    if is_scam:
        try:
            await message.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, user_id, message.from_user.full_name, f"ML ({prob:.2f}): {text[:35]}")
    else:
        record_user_activity(user_id, msg_count + 1)

# --- ADMIN COMMANDS ---
@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("stats"))
async def cmd_stats(message: Message):
    if not message.from_user or not await is_chat_admin(message.chat.id, message.from_user.id):
        return
    cache_size = len(user_message_counts)
    immune_users = sum(1 for c in user_message_counts.values() if c >= IMMUNITY_THRESHOLD)
    extra_examples = len(extra_scam_examples)
    await message.reply(
        f"📊 <b>Bot Stats</b>\n"
        f"Tracked users: {cache_size}/{MAX_TRACKED_USERS}\n"
        f"Immune (≥{IMMUNITY_THRESHOLD} msgs): {immune_users}\n"
        f"Extra scam examples: {extra_examples}\n"
        f"Model threshold: 0.65",
        parse_mode="HTML"
    )

@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("test"))
async def cmd_test(message: Message):
    """Admin command to test ML probability on a reply"""
    if not message.from_user or not await is_chat_admin(message.chat.id, message.from_user.id):
        return
    target = message.reply_to_message
    if not target or not (target.text or target.caption):
        await message.reply("Reply to a message with text to test")
        return
    text = target.text or target.caption
    is_scam, prob = check_is_scam(text)
    clean = sanitize_text(text)
    await message.reply(
        f"🔬 <b>ML Test</b>\n"
        f"Scam: {'YES' if is_scam else 'NO'} ({prob:.4f})\n"
        f"Cleaned: <code>{clean[:200]}</code>",
        parse_mode="HTML"
    )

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