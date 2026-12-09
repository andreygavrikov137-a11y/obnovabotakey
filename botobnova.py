"""
Telegram-бот: рефералка + Steam-ключи, капча, обязательная подписка, меню-клавиатура.

Запуск:
    pip install -r requirements.txt
    export BOT_TOKEN="123:ABC"       # токен от @BotFather
    export ADMIN_ID="123456789"      # твой Telegram ID (узнать у @userinfobot)
    export ADMIN_USERNAME="your_nick"  # без @ (показывается в поддержке)
    python bot.py

ВАЖНО: бот должен быть АДМИНИСТРАТОРОМ в каналах @akkstim и @keyboxprobot,
иначе Telegram не даст ему проверять подписку.

Админ-команды (только для ADMIN_ID):
    /addkeys            — загрузить ключи (текстом по одному в строке или .txt файлом)
    /stats              — статистика
    /ban <id>  /unban <id>
    Ответ на сообщение из поддержки (reply) — уйдёт пользователю.
"""

import asyncio
import html
import io
import logging
import os
import random
import time
from datetime import datetime

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import SkipHandler
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

# ============================ НАСТРОЙКИ ============================
BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_TOKEN_HERE")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
CHANNELS = ["@akkstim", "@keyboxprobot"]  # обязательные каналы
REFS_PER_KEY = 2                          # сколько рефералов на 1 ключ
DB_PATH = os.getenv("DB_PATH", "bot.db")
# ===================================================================

# Тексты кнопок (reply-клавиатура)
BTN_REF = "👥 Рефералка"
BTN_TOP = "🏆 Топ"
BTN_KEYS = "🎁 Мои ключи"
BTN_RULES = "📜 Правила"
BTN_SUPPORT = "🆘 Поддержка"
BTN_CHECK = "🔄 Проверить подписку"
BTN_CANCEL = "❌ Отмена"

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль",
          "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]

CAPTCHA_EMOJI = {
    "🍎": "яблоко", "🐱": "кота", "🚗": "машину", "⭐": "звезду",
    "🎮": "геймпад", "🌲": "ёлку", "🔑": "ключ", "🍕": "пиццу",
}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

router = Router()
admin_router = Router()
admin_router.message.filter(F.from_user.id == ADMIN_ID)

db: aiosqlite.Connection
payout_lock = asyncio.Lock()
BOT_USERNAME = ""


class Captcha(StatesGroup):
    waiting = State()


class Support(StatesGroup):
    waiting = State()


class AdminKeys(StatesGroup):
    waiting = State()


# ============================== БАЗА ===============================
async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            referrer_id INTEGER,
            captcha_ok INTEGER DEFAULT 0,
            activated INTEGER DEFAULT 0,
            refs INTEGER DEFAULT 0,
            keys_given INTEGER DEFAULT 0,
            banned INTEGER DEFAULT 0,
            joined_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS keys(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE,
            owner_id INTEGER,
            given_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS refs_log(
            referrer_id INTEGER,
            referee_id INTEGER UNIQUE,
            ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS support_map(
            admin_msg_id INTEGER PRIMARY KEY,
            user_id INTEGER
        );
        """
    )
    await db.commit()


async def get_user(uid: int):
    cur = await db.execute("SELECT * FROM users WHERE user_id=?", (uid,))
    return await cur.fetchone()


async def upsert_user(tg_user, referrer_id=None):
    u = await get_user(tg_user.id)
    if u:
        await db.execute(
            "UPDATE users SET username=?, first_name=? WHERE user_id=?",
            (tg_user.username, tg_user.first_name, tg_user.id),
        )
    else:
        await db.execute(
            "INSERT INTO users(user_id, username, first_name, referrer_id, joined_at) VALUES(?,?,?,?,?)",
            (tg_user.id, tg_user.username, tg_user.first_name, referrer_id, int(time.time())),
        )
    await db.commit()


def label(row) -> str:
    """@username или имя — уже экранировано для HTML."""
    if row["username"]:
        return "@" + html.escape(row["username"])
    return html.escape(row["first_name"] or str(row["user_id"]))


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_REF), KeyboardButton(text=BTN_TOP)],
            [KeyboardButton(text=BTN_KEYS), KeyboardButton(text=BTN_RULES)],
            [KeyboardButton(text=BTN_SUPPORT)],
        ],
        resize_keyboard=True,
    )


def single_kb(text: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=text)]], resize_keyboard=True)


async def safe_send(bot: Bot, chat_id: int, text: str, **kw):
    try:
        return await bot.send_message(chat_id, text, **kw)
    except Exception as e:  # пользователь заблокировал бота и т.п.
        log.warning("send to %s failed: %s", chat_id, e)
        return None


# ============================ ПОДПИСКА =============================
async def is_subscribed(bot: Bot, uid: int) -> bool:
    for ch in CHANNELS:
        try:
            m = await bot.get_chat_member(ch, uid)
        except Exception as e:
            log.error("get_chat_member(%s) failed — бот админ в канале? %s", ch, e)
            return False
        if m.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
            return False
        if m.status == ChatMemberStatus.RESTRICTED and not getattr(m, "is_member", True):
            return False
    return True


def sub_prompt_text() -> str:
    links = "\n".join(f"• https://t.me/{c.lstrip('@')}" for c in CHANNELS)
    return (
        "📢 <b>Чтобы пользоваться ботом, подпишись на оба канала:</b>\n\n"
        f"{links}\n\n"
        f"После подписки нажми «{BTN_CHECK}»."
    )


# ============================== КАПЧА ==============================
async def send_captcha(message: Message, state: FSMContext):
    if random.random() < 0.5:
        a, b = random.randint(2, 9), random.randint(2, 9)
        answer = str(a + b)
        question = f"Сколько будет <b>{a} + {b}</b>?"
        options = {answer}
        while len(options) < 4:
            options.add(str(random.randint(4, 18)))
    else:
        answer = random.choice(list(CAPTCHA_EMOJI))
        question = f"Нажми на кнопку с эмодзи: <b>{CAPTCHA_EMOJI[answer]}</b>"
        options = {answer}
        while len(options) < 4:
            options.add(random.choice(list(CAPTCHA_EMOJI)))
    options = list(options)
    random.shuffle(options)
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=o) for o in options[:2]],
            [KeyboardButton(text=o) for o in options[2:]],
        ],
        resize_keyboard=True,
    )
    await state.set_state(Captcha.waiting)
    await state.update_data(answer=answer)
    await message.answer(f"🤖 <b>Проверка на бота</b>\n\n{question}", reply_markup=kb)


# ============================== ДОСТУП =============================
async def gate(message: Message, state: FSMContext) -> bool:
    """True — пользователь прошёл капчу и подписан на каналы."""
    await upsert_user(message.from_user)
    u = await get_user(message.from_user.id)
    if u["banned"]:
        await message.answer("🚫 Ты заблокирован в этом боте.")
        return False
    if not u["captcha_ok"]:
        await send_captcha(message, state)
        return False
    if not await is_subscribed(message.bot, message.from_user.id):
        await message.answer(sub_prompt_text(), reply_markup=single_kb(BTN_CHECK),
                             disable_web_page_preview=True)
        return False
    await try_activate(message.bot, message.from_user.id)
    return True


async def try_activate(bot: Bot, uid: int):
    """Реферал засчитывается один раз — после капчи и подписки на оба канала."""
    cur = await db.execute(
        "UPDATE users SET activated=1 WHERE user_id=? AND activated=0", (uid,))
    await db.commit()
    if cur.rowcount == 0:
        return
    u = await get_user(uid)
    ref = u["referrer_id"]
    if not ref or ref == uid or not await get_user(ref):
        return
    await db.execute("INSERT OR IGNORE INTO refs_log VALUES(?,?,?)", (ref, uid, int(time.time())))
    await db.execute("UPDATE users SET refs=refs+1 WHERE user_id=?", (ref,))
    await db.commit()
    r = await get_user(ref)
    left = REFS_PER_KEY - r["refs"] % REFS_PER_KEY
    extra = "" if r["refs"] % REFS_PER_KEY == 0 else f"\nДо следующего ключа: {left}"
    await safe_send(bot, ref, f"✅ Реферал засчитан: {label(u)}\nВсего приглашено: <b>{r['refs']}</b>{extra}")
    await payout(bot, ref)


async def payout(bot: Bot, uid: int):
    """Выдаёт ключи за рефералов (1 ключ за каждые REFS_PER_KEY)."""
    async with payout_lock:
        u = await get_user(uid)
        owed = u["refs"] // REFS_PER_KEY - u["keys_given"]
        for _ in range(max(owed, 0)):
            cur = await db.execute("SELECT id, key FROM keys WHERE owner_id IS NULL ORDER BY id LIMIT 1")
            row = await cur.fetchone()
            if not row:
                await safe_send(bot, ADMIN_ID, f"⚠️ Закончились ключи! Пользователь {label(u)} "
                                               f"(<code>{uid}</code>) ждёт ключ. Добавь через /addkeys — выдам автоматически.")
                await safe_send(bot, uid, "🎁 Тебе положен ключ, но они временно закончились. "
                                          "Как только админ добавит новые — я пришлю его сам.")
                return
            await db.execute("UPDATE keys SET owner_id=?, given_at=? WHERE id=?",
                             (uid, int(time.time()), row["id"]))
            await db.execute("UPDATE users SET keys_given=keys_given+1 WHERE user_id=?", (uid,))
            await db.commit()
            await safe_send(
                bot, uid,
                f"🎁 <b>Ты получил Steam-ключ</b> за приглашение {REFS_PER_KEY} друзей!\n\n"
                f"<code>{html.escape(row['key'])}</code>\n\n"
                "Активация: Steam → Игры → Активировать через Steam.",
            )


WELCOME = (
    "🎮 <b>Добро пожаловать!</b>\n\n"
    f"Приглашай друзей по своей ссылке — за каждых {REFS_PER_KEY} приглашённых друзей "
    "получаешь Steam-ключ. Лучшие по рефералам каждый месяц получают игры.\n\n"
    f"Подробности — в разделе «{BTN_RULES}»."
)

RULES = (
    "📜 <b>О боте и правилах</b>\n\n"
    "<b>Как это работает</b>\n"
    f"Ты делишься личной ссылкой. Когда друг переходит по ней, проходит капчу и подписывается на оба канала — "
    f"он засчитывается, и тебе приходит уведомление. За каждых <b>{REFS_PER_KEY}</b> засчитанных рефералов "
    "бот автоматически присылает Steam-ключ.\n\n"
    "<b>Что делает каждая кнопка</b>\n"
    f"{BTN_REF} — твоя реферальная ссылка, сколько друзей приглашено, сколько ключей получено и сколько осталось до следующего.\n"
    f"{BTN_TOP} — 5 лучших по приглашениям за текущий месяц и твоё место. В конце месяца за эти места выдаются подарки — крутые игры.\n"
    f"{BTN_KEYS} — все ключи, которые ты уже получил (чтобы не потерять).\n"
    f"{BTN_RULES} — этот раздел.\n"
    f"{BTN_SUPPORT} — связь с админом бота: вопросы, проблемы, жалобы.\n\n"
    "<b>Правила</b>\n"
    "1. Мошенничество запрещено: накрутка рефералов ботами, фейковыми и мультиаккаунтами, "
    "приглашение самого себя, любые схемы обмана.\n"
    "2. Реферал засчитывается только после капчи и подписки на оба канала.\n"
    "3. Для пользования ботом нужно оставаться подписанным на оба канала.\n"
    "4. При нарушении админ вправе обнулить рефералы, забрать награды и заблокировать аккаунт без предупреждения.\n"
    "5. Решения админа по призам топа окончательные.\n\n"
    "Удачи! 🍀"
)


# ============================== ХЕНДЛЕРЫ ===========================
@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    if not await get_user(uid):
        ref = None
        if command.args and command.args.startswith("ref_"):
            try:
                r = int(command.args[4:])
            except ValueError:
                r = None
            if r and r != uid and await get_user(r):
                ref = r
        await upsert_user(message.from_user, ref)
    if await gate(message, state):
        await message.answer(WELCOME, reply_markup=main_kb())


@router.message(Captcha.waiting)
async def captcha_answer(message: Message, state: FSMContext):
    data = await state.get_data()
    if message.text and message.text.strip() == data.get("answer"):
        await db.execute("UPDATE users SET captcha_ok=1 WHERE user_id=?", (message.from_user.id,))
        await db.commit()
        await state.clear()
        await message.answer("✅ Капча пройдена!")
        if await gate(message, state):
            await message.answer(WELCOME, reply_markup=main_kb())
    else:
        await message.answer("❌ Неверно, попробуй ещё раз.")
        await send_captcha(message, state)


@router.message(Support.waiting)
async def support_message(message: Message, state: FSMContext):
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Отменено.", reply_markup=main_kb())
        return
    u = await get_user(message.from_user.id)
    header = await message.bot.send_message(
        ADMIN_ID,
        f"📩 <b>Обращение</b> от {label(u)} (id <code>{u['user_id']}</code>)\n"
        "Ответь <b>реплаем</b> на это или на следующее сообщение — ответ уйдёт пользователю.",
    )
    copy = await message.bot.copy_message(ADMIN_ID, message.chat.id, message.message_id)
    for mid in (header.message_id, copy.message_id):
        await db.execute("INSERT OR REPLACE INTO support_map VALUES(?,?)", (mid, u["user_id"]))
    await db.commit()
    await state.clear()
    await message.answer("✅ Сообщение отправлено админу. Ответ придёт сюда, в бота.", reply_markup=main_kb())


@router.message(F.text == BTN_CHECK)
async def check_sub(message: Message, state: FSMContext):
    if await gate(message, state):
        await message.answer("✅ Подписка подтверждена!", reply_markup=main_kb())


@router.message(F.text == BTN_REF)
async def ref_menu(message: Message, state: FSMContext):
    if not await gate(message, state):
        return
    u = await get_user(message.from_user.id)
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{u['user_id']}"
    left = REFS_PER_KEY - u["refs"] % REFS_PER_KEY
    await message.answer(
        "👥 <b>Реферальная система</b>\n\n"
        f"Твоя ссылка:\n<code>{link}</code>\n\n"
        f"Приглашено (засчитано): <b>{u['refs']}</b>\n"
        f"Получено ключей: <b>{u['keys_given']}</b>\n"
        f"До следующего ключа: <b>{left}</b>\n\n"
        f"За каждых {REFS_PER_KEY} друзей — Steam-ключ. Друг засчитывается после капчи и подписки на оба канала.",
        disable_web_page_preview=True,
    )


@router.message(F.text == BTN_TOP)
async def top_menu(message: Message, state: FSMContext):
    if not await gate(message, state):
        return
    now = datetime.now()
    start = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    cur = await db.execute(
        """SELECT r.referrer_id AS user_id, u.username, u.first_name, COUNT(*) AS c
           FROM refs_log r JOIN users u ON u.user_id = r.referrer_id
           WHERE r.ts >= ? GROUP BY r.referrer_id
           ORDER BY c DESC, MIN(r.ts) ASC LIMIT 5""", (start,))
    rows = await cur.fetchall()
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    if rows:
        lines = [f"{medals[i]} {label(r)} — <b>{r['c']}</b>" for i, r in enumerate(rows)]
    else:
        lines = ["Пока никого — стань первым!"]
    cur = await db.execute("SELECT COUNT(*) AS c FROM refs_log WHERE referrer_id=? AND ts>=?",
                           (message.from_user.id, start))
    mine = (await cur.fetchone())["c"]
    await message.answer(
        f"🏆 <b>Топ-5 за {MONTHS[now.month - 1]}</b>\n\n" + "\n".join(lines) +
        f"\n\nТвои приглашения в этом месяце: <b>{mine}</b>\n"
        "🎁 В конце месяца за призовые места — подарки в виде крутых игр.",
    )


@router.message(F.text == BTN_KEYS)
async def my_keys(message: Message, state: FSMContext):
    if not await gate(message, state):
        return
    cur = await db.execute("SELECT key FROM keys WHERE owner_id=? ORDER BY given_at", (message.from_user.id,))
    rows = await cur.fetchall()
    if not rows:
        await message.answer(f"У тебя пока нет ключей. Пригласи {REFS_PER_KEY} друзей — и получишь первый! 🎁")
        return
    keys = "\n".join(f"<code>{html.escape(r['key'])}</code>" for r in rows)
    await message.answer(f"🎁 <b>Твои ключи ({len(rows)}):</b>\n\n{keys}")


@router.message(F.text == BTN_RULES)
async def rules(message: Message, state: FSMContext):
    if not await gate(message, state):
        return
    await message.answer(RULES)


@router.message(F.text == BTN_SUPPORT)
async def support(message: Message, state: FSMContext):
    if not await gate(message, state):
        return
    await state.set_state(Support.waiting)
    await message.answer(
        "🆘 <b>Поддержка</b>\n\n"
        f"Админ бота: @{html.escape(ADMIN_USERNAME)}\n"
        "Или просто напиши своё сообщение сюда одним сообщением — я передам его админу, ответ придёт в этот чат.",
        reply_markup=single_kb(BTN_CANCEL),
    )


# ============================== АДМИН ==============================
@admin_router.message(Command("addkeys"))
async def admin_addkeys(message: Message, state: FSMContext):
    await state.set_state(AdminKeys.waiting)
    await message.answer("Пришли ключи: текстом (по одному в строке) или .txt файлом.\n"
                         "Отмена — кнопка ниже.", reply_markup=single_kb(BTN_CANCEL))


@admin_router.message(AdminKeys.waiting)
async def admin_keys_receive(message: Message, state: FSMContext):
    if message.text in (BTN_CANCEL, "/cancel"):
        await state.clear()
        await message.answer("Отменено.", reply_markup=main_kb())
        return
    text = ""
    if message.document:
        buf = io.BytesIO()
        await message.bot.download(message.document, destination=buf)
        text = buf.getvalue().decode("utf-8", errors="ignore")
    elif message.text:
        text = message.text
    keys = [k.strip() for k in text.splitlines() if k.strip()]
    if not keys:
        await message.answer("Не нашёл ключей, пришли ещё раз.")
        return
    added = 0
    for k in keys:
        cur = await db.execute("INSERT OR IGNORE INTO keys(key) VALUES(?)", (k,))
        added += cur.rowcount
    await db.commit()
    await state.clear()
    # выдать тем, кто ждал ключ
    cur = await db.execute("SELECT user_id FROM users WHERE refs / ? > keys_given", (REFS_PER_KEY,))
    for r in await cur.fetchall():
        await payout(message.bot, r["user_id"])
    await message.answer(f"✅ Добавлено ключей: {added} (дубликаты пропущены).", reply_markup=main_kb())


@admin_router.message(Command("stats"))
async def admin_stats(message: Message):
    async def one(sql):
        cur = await db.execute(sql)
        return (await cur.fetchone())[0]
    await message.answer(
        "📊 <b>Статистика</b>\n"
        f"Пользователей: {await one('SELECT COUNT(*) FROM users')}\n"
        f"Прошли капчу и подписку: {await one('SELECT COUNT(*) FROM users WHERE activated=1')}\n"
        f"Засчитано рефералов: {await one('SELECT COUNT(*) FROM refs_log')}\n"
        f"Ключей свободно: {await one('SELECT COUNT(*) FROM keys WHERE owner_id IS NULL')}\n"
        f"Ключей выдано: {await one('SELECT COUNT(*) FROM keys WHERE owner_id IS NOT NULL')}"
    )


@admin_router.message(Command("ban", "unban"))
async def admin_ban(message: Message, command: CommandObject):
    try:
        uid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Формат: /ban 123456789")
        return
    await db.execute("UPDATE users SET banned=? WHERE user_id=?", (1 if command.command == "ban" else 0, uid))
    await db.commit()
    await message.answer("Готово.")


@admin_router.message(F.reply_to_message)
async def admin_reply(message: Message):
    cur = await db.execute("SELECT user_id FROM support_map WHERE admin_msg_id=?",
                           (message.reply_to_message.message_id,))
    row = await cur.fetchone()
    if not row:
        raise SkipHandler
    await safe_send(message.bot, row["user_id"], "💬 <b>Ответ поддержки:</b>")
    try:
        await message.bot.copy_message(row["user_id"], message.chat.id, message.message_id)
        await message.answer("✅ Отправлено пользователю.")
    except Exception as e:
        await message.answer(f"Не удалось отправить: {e}")


# Любой другой текст — показать меню (если доступ есть)
@router.message(F.text)
async def fallback(message: Message, state: FSMContext):
    if await gate(message, state):
        await message.answer("Выбери действие в меню 👇", reply_markup=main_kb())


# =============================== ЗАПУСК ============================
async def main():
    global BOT_USERNAME
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    BOT_USERNAME = (await bot.get_me()).username
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
