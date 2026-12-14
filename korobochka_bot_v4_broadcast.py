import logging
import sqlite3
import re
import html
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = -1003654123781

SECOND_STAGE_BOT = "@sobes_korobochka_bot"
CONTACT_USERNAME = "@Lucius_korobochka_bot"
DB_PATH = "applications.sqlite3"
BAN_DAYS = 1

if not BOT_TOKEN:
    raise ValueError("Не задан BOT_TOKEN!")


logging.basicConfig(format="%(asctime)s | %(levelname)s | %(name)s | %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
PROFILE_OPTIONS = ["Общение", "Поддержка", "Универсал"]
GENDER_OPTIONS = ["Мужской", "Женский"]
YES_NO_OPTIONS = ["Да", "Нет"]


def db():
    return sqlite3.connect(DB_PATH)


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', profile TEXT NOT NULL,
            admin_chat_id INTEGER, admin_message_id INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            rejection_reason TEXT, rejection_type TEXT, ban_until TEXT, status_note TEXT
        )""")
        # Migrate databases created by earlier versions.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(applications)")}
        for col, definition in {
            "rejection_reason": "TEXT", "rejection_type": "TEXT", "ban_until": "TEXT", "status_note": "TEXT"
        }.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE applications ADD COLUMN {col} {definition}")
        conn.execute("""CREATE TABLE IF NOT EXISTS rejection_prompts (
            application_id INTEGER PRIMARY KEY, admin_user_id INTEGER NOT NULL,
            prompt_message_id INTEGER NOT NULL, admin_chat_id INTEGER NOT NULL,
            reason TEXT
        )""")
        prompt_cols = {row[1] for row in conn.execute("PRAGMA table_info(rejection_prompts)")}
        if "reason" not in prompt_cols:
            conn.execute("ALTER TABLE rejection_prompts ADD COLUMN reason TEXT")
        conn.execute("""CREATE TABLE IF NOT EXISTS intake_settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        )""")
        conn.execute("INSERT OR IGNORE INTO intake_settings(key,value) VALUES('open','1')")
        conn.execute("""CREATE TABLE IF NOT EXISTS cooldowns (
            user_id INTEGER PRIMARY KEY, until TEXT NOT NULL, reason TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ban_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, username TEXT,
            display_name TEXT, created_at TEXT NOT NULL, until TEXT NOT NULL, reason TEXT NOT NULL,
            ban_type TEXT NOT NULL, revoked_at TEXT, revoked_by TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS bot_users (
            user_id INTEGER PRIMARY KEY, first_seen TEXT NOT NULL
        )""")
        conn.execute("""INSERT OR IGNORE INTO bot_users(user_id, first_seen)
                        SELECT DISTINCT user_id, COALESCE(created_at, CURRENT_TIMESTAMP)
                        FROM applications""")


def get_setting(key, default=""):
    with db() as conn:
        row = conn.execute("SELECT value FROM intake_settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default


def set_setting(key, value):
    with db() as conn:
        conn.execute("INSERT INTO intake_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def is_intake_open():
    return get_setting("open", "1") == "1"


def register_bot_user(user_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO bot_users(user_id, first_seen) VALUES(?, ?)",
                     (user_id, datetime.now(timezone.utc).isoformat()))


def get_bot_user_ids():
    with db() as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM bot_users")]


async def is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID or not update.effective_user:
        return False
    try:
        member = await context.bot.get_chat_member(ADMIN_CHAT_ID, update.effective_user.id)
        return member.status in ("administrator", "creator")
    except Exception as exc:
        logger.warning("Не удалось проверить права администратора: %s", exc)
        return False


async def broadcast_to_users(context: ContextTypes.DEFAULT_TYPE, message_text: str):
    sent = 0
    failed = 0
    for user_id in get_bot_user_ids():
        try:
            await context.bot.send_message(chat_id=user_id, text=message_text)
            sent += 1
        except Exception as exc:
            failed += 1
            logger.info("Не удалось отправить рассылку пользователю %s: %s", user_id, exc)
    return sent, failed


def get_pending_application(user_id):
    with db() as conn:
        row = conn.execute("SELECT id FROM applications WHERE user_id=? AND status='pending' LIMIT 1", (user_id,)).fetchone()
        return row[0] if row else None


def get_cooldown(user_id):
    with db() as conn:
        row = conn.execute("SELECT until,reason FROM cooldowns WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return None
    try:
        until = datetime.fromisoformat(row[0])
    except ValueError:
        return None
    if until <= datetime.now(timezone.utc):
        with db() as conn:
            conn.execute("DELETE FROM cooldowns WHERE user_id=?", (user_id,))
        return None
    return until, row[1]


def record_ban(user_id, username, display_name, until_iso, reason, ban_type):
    with db() as conn:
        conn.execute("INSERT INTO ban_history(user_id,username,display_name,created_at,until,reason,ban_type) VALUES(?,?,?,?,?,?,?)",
                     (user_id, username, display_name, datetime.now(timezone.utc).isoformat(), until_iso, reason, ban_type))

def get_active_bans():
    now = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        return conn.execute("SELECT user_id,username,display_name,until,reason FROM cooldowns LEFT JOIN (SELECT user_id,username,display_name FROM ban_history WHERE id IN (SELECT MAX(id) FROM ban_history GROUP BY user_id)) USING(user_id) WHERE until > ? ORDER BY until", (now,)).fetchall()

def find_ban_user(identifier):
    identifier = identifier.strip().lstrip('@')
    with db() as conn:
        if identifier.isdigit():
            row = conn.execute("SELECT user_id FROM cooldowns WHERE user_id=?", (int(identifier),)).fetchone()
        else:
            row = conn.execute("SELECT user_id FROM ban_history WHERE lower(username)=lower(?) ORDER BY id DESC LIMIT 1", (identifier,)).fetchone()
    return row[0] if row else None

def unban_user(user_id, admin_label):
    with db() as conn:
        row = conn.execute("SELECT until,reason FROM cooldowns WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM cooldowns WHERE user_id=?", (user_id,))
        conn.execute("UPDATE ban_history SET revoked_at=?,revoked_by=? WHERE user_id=? AND revoked_at IS NULL AND until=?",
                     (datetime.now(timezone.utc).isoformat(), admin_label, user_id, row[0]))
        return row

def get_ban_history(user_id):
    with db() as conn:
        return conn.execute("SELECT created_at,until,reason,ban_type,revoked_at FROM ban_history WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()


def create_application(user_id, profile, chat_id, message_id):
    with db() as conn:
        cur = conn.execute("INSERT INTO applications(user_id,status,profile,admin_chat_id,admin_message_id) VALUES(?, 'pending', ?, ?, ?)", (user_id, profile, chat_id, message_id))
        return cur.lastrowid


def get_application(app_id):
    with db() as conn:
        return conn.execute("SELECT user_id,status,profile,admin_chat_id,admin_message_id,rejection_reason,rejection_type,ban_until,status_note FROM applications WHERE id=?", (app_id,)).fetchone()


def set_status_if_pending(app_id, status, reason=None, rejection_type=None, ban_until=None, status_note=None):
    with db() as conn:
        cur = conn.execute("UPDATE applications SET status=?,rejection_reason=?,rejection_type=?,ban_until=?,status_note=? WHERE id=? AND status='pending'", (status, reason, rejection_type, ban_until, status_note, app_id))
        return cur.rowcount == 1


def add_rejection_prompt(app_id, admin_id, prompt_id, chat_id):
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO rejection_prompts(application_id,admin_user_id,prompt_message_id,admin_chat_id,reason) VALUES(?,?,?,?,NULL)", (app_id, admin_id, prompt_id, chat_id))


def get_prompt_by_message(message_id):
    with db() as conn:
        return conn.execute("SELECT application_id,admin_user_id,admin_chat_id,reason FROM rejection_prompts WHERE prompt_message_id=?", (message_id,)).fetchone()


def get_prompt(app_id):
    with db() as conn:
        return conn.execute("SELECT admin_user_id,prompt_message_id,admin_chat_id,reason FROM rejection_prompts WHERE application_id=?", (app_id,)).fetchone()


def update_prompt_reason(app_id, reason):
    with db() as conn:
        conn.execute("UPDATE rejection_prompts SET reason=? WHERE application_id=?", (reason, app_id))


def remove_prompt(app_id):
    with db() as conn:
        conn.execute("DELETE FROM rejection_prompts WHERE application_id=?", (app_id,))


def has_prompt(app_id):
    with db() as conn:
        return conn.execute("SELECT 1 FROM rejection_prompts WHERE application_id=?", (app_id,)).fetchone() is not None



def cooldown_keyboard(app_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"🚫 Отказать + бан {BAN_DAYS} дней", callback_data=f"rejectban:{app_id}"),
                               InlineKeyboardButton("❌ Отказать без бана", callback_data=f"rejectnoban:{app_id}")]])


def profile_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton("Общение"), KeyboardButton("Поддержка")],
                             [KeyboardButton("Универсал"), KeyboardButton("❌ Отмена")]], resize_keyboard=True)


def gender_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton("Мужской"), KeyboardButton("Женский")],
                             [KeyboardButton("❌ Отмена")]], resize_keyboard=True)


def wellbeing_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton(str(n)) for n in range(1, 6)],
                              [KeyboardButton(str(n)) for n in range(6, 11)],
                              [KeyboardButton("❌ Отмена")]], resize_keyboard=True)


def cancel_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)


def applicant_display(user):
    name = html.escape(user.full_name or "Без имени")
    return f"{name} (@{html.escape(user.username)})" if user.username else f"{name} (ID: <code>{user.id}</code>)"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_bot_user(update.effective_user.id)
    context.user_data.clear()
    text = ("Добро пожаловать в анкетницу бота «Коробочка спокойствия»!\n\n"
            "Чтобы стать администратором бота, вам нужно будет ответить на вопросы, которые задаст вам бот. "
            "Если вы готовы, нажмите на кнопку под сообщением.\n\n"
            f"Возникли проблемы или вы не согласны с решением? Напишите {CONTACT_USERNAME}/n/n"
            "Создано и поддерживается Codegram Team (#Люциус)")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Я готов(а)", callback_data="form_start")]])
    await update.message.reply_text(text, reply_markup=kb)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("Заполнение анкеты отменено. Чтобы начать заново, нажмите /start.", reply_markup=ReplyKeyboardRemove())


async def begin_form(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if not is_intake_open():
        await q.message.reply_text("Набор сейчас закрыт, попробуйте позже. Бот пришлёт уведомление, когда набор откроется.")
        return
    cooldown = get_cooldown(uid)
    if cooldown:
        until, reason = cooldown
        local_until = until.astimezone(ZoneInfo('Europe/Moscow')).strftime("%d.%m.%Y %H:%M МСК")
        await q.message.reply_text(f"Вы не можете подать новую анкету до {local_until}. Причина: {reason}")
        return
    if get_pending_application(uid):
        await q.message.reply_text("У вас уже есть анкета на рассмотрении. Дождитесь решения администратора.")
        return
    context.user_data.clear()
    context.user_data["form"] = {}
    context.user_data["state"] = "profile"
    await q.message.reply_text("1. Желаемый профиль работы:", reply_markup=profile_keyboard())


async def submit_application(update: Update, context: ContextTypes.DEFAULT_TYPE, user=None):
    user = user or update.effective_user
    a = context.user_data.get("form", {})
    profile = a.get("profile", "Не указан")
    age_flag = " ⚠️ (особое рассмотрение)" if a.get("age") in (14, 15) else ""
    text = (f"📨 <b>Новая анкета от {applicant_display(user)}</b>\n\n"
            f"1. Желаемый профиль работы: {html.escape(a.get('profile','—'))}\n"
            f"2. Имя и тэг: {html.escape(a.get('name_tag','—'))}\n"
            f"3. Возраст: {html.escape(str(a.get('age','—')))}{age_flag}\n"
            f"4. Пол: {html.escape(a.get('gender','—'))}\n"
            f"5. Опыт: {html.escape(a.get('experience','—'))}\n"
            f"6. Администрация в других ботах: {html.escape(a.get('other_admin','—'))}\n"
            f"7. Реакция на агрессию: {html.escape(a.get('aggression','—'))}\n"
            f"8. Часовой пояс от МСК: {html.escape(a.get('timezone','—'))}\n"
            f"9. График и время: {html.escape(a.get('schedule','—'))}\n"
            f"10. Состояние: {html.escape(str(a.get('wellbeing','—')))} / 10\n"
            f"11. Юзер для связи: {html.escape(a.get('contact','—'))}")
    sent = await context.bot.send_message(chat_id=ADMIN_CHAT_ID, text=text, parse_mode="HTML")
    app_id = create_application(user.id, profile, sent.chat_id, sent.message_id)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Принять", callback_data=f"accept:{app_id}"),
                              InlineKeyboardButton("❌ Отказать", callback_data=f"reject:{app_id}")]])
    await sent.edit_reply_markup(reply_markup=kb)
    context.user_data.clear()
    await update.effective_message.reply_text("Спасибо за заявку, ожидайте ответа админа.", reply_markup=ReplyKeyboardRemove())


async def contact_self(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user = q.from_user
    if not user.username:
        await q.message.reply_text("У вас нет Telegram-юзернейма. Введите его вручную.", reply_markup=cancel_keyboard())
        context.user_data["state"] = "contact_manual"
        return
    if context.user_data.get("state") != "contact":
        await q.message.reply_text("Этап отправки контакта уже завершён или неактивен. Начните заново через /start.")
        return
    context.user_data.setdefault("form", {})["contact"] = "@" + user.username
    await submit_application(update, context, user=user)


async def choose_manual_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if context.user_data.get("state") != "contact":
        await q.message.reply_text("Этап отправки контакта уже завершён или неактивен. Начните заново через /start.")
        return
    context.user_data["state"] = "contact_manual"
    await q.message.reply_text("Введите ваш Telegram-юзернейм (например, @username):", reply_markup=cancel_keyboard())


async def admin_accept(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    app_id = int(q.data.split(":")[1])
    app = get_application(app_id)
    if not app or app[1] != "pending":
        await q.message.reply_text("Эта заявка уже обработана.")
        return
    uid, _, profile, chat_id, message_id, *_ = app
    if not set_status_if_pending(app_id, "accepted", status_note="Принята"):
        await q.message.reply_text("Эта заявка уже обработана.")
        return
    remove_prompt(app_id)
    reply = ("Вы приняты. Вскоре с вами свяжется администратор." if profile == "Общение"
             else f"Вы приняты, напишите в бот {SECOND_STAGE_BOT} для прохождения второго этапа.")
    try:
        await context.bot.send_message(uid, reply)
    except Exception as exc:
        logger.warning("Не удалось уведомить пользователя %s: %s", uid, exc)
    try:
        await context.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        await context.bot.send_message(chat_id=chat_id, text=f"✅ Заявка №{app_id} принята администратором {html.escape(q.from_user.full_name)}.", reply_to_message_id=message_id, parse_mode="HTML")
    except Exception as exc:
        logger.warning("Не удалось отметить принятие заявки: %s", exc)


async def admin_reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    app_id = int(q.data.split(":")[1]
    )
    app = get_application(app_id)
    if not app or app[1] != "pending":
        await q.message.reply_text("Эта заявка уже обработана.")
        return
    if has_prompt(app_id):
        await q.message.reply_text(f"Для заявки №{app_id} уже запрошена причина отказа.")
        return
    prompt = await q.message.reply_text(f"Введите причину отказа для заявки №{app_id}, ответив на это сообщение, либо нажмите «Пропустить».",
                                      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Пропустить", callback_data=f"skipreason:{app_id}")]]))
    add_rejection_prompt(app_id, q.from_user.id, prompt.message_id, q.message.chat_id)


async def rejection_reason_choice(update: Update, context: ContextTypes.DEFAULT_TYPE, reason):
    q = update.callback_query
    await q.answer()
    app_id = int(q.data.split(":")[1])
    app = get_application(app_id)
    prompt = get_prompt(app_id)
    if not app or app[1] != "pending" or not prompt:
        await q.message.reply_text("Эта заявка уже обработана или причина не запрашивалась.")
        return
    admin_id, prompt_id, chat_id, saved_reason = prompt
    if q.from_user.id != admin_id:
        await q.answer("Причину/решение должен завершить администратор, начавший отказ.", show_alert=True)
        return
    update_prompt_reason(app_id, reason)
    try:
        await q.message.edit_text(f"Причина отказа для заявки №{app_id}: {reason or 'не указана'}. Выберите, выдавать ли 7-дневный бан.", reply_markup=cooldown_keyboard(app_id))
    except Exception as e:
        logger.warning("Не удалось обновить запрос отказа: %s", e)


async def choose_rejection_reason(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    app_id = int(q.data.split(":")[1])
    await rejection_reason_choice(update, context, None)


async def finalize_rejection(update: Update, context: ContextTypes.DEFAULT_TYPE, give_ban: bool):
    q = update.callback_query
    await q.answer()
    app_id = int(q.data.split(":")[1])
    app = get_application(app_id)
    prompt = get_prompt(app_id)
    if not app or app[1] != "pending" or not prompt:
        await q.message.reply_text("Эта заявка уже обработана.")
        return
    admin_id, prompt_id, prompt_chat_id, reason = prompt
    if q.from_user.id != admin_id:
        await q.answer("Отказ должен завершить администратор, начавший его.", show_alert=True)
        return
    uid, _, _, card_chat, card_msg, *_ = app
    now = datetime.now(timezone.utc)
    until = (now + timedelta(days=BAN_DAYS)) if give_ban else None
    ban_iso = until.isoformat() if until else None
    note = (f"Отказ; бан до {until.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')}" if give_ban
            else "Отказ без бана")
    if not set_status_if_pending(app_id, "rejected", reason, "manual", ban_iso, note):
        await q.message.reply_text("Эта заявка уже обработана.")
        return
    remove_prompt(app_id)
    if give_ban:
        with db() as conn:
            conn.execute("INSERT INTO cooldowns(user_id,until,reason) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET until=excluded.until,reason=excluded.reason", (uid, ban_iso, reason or "Отказ в анкете"))
        try:
            chat_user = await context.bot.get_chat(uid)
            ban_username = chat_user.username
            ban_display = chat_user.full_name or ""
        except Exception:
            ban_username = None
            ban_display = ""
        record_ban(uid, ban_username, ban_display, ban_iso, reason or "Отказ в анкете", "manual")
    user_msg = "Ваша анкета не принята."
    if reason:
        user_msg += f"\n\nПричина отказа: {reason}"
    if give_ban:
        user_msg += f"\n\nПовторная подача будет доступна после {until.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')}."
    try:
        await context.bot.send_message(uid, user_msg)
    except Exception as exc:
        logger.warning("Не удалось уведомить пользователя %s: %s", uid, exc)
    try:
        await context.bot.edit_message_reply_markup(chat_id=card_chat, message_id=card_msg, reply_markup=None)
        await context.bot.send_message(chat_id=card_chat, text=f"❌ Заявка №{app_id} отклонена администратором {html.escape(q.from_user.full_name)}. {html.escape(note)}. Причина: {html.escape(reason or 'не указана')}.", reply_to_message_id=card_msg, parse_mode="HTML")
        await q.message.edit_text(f"Отказ по заявке №{app_id} завершён. {note}.")
    except Exception as exc:
        logger.warning("Не удалось отметить отказ: %s", exc)


async def skip_reason(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await rejection_reason_choice(update, context, None)


async def send_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_group_admin(update, context):
        return
    prompt = await update.effective_message.reply_text(
        "Отправьте текст рассылки ответом на это сообщение."
    )
    context.user_data["broadcast_prompt_id"] = prompt.message_id
    context.user_data.pop("broadcast_text", None)


async def handle_group_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.reply_to_message or not msg.text:
        return

    # A /send draft is accepted only as a reply to that admin's own prompt.
    if context.user_data.get("broadcast_prompt_id") == msg.reply_to_message.message_id:
        if not await is_group_admin(update, context):
            await msg.reply_text("Создать рассылку может только администратор группы.")
            return
        draft = msg.text.strip()
        if not draft:
            await msg.reply_text("Текст рассылки пуст. Отправьте текст ответом на сообщение /send.")
            return
        context.user_data["broadcast_text"] = draft
        preview = await msg.reply_text(
            "Предпросмотр рассылки:\\n\\n" + draft + "\\n\\nОтправить всем пользователям?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("📨 Отправить", callback_data="broadcast_send"),
                InlineKeyboardButton("❌ Отмена", callback_data="broadcast_cancel")
            ]])
        )
        context.user_data["broadcast_preview_id"] = preview.message_id
        context.user_data.pop("broadcast_prompt_id", None)
        return
    prompt_info = get_prompt_by_message(msg.reply_to_message.message_id)
    if not prompt_info:
        return
    app_id, admin_id, prompt_chat_id, saved_reason = prompt_info
    if msg.from_user.id != admin_id:
        await msg.reply_text("Причину отказа должен ввести администратор, начавший рассмотрение.")
        return
    reason = msg.text.strip()
    if not reason:
        await msg.reply_text("Причина пустая. Используйте кнопку «Пропустить», если причина не нужна.")
        return
    app = get_application(app_id)
    if not app or app[1] != "pending":
        remove_prompt(app_id)
        await msg.reply_text("Эта заявка уже обработана.")
        return
    update_prompt_reason(app_id, reason)
    try:
        await context.bot.edit_message_text(chat_id=prompt_chat_id, message_id=msg.reply_to_message.message_id,
                                          text=f"Причина отказа для заявки №{app_id}: {reason}. Выберите, выдавать ли 7-дневный бан.",
                                          reply_markup=cooldown_keyboard(app_id))
    except Exception as exc:
        logger.warning("Не удалось обновить сообщение выбора отказа: %s", exc)


async def auto_reject(update: Update, context: ContextTypes.DEFAULT_TYPE, reason, cooldown=False):
    user = update.effective_user
    until = datetime.now(timezone.utc) + timedelta(days=BAN_DAYS) if cooldown else None
    ban_iso = until.isoformat() if until else None
    note = (f"Автоматический отказ; бан до {until.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')}" if cooldown
            else "Автоматический отказ; без бана")
    # No application card is posted for auto-rejections; send applicant notice and store cooldown if applicable.
    if cooldown:
        with db() as conn:
            conn.execute("INSERT INTO cooldowns(user_id,until,reason) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET until=excluded.until,reason=excluded.reason", (user.id, ban_iso, reason))
        record_ban(user.id, user.username, user.full_name or "", ban_iso, reason, "automatic")
    moscow_now = datetime.now(ZoneInfo("Europe/Moscow"))
    text = "Ваша анкета автоматически отклонена.\n\nПричина: " + reason
    if cooldown:
        text += f"\n\nПовторная подача будет доступна после {until.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')}."
    # Log automatic decisions in the admin group, so moderators have a history too.
    try:
        user = update.effective_user
        identity = f"{html.escape(user.full_name or 'Без имени')} (@{html.escape(user.username)})" if user.username else f"{html.escape(user.full_name or 'Без имени')} (ID: <code>{user.id}</code>)"
        status = (f"🚫 Бан заявок до {until.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')}" if cooldown else "🟡 Отказ без бана")
        await context.bot.send_message(ADMIN_CHAT_ID, f"🤖 <b>Автоматический отказ</b>\nПользователь: {identity}\nВремя: {moscow_now.strftime('%d.%m.%Y %H:%M МСК')}\nСтатус: {status}\nПричина: {html.escape(reason)}", parse_mode="HTML")
    except Exception as exc:
        logger.warning("Не удалось записать автоотказ в группу: %s", exc)
    context.user_data.clear()
    await update.effective_message.reply_text(text, reply_markup=ReplyKeyboardRemove())


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text:
        return
    text = msg.text.strip()
    if text == "❌ Отмена":
        await cancel(update, context)
        return
    state = context.user_data.get("state")
    a = context.user_data.get("form", {})
    if not state:
        return

    if state == "profile":
        if text not in PROFILE_OPTIONS:
            await msg.reply_text("Выберите один из профилей: Общение, Поддержка или Универсал.", reply_markup=profile_keyboard())
            return
        a["profile"] = text
        context.user_data["state"] = "name_tag"
        await msg.reply_text("2. Ваше имя и тэг. Введите имя и придумайте тэг через # (например, Имя #Тэг).", reply_markup=cancel_keyboard())

    elif state == "name_tag":
        if "#" not in text or not re.search(r"#\w+", text):
            await msg.reply_text("Пожалуйста, укажите имя и тэг с # (например, Имя #Тэг).", reply_markup=cancel_keyboard())
            return
        a["name_tag"] = text
        context.user_data["state"] = "age"
        await msg.reply_text("3. Сколько вам лет? Введите число.", reply_markup=cancel_keyboard())

    elif state == "age":
        if not text.isdigit() or not 1 <= int(text) <= 120:
            await msg.reply_text("Возраст нужно указать числом от 1 до 120.", reply_markup=cancel_keyboard())
            return
        age = int(text)
        a["age"] = age
        if age < 14:
            await auto_reject(update, context, "Набор ведётся с 14 лет.", cooldown=True)
            return
        context.user_data["state"] = "gender"
        await msg.reply_text("4. Ваш пол:", reply_markup=gender_keyboard())

    elif state == "gender":
        if text not in GENDER_OPTIONS:
            await msg.reply_text("Выберите пол кнопкой: Мужской или Женский.", reply_markup=gender_keyboard())
            return
        a["gender"] = text
        context.user_data["state"] = "experience"
        await msg.reply_text("5. Был ли опыт в данной сфере? Опишите ваши прошлые боты и причины ухода.", reply_markup=cancel_keyboard())

    elif state == "experience":
        a["experience"] = text
        profile = a.get("profile")
        # Common natural-language forms indicating no prior experience.
        low_text = text.lower()
        no_exp = any(phrase in low_text for phrase in ("нет опыта", "-", "нет", "нету", "нет опыт", "не было опыта", "без опыта", "никогда не работ", "не работал", "не работала", "первый раз"))
        if no_exp and profile in ("Поддержка", "Универсал"):
            await auto_reject(update, context, "В пункте 5 указано отсутствие опыта. Для профилей «Поддержка» и «Универсал» требуется опыт.", cooldown=False)
            return
        context.user_data["state"] = "other_admin"
        yesno = ReplyKeyboardMarkup([[KeyboardButton("Да"), KeyboardButton("Нет")], [KeyboardButton("❌ Отмена")]], resize_keyboard=True)
        await msg.reply_text("6. Состоите ли сейчас в каком-либо боте в качестве администрации? (адм, совлд, монтажер, старший адм, влд и т. д.)", reply_markup=yesno)

    elif state == "other_admin":
        if text not in YES_NO_OPTIONS:
            yesno = ReplyKeyboardMarkup([[KeyboardButton("Да"), KeyboardButton("Нет")], [KeyboardButton("❌ Отмена")]], resize_keyboard=True)
            await msg.reply_text("Выберите «Да» или «Нет» кнопкой.", reply_markup=yesno)
            return
        if text == "Да":
            await auto_reject(update, context, "В пункте 6 указано, что вы сейчас состоите в администрации другого бота.", cooldown=True)
            return
        a["other_admin"] = "Нет"
        context.user_data["state"] = "aggression"
        await msg.reply_text("7. Как реагируете на агрессию от пользователя и от другого администратора (во флуде)?", reply_markup=cancel_keyboard())

    elif state == "aggression":
        a["aggression"] = text
        context.user_data["state"] = "timezone"
        await msg.reply_text("8. Ваш часовой пояс (от МСК). Введите число со знаком, например +3, -2 или 0.", reply_markup=cancel_keyboard())

    elif state == "timezone":
        if not re.fullmatch(r"[+-]?\d{1,2}", text):
            await msg.reply_text("Введите число со знаком или без, например +3, -2 или 0.", reply_markup=cancel_keyboard())
            return
        offset = int(text)
        if not -12 <= offset <= 14:
            await msg.reply_text("Укажите разницу с МСК в диапазоне от -12 до +14.", reply_markup=cancel_keyboard())
            return
        a["timezone"] = f"{offset:+d}" if offset else "0"
        context.user_data["state"] = "schedule"
        await msg.reply_text("9. Сколько времени вы готовы уделять работе и в какой промежуток вам удобнее всего работать?", reply_markup=cancel_keyboard())

    elif state == "schedule":
        a["schedule"] = text
        context.user_data["state"] = "wellbeing"
        await msg.reply_text("10. Оцените ваше морально-физическое состояние от 1 до 10.", reply_markup=wellbeing_keyboard())

    elif state == "wellbeing":
        if not text.isdigit() or not 1 <= int(text) <= 10:
            await msg.reply_text("Выберите число от 1 до 10.", reply_markup=wellbeing_keyboard())
            return
        score = int(text)
        a["wellbeing"] = score
        if score < 7:
            await auto_reject(update, context, f"Оценка в пункте 10 ниже 7 ({score}/10).", cooldown=True)
            return
        context.user_data["state"] = "contact"
        user = update.effective_user
        buttons = []
        if user.username:
            buttons.append([InlineKeyboardButton(f"📩 Отправить мой юзер @{user.username}", callback_data="contact_self")])
        buttons.append([InlineKeyboardButton("✍️ Ввести юзер вручную", callback_data="contact_manual")])
        await msg.reply_text("11. Юзер для связи.", reply_markup=ReplyKeyboardRemove())
        await msg.reply_text("Выберите способ отправки юзера:", reply_markup=InlineKeyboardMarkup(buttons))

    elif state == "contact_manual":
        contact = text.removeprefix("@").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", contact):
            await msg.reply_text("Введите корректный Telegram-юзернейм (5–32 символа, латиница, цифры и подчёркивание).", reply_markup=cancel_keyboard())
            return
        a["contact"] = "@" + contact
        await submit_application(update, context)


async def broadcast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await is_group_admin(update, context):
        await q.answer("Только администратор группы может управлять рассылкой.", show_alert=True)
        return
    await q.answer()
    if q.data == "broadcast_cancel":
        context.user_data.pop("broadcast_text", None)
        context.user_data.pop("broadcast_preview_id", None)
        await q.edit_message_text("Рассылка отменена.")
        return

    draft = context.user_data.get("broadcast_text")
    if not draft or context.user_data.get("broadcast_preview_id") != q.message.message_id:
        await q.edit_message_text("Черновик рассылки не найден или уже обработан.")
        return

    context.user_data.pop("broadcast_text", None)
    context.user_data.pop("broadcast_preview_id", None)
    await q.edit_message_reply_markup(reply_markup=None)
    sent, failed = await broadcast_to_users(context, draft)
    await q.message.reply_text(
        f"✅ Рассылка завершена. Доставлено: {sent}. Не доставлено: {failed}."
    )


async def admin_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    if data.startswith("accept:"):
        await admin_accept(update, context)
    elif data.startswith("reject:"):
        await admin_reject(update, context)
    elif data.startswith("skipreason:"):
        await skip_reason(update, context)
    elif data.startswith("rejectban:"):
        await finalize_rejection(update, context, True)
    elif data.startswith("rejectnoban:"):
        await finalize_rejection(update, context, False)


async def open_intake(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    set_setting("open", "1")
    await update.effective_message.reply_text("🟢 Набор открыт. Пользователи могут подавать анкеты.")
    sent, failed = await broadcast_to_users(
        context, "🟢 Открыт набор в администрацию! Нажмите /start, чтобы подать анкету."
    )
    await update.effective_message.reply_text(
        f"Уведомление о наборе отправлено: {sent}. Не доставлено: {failed}."
    )


async def close_intake(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    set_setting("open", "0")
    await update.effective_message.reply_text("🔴 Набор закрыт. Новые анкеты не принимаются.")


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    if not context.args:
        await update.effective_message.reply_text("Использование: /unban @username или /unban Telegram_ID")
        return
    target = find_ban_user(context.args[0])
    if target is None:
        await update.effective_message.reply_text("Активный бан не найден по этому username/ID. Username для поиска должен быть сохранён в истории банов.")
        return
    result = unban_user(target, update.effective_user.full_name)
    if not result:
        await update.effective_message.reply_text("У пользователя нет активного бана.")
        return
    await update.effective_message.reply_text(f"✅ Ограничение для ID {target} снято. История бана сохранена.")
    try:
        await context.bot.send_message(target, "Ваш запрет на повторную подачу анкеты снят администратором. Вы можете подать анкету, если набор открыт.")
    except Exception as exc:
        logger.info("Не удалось уведомить пользователя об отмене бана: %s", exc)


def find_history_user(identifier):
    identifier = identifier.strip().lstrip('@')
    with db() as conn:
        if identifier.isdigit():
            row = conn.execute("SELECT user_id FROM ban_history WHERE user_id=? ORDER BY id DESC LIMIT 1", (int(identifier),)).fetchone()
        else:
            row = conn.execute("SELECT user_id FROM ban_history WHERE lower(username)=lower(?) ORDER BY id DESC LIMIT 1", (identifier,)).fetchone()
    return row[0] if row else None

async def banhistory_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    if not context.args:
        await update.effective_message.reply_text("Использование: /banhistory @username или /banhistory Telegram_ID")
        return
    target = find_history_user(context.args[0])
    if target is None:
        await update.effective_message.reply_text("История банов для этого пользователя не найдена.")
        return
    history = get_ban_history(target)
    lines = [f"📚 <b>История банов пользователя ID <code>{target}</code>:</b>"]
    for created_iso, until_iso, reason, ban_type, revoked_iso in history:
        created = datetime.fromisoformat(created_iso).astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
        until = datetime.fromisoformat(until_iso).astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
        label = "Автоматический" if ban_type == "automatic" else "Ручной"
        status = "Снят администратором" if revoked_iso else ("Истёк" if datetime.fromisoformat(until_iso) <= datetime.now(timezone.utc) else "Активен")
        if revoked_iso:
            revoked = datetime.fromisoformat(revoked_iso).astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
            status += f" ({revoked})"
        lines.append(f"• {label}: выдан {created}, до {until}; статус: {status}; причина: {html.escape(reason)}")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def bans_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    bans = get_active_bans()
    if not bans:
        await update.effective_message.reply_text("Активных банов нет.")
        return
    now = datetime.now(timezone.utc)
    lines = ["🚫 <b>Активные баны:</b>"]
    for uid, username, display_name, until_iso, reason in bans:
        until = datetime.fromisoformat(until_iso).astimezone(ZoneInfo("Europe/Moscow"))
        label = f"@{html.escape(username)}" if username else f"ID <code>{uid}</code>"
        if display_name:
            label += f" — {html.escape(display_name)}"
        lines.append(f"• {label}; до {until.strftime('%d.%m.%Y %H:%M МСК')}; причина: {html.escape(reason)}")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


def main():
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_NEW_TOKEN_HERE":
        raise RuntimeError("Задайте новый BOT_TOKEN в переменной окружения BOT_TOKEN.")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("open", open_intake))
    app.add_handler(CommandHandler("ADM_open", open_intake))
    app.add_handler(CommandHandler("close", close_intake))
    app.add_handler(CommandHandler("ADM_close", close_intake))
    app.add_handler(CommandHandler("ADM_send", send_command))
    app.add_handler(CommandHandler("unban", unban_command))
    app.add_handler(CommandHandler("bans", bans_command))
    app.add_handler(CommandHandler("banhistory", banhistory_command))
    app.add_handler(CallbackQueryHandler(begin_form, pattern=r"^form_start$"))
    app.add_handler(CallbackQueryHandler(contact_self, pattern=r"^contact_self$"))
    app.add_handler(CallbackQueryHandler(choose_manual_contact, pattern=r"^contact_manual$"))
    app.add_handler(CallbackQueryHandler(broadcast_callback, pattern=r"^broadcast_(send|cancel)$"))
    app.add_handler(CallbackQueryHandler(admin_callback_router, pattern=r"^(accept:|reject:|skipreason:|rejectban:|rejectnoban:)"))
    app.add_handler(MessageHandler(filters.Chat(chat_id=ADMIN_CHAT_ID) & filters.TEXT & ~filters.COMMAND, handle_group_text))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, text_router))
    logger.info("Бот запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
