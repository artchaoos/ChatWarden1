import asyncio
import html
import logging
import os
import time
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import ChatMemberUpdated, Message
from ai import ask_ai, is_enabled as ai_enabled
from storage import SQLiteStorage, create_storage
from train import build_model, sanitize_text

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise ValueError("Не задано змінну оточення BOT_TOKEN!")

bot = Bot(token=TOKEN)
dp = Dispatcher()

storage = create_storage()

# Модель навчається під час запуску (див. main), щоб врахувати приклади з /train
ml_model = None
train_lock = asyncio.Lock()
extra_scam_examples: list[str] = []

# Коли локальна модель вагається, питаємо AI. Дуже короткі тексти ("ок", "+")
# не надсилаємо, щоб не витрачати ліміт
SCAM_THRESHOLD = 0.65
AI_ZONE = (0.3, 0.9)
AI_MIN_LETTERS = 12

# Лічильники повідомлень усіх учасників. Копія в пам'яті, постійна версія в базі
user_message_counts: dict[int, int] = {}
unsaved_users: set[int] = set()
IMMUNITY_THRESHOLD = 10

# Новачки: (chat_id, user_id) тих, хто вступив уже при боті. Копія в пам'яті, постійна версія в базі
joined_members: set[tuple[int, int]] = set()
unsaved_joins: set[tuple[int, int]] = set()
# Старожили: учасники, вступу яких бот не бачив. Кеш, щоб не питати Telegram щоразу
old_timers: set[tuple[int, int]] = set()

# Кеш адмінів: chat_id -> (час наступного оновлення, ID адмінів)
admins_cache: dict[int, tuple[float, set[int]]] = {}
admins_locks: dict[int, asyncio.Lock] = {}
ADMINS_CACHE_SECONDS = 3600
ADMINS_RETRY_SECONDS = 30

# Кеш ID прив'язаних каналів для супергруп
linked_channels_cache: dict[int, int | None] = {}

# Rate limiting for /train command (admin_id -> last_timestamp)
train_cooldown: dict[int, float] = {}
TRAIN_COOLDOWN_SECONDS = 30

def record_user_activity(user_id: int, new_count: int):
    """Оновлює лічильник повідомлень юзера і позначає його для запису в базу"""
    user_message_counts[user_id] = new_count
    unsaved_users.add(user_id)

async def load_user_counts():
    """Додає лічильники з бази, не зменшуючи тих, що вже є в пам'яті"""
    for user_id, count in (await storage.load_counts()).items():
        if count > user_message_counts.get(user_id, 0):
            user_message_counts[user_id] = count

async def flush_user_counts():
    if not unsaved_users:
        return
    batch = {user_id: user_message_counts[user_id] for user_id in unsaved_users}
    unsaved_users.clear()
    try:
        await storage.save_counts(batch)
    except BaseException:
        unsaved_users.update(batch)  # Спробуємо ще раз під час наступного запису
        raise

def record_join(chat_id: int, user_id: int):
    """Запам'ятовує, що юзер вступив при боті, тобто він новачок, а не старожил"""
    key = (chat_id, user_id)
    old_timers.discard(key)
    if key not in joined_members:
        joined_members.add(key)
        unsaved_joins.add(key)

async def load_joins():
    joined_members.update(await storage.load_joins())

async def flush_joins():
    if not unsaved_joins:
        return
    batch = set(unsaved_joins)
    unsaved_joins.clear()
    try:
        await storage.save_joins(batch)
    except BaseException:
        unsaved_joins.update(batch)  # Спробуємо ще раз під час наступного запису
        raise

async def flush_loop():
    # Перший запис раніше: під час деплою старий сервер ще міг дописати
    # дані після нашого старту, тому один раз перечитуємо базу
    delay = min(120, storage.flush_interval)
    reloaded = False
    while True:
        await asyncio.sleep(delay)
        delay = storage.flush_interval
        try:
            await flush_joins()
            await flush_user_counts()
            if not reloaded:
                await load_joins()
                await load_user_counts()
                reloaded = True
        except Exception as e:
            logging.error(f"❌ Не вдалося зберегти дані в базу: {e!r}")

async def retrain_model():
    """Навчає модель у потоці, щоб не блокувати обробку повідомлень"""
    global ml_model
    async with train_lock:
        ml_model = await asyncio.to_thread(build_model, extra_scam_examples * 3)

def check_is_scam(raw_text: str) -> tuple[bool, float]:
    """Перевіряє текст на спам. Повертає (is_scam, probability).
    Threshold: 0.65 (lowered from 0.78 for better recall)"""
    clean_text = sanitize_text(raw_text)
    if not clean_text:
        return False, 0.0
    prob = float(ml_model.predict_proba([clean_text])[0][1])
    return prob > SCAM_THRESHOLD, prob

async def ask_ai_if_unsure(raw_text: str, prob: float) -> bool | None:
    """Думка AI про сумнівний текст. None, якщо вона не потрібна або недоступна"""
    clean_text = sanitize_text(raw_text)
    if not AI_ZONE[0] <= prob <= AI_ZONE[1]:
        return None
    if sum(ch.isalpha() for ch in clean_text) < AI_MIN_LETTERS:
        return None
    return await ask_ai(clean_text)

def has_links_or_mentions(message: Message) -> bool:
    entities = message.entities or message.caption_entities or []
    for entity in entities:
        if entity.type in ("url", "text_link", "mention"):
            return True
    return False

async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    """Перевіряє адміна за кешем, щоб не питати Telegram про кожне повідомлення"""
    async with admins_locks.setdefault(chat_id, asyncio.Lock()):
        refresh_at, admins = admins_cache.get(chat_id, (0.0, set()))
        if time.monotonic() >= refresh_at:
            try:
                members = await bot.get_chat_administrators(chat_id)
                admins = {member.user.id for member in members}
                ttl = ADMINS_CACHE_SECONDS
            except Exception as e:
                logging.error(f"❌ Не вдалося отримати адмінів чату {chat_id}: {e}")
                ttl = ADMINS_RETRY_SECONDS  # Поки що лишаємо старий список
            admins_cache[chat_id] = (time.monotonic() + ttl, admins)
    return user_id in admins

async def is_chat_admin_now(chat_id: int, user_id: int) -> bool:
    """Точна перевірка для команд і перед баном: кеш може не знати про нових і знятих адмінів"""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return await is_chat_admin(chat_id, user_id)

def is_member(member) -> bool:
    return member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and member.is_member
    )

async def is_old_timer(chat_id: int, user_id: int) -> bool:
    """Старожил: зараз учасник чату, а його вступу бот не бачив.
    Коментатори, які не вступали в групу, сюди не потрапляють"""
    key = (chat_id, user_id)
    if key in joined_members:
        return False
    if key in old_timers:
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramBadRequest:
        return False  # Telegram не знає такого учасника
    except Exception as e:
        # Краще пропустити одне повідомлення, ніж забанити старожила через збій мережі
        logging.error(f"❌ Не вдалося перевірити учасника {user_id}: {e}")
        return True
    # Поки чекали на відповідь, міг прийти запис про вступ
    if not is_member(member) or key in joined_members:
        return False
    old_timers.add(key)
    return True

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

# --- ВСТУП І ВИХІД УЧАСНИКІВ ---
# Telegram надсилає ці події, лише якщо бот адмін. Вступ треба записати до першого
# await, бо повідомлення новачка може оброблятися паралельно
@dp.chat_member(F.chat.type.in_({"group", "supergroup"}))
async def handle_member_change(event: ChatMemberUpdated):
    user = event.new_chat_member.user
    if user.is_bot:
        return
    if not is_member(event.new_chat_member):
        old_timers.discard((event.chat.id, user.id))
    elif not is_member(event.old_chat_member):
        record_join(event.chat.id, user.id)

# --- КОМАНДА /train (ТІЛЬКИ ДЛЯ АДМІНІВ) ---
@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("train"))
async def cmd_train_spam(message: Message):
    if not message.from_user:
        return

    if not await is_chat_admin_now(message.chat.id, message.from_user.id):
        return

    # Rate limit /train per admin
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
        if await is_chat_admin_now(message.chat.id, target.from_user.id):
            return
        try:
            await target.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, target.from_user.id, target.from_user.full_name, "Ручний бан через /train")

    if spam_text.strip():
        if spam_text not in extra_scam_examples:
            extra_scam_examples.append(spam_text)
        try:
            await storage.add_example(spam_text)
        except Exception as e:
            logging.error(f"❌ Не вдалося зберегти приклад у базу: {e!r}")
        await retrain_model()
        logging.info(f"🧠 Модель донавчена на новій фразі: {spam_text[:45]}")
        try:
            await message.reply("✅ Модель оновлено")
        except Exception:
            pass

# --- ADMIN COMMANDS ---
# Мають стояти перед основним фільтром, бо він перехоплює всі повідомлення групи
@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("stats"))
async def cmd_stats(message: Message):
    if not message.from_user or not await is_chat_admin_now(message.chat.id, message.from_user.id):
        raise SkipHandler  # Не адмін: далі працює звичайний фільтр
    cache_size = len(user_message_counts)
    immune_users = sum(1 for c in user_message_counts.values() if c >= IMMUNITY_THRESHOLD)
    newcomers = sum(1 for chat_id, _ in joined_members if chat_id == message.chat.id)
    extra_examples = len(extra_scam_examples)
    await message.reply(
        f"📊 <b>Bot Stats</b>\n"
        f"Tracked users: {cache_size}\n"
        f"Immune (≥{IMMUNITY_THRESHOLD} msgs): {immune_users}\n"
        f"Joined this chat since bot was added: {newcomers}\n"
        f"Extra scam examples: {extra_examples}\n"
        f"Model threshold: {SCAM_THRESHOLD}\n"
        f"AI: {'on' if ai_enabled() else 'off'}",
        parse_mode="HTML"
    )

@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("test"))
async def cmd_test(message: Message):
    """Admin command to test ML probability on a reply"""
    if not message.from_user or not await is_chat_admin_now(message.chat.id, message.from_user.id):
        raise SkipHandler  # Не адмін: далі працює звичайний фільтр
    target = message.reply_to_message
    if not target or not (target.text or target.caption):
        await message.reply("Reply to a message with text to test")
        return
    text = target.text or target.caption
    is_scam, prob = check_is_scam(text)
    clean = sanitize_text(text)
    ai_verdict = {True: "SPAM", False: "OK", None: "-"}[await ask_ai_if_unsure(text, prob)]
    await message.reply(
        f"🔬 <b>ML Test</b>\n"
        f"Scam: {'YES' if is_scam else 'NO'} ({prob:.4f})\n"
        f"AI: {ai_verdict}\n"
        f"Cleaned: <code>{html.escape(clean[:200])}</code>",
        parse_mode="HTML"
    )

# --- ОСНОВНИЙ ФІЛЬТР ПОВІДОМЛЕНЬ ---
@dp.message(F.chat.type.in_({"group", "supergroup"}))
@dp.edited_message(F.chat.type.in_({"group", "supergroup"}))
async def handle_group_message(message: Message):
    # Запасний спосіб побачити вступ, якщо бот ще не адмін
    for user in message.new_chat_members or []:
        if not user.is_bot:
            record_join(message.chat.id, user.id)
    # Група стала супергрупою і отримала новий ID: переносимо новачків
    if message.migrate_to_chat_id:
        for chat_id, user_id in list(joined_members):
            if chat_id == message.chat.id:
                record_join(message.migrate_to_chat_id, user_id)
        return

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
        return

    # Імунітет старожилів: вони були в чаті ще до бота
    if await is_old_timer(message.chat.id, user_id):
        return

    # 3. Блок репостів від новачків
    if message.forward_origin is not None:
        if await is_chat_admin_now(message.chat.id, user_id):
            return
        try:
            await message.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, user_id, message.from_user.full_name, "Репост від новачка")
        return

    # 4. Блок посилань/згадок від новачків
    if has_links_or_mentions(message):
        if await is_chat_admin_now(message.chat.id, user_id):
            return
        try:
            await message.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, user_id, message.from_user.full_name, f"Посилання від новачка: {text[:30]}")
        return

    # 5. Перевірка ML-моделлю
    is_scam, prob = check_is_scam(text)
    ai_verdict = await ask_ai_if_unsure(text, prob)
    if ai_verdict is not None:
        is_scam = ai_verdict
    logging.info(f"Юзер: {message.from_user.full_name} [{msg_count}/{IMMUNITY_THRESHOLD}] | Скам: {prob:.2f} | AI: {ai_verdict} | Текст: {text[:35]}")

    if is_scam:
        if await is_chat_admin_now(message.chat.id, user_id):
            return
        try:
            await message.delete()
        except Exception:
            pass
        await ban_user(message.chat.id, user_id, message.from_user.full_name, f"ML ({prob:.2f}), AI: {ai_verdict}: {text[:35]}")
    else:
        # Поки чекали на AI, лічильник міг змінитися
        record_user_activity(user_id, user_message_counts.get(user_id, 0) + 1)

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

async def load_state():
    """Завантажує дані з бази. Без них бот банив би активних учасників
    і вважав би новачків старожилами, тому якщо база недоступна, краще не стартувати зовсім"""
    for attempt in range(1, 6):
        try:
            await load_user_counts()
            await load_joins()
            extra_scam_examples[:] = await storage.load_examples()
            break
        except Exception as e:
            if attempt == 5:
                raise
            logging.warning(f"⏳ База недоступна (спроба {attempt}/5): {e!r}")
            await asyncio.sleep(attempt * 2)
    logging.info(f"💾 Завантажено учасників: {len(user_message_counts)}, вступів: {len(joined_members)}, прикладів /train: {len(extra_scam_examples)}")
    logging.info(f"🤖 AI-перевірка: {'увімкнена' if ai_enabled() else 'вимкнена'}")

async def main():
    if isinstance(storage, SQLiteStorage) and os.environ.get("RENDER"):
        logging.warning("⚠️ DATABASE_URL не задано: на Render дані зникнуть після перезапуску")
    await start_web_server()
    await load_state()
    await retrain_model()
    logging.info("📦 Модель навчена")

    flush_task = asyncio.create_task(flush_loop())
    try:
        # Не відкидаємо події, що накопичилися, поки бот був вимкнений (Telegram
        # тримає їх до 24 год): інакше ті, хто тоді вступив, стали б старожилами
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot)
    finally:
        flush_task.cancel()
        await asyncio.gather(flush_task, return_exceptions=True)
        await flush_joins()
        await flush_user_counts()

if __name__ == "__main__":
    asyncio.run(main())
