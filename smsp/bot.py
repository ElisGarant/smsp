"""
Telegram-бот управления юзерботом-парсером.
Мультипользовательский режим: каждый пользователь управляет своим парсером.
Админы могут добавлять/удалять пользователей через /add и /remove.
"""

import asyncio
import json
import logging
from pathlib import Path

from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.utils.markdown import hbold, hcode, hitalic

from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
    FloodWaitError,
)
from telethon.tl.functions.messages import GetForumTopicsRequest, GetDialogFiltersRequest

from config import cfg
from users import is_allowed, add_user, remove_user, get_allowed
from userbot import (
    data_file_for, session_name_for, load_data as _load_user_data,
    start_userbot_for, stop_userbot_for,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [BOT] %(levelname)s %(message)s")
log = logging.getLogger(__name__)

bot    = Bot(token=cfg.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
dp     = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

import shared as _shared

# auth_clients: user_id -> TelegramClient в процессе авторизации
_auth_clients: dict[int, TelegramClient] = {}


# ══════════════════════════════════════════════════════════════════════════════
#  FSM состояния
# ══════════════════════════════════════════════════════════════════════════════

class Auth(StatesGroup):
    waiting_phone    = State()
    waiting_code     = State()
    waiting_2fa      = State()

class Form(StatesGroup):
    waiting_chat         = State()
    waiting_topic        = State()
    waiting_keyword      = State()
    waiting_ignored_user = State()


# ══════════════════════════════════════════════════════════════════════════════
#  Данные (на пользователя)
# ══════════════════════════════════════════════════════════════════════════════

def load_data(user_id: int) -> dict:
    return _load_user_data(user_id)


def save_data(user_id: int, data: dict):
    with open(data_file_for(user_id), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    # Сбрасываем кеш userbot.py чтобы он подхватил изменения сразу
    from userbot import get_cache
    get_cache(user_id).invalidate()


def normalize_chat(value: str) -> str:
    value = value.strip()
    try:
        return str(int(value))
    except ValueError:
        pass
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
            break
    value = value.split("/")[0].split("?")[0]
    return ("" if value.startswith("@") else "@") + value.lower()


def is_authorized(user_id: int) -> bool:
    return Path(f"{session_name_for(user_id)}.session").exists()


def chat_entry_label(entry: dict | str) -> str:
    if isinstance(entry, str):
        return entry
    cid = entry.get("id", "?")
    tid = entry.get("topic_id")
    name = entry.get("title", str(cid))
    topic_name = entry.get("topic_name")
    if tid is not None:
        label = topic_name or f"топик #{tid}"
        return f"{name} › {label}"
    return name


def chat_entry_key(entry: dict | str) -> str:
    if isinstance(entry, str):
        return entry
    cid = entry.get("id", "")
    tid = entry.get("topic_id")
    if tid is not None:
        return f"{cid}__t{tid}"
    return str(cid)


# ══════════════════════════════════════════════════════════════════════════════
#  Проверка доступа
# ══════════════════════════════════════════════════════════════════════════════

def is_admin(uid: int) -> bool:
    return uid in cfg.admins

def check_access(uid: int) -> bool:
    return is_allowed(uid)


# ══════════════════════════════════════════════════════════════════════════════
#  Клавиатуры
# ══════════════════════════════════════════════════════════════════════════════

def kb_main(active: bool, dedup: bool = True, admin: bool = False) -> InlineKeyboardMarkup:
    toggle_text = "🔴 Выключить парсер" if active else "🟢 Включить парсер"
    toggle_cb   = "toggle_off"          if active else "toggle_on"
    dedup_text  = "👤 Уникальные авторы: ВКЛ" if dedup else "👥 Уникальные авторы: ВЫКЛ"
    dedup_cb    = "dedup_off" if dedup else "dedup_on"
    rows = [
        [
            InlineKeyboardButton(text="💬 Чаты",           callback_data="menu_chats"),
            InlineKeyboardButton(text="🔑 Ключевые слова", callback_data="menu_keywords"),
        ],
        [InlineKeyboardButton(text="🚫 Игнор-лист",        callback_data="menu_ignored")],
        [InlineKeyboardButton(text="📊 Статус",            callback_data="status")],
        [InlineKeyboardButton(text=toggle_text,            callback_data=toggle_cb)],
        [InlineKeyboardButton(text=dedup_text,             callback_data=dedup_cb)],
        [InlineKeyboardButton(text="🔑 Сменить аккаунт",   callback_data="reauth")],
        [InlineKeyboardButton(text="🧹 Очистить всё",      callback_data="confirm_clear")],
    ]
    if admin:
        rows.append([InlineKeyboardButton(text="👥 Управление пользователями", callback_data="menu_users")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_start_auth() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Авторизоваться", callback_data="start_auth")],
    ])


CHATS_PAGE_SIZE = 50  # максимум чатов на одной странице (лимит Telegram ~100 кнопок)

def kb_chats(chats: list, page: int = 0) -> InlineKeyboardMarkup:
    total      = len(chats)
    start      = page * CHATS_PAGE_SIZE
    end        = start + CHATS_PAGE_SIZE
    page_chats = chats[start:end]
    rows = [
        [InlineKeyboardButton(
            text=f"❌  {chat_entry_label(c)}",
            callback_data=f"del_chat:{chat_entry_key(c)}"
        )]
        for c in page_chats
    ]
    # Навигация по страницам
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"chats_page:{page-1}"))
    if end < total:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"chats_page:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([
        InlineKeyboardButton(text="➕ Добавить чат",    callback_data="add_chat"),
        InlineKeyboardButton(text="📁 Из папки",        callback_data="add_from_folder"),
    ])
    rows.append([InlineKeyboardButton(text="◀️ Назад",  callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_keywords(keywords: list) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"❌  {k}", callback_data=f"del_kw:{k}")]
        for k in keywords
    ]
    rows.append([InlineKeyboardButton(text="➕ Добавить слово", callback_data="add_kw")])
    rows.append([InlineKeyboardButton(text="◀️ Назад",          callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_ignored(ignored: list) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"❌  {u}", callback_data=f"del_ignored:{u}")]
        for u in ignored
    ]
    rows.append([InlineKeyboardButton(text="➕ Добавить в игнор", callback_data="add_ignored")])
    rows.append([InlineKeyboardButton(text="◀️ Назад",            callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_cancel_auth() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_auth")],
    ])


def kb_cancel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_main")],
    ])


def kb_confirm_clear() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, удалить всё", callback_data="do_clear"),
            InlineKeyboardButton(text="❌ Отмена",          callback_data="back_main"),
        ]
    ])


def kb_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_main")],
    ])


def kb_folder_select(folders: list[dict]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"📁 {f['title']}", callback_data=f"select_folder:{f['id']}")]
        for f in folders
    ]
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="menu_chats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_topic_select(topics: list[dict], chat_id_str: str) -> InlineKeyboardMarkup:
    rows = []
    for t in topics[:40]:
        cb = f"select_topic:{chat_id_str}:{t['id']}"
        rows.append([InlineKeyboardButton(text=f"💬 {t['title']}", callback_data=cb)])
    rows.append([InlineKeyboardButton(text="🌐 Все топики", callback_data=f"select_topic:{chat_id_str}:all")])
    rows.append([InlineKeyboardButton(text="❌ Отмена",     callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_users(allowed: list[int]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"❌ {uid}", callback_data=f"del_user:{uid}")]
        for uid in allowed
    ]
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ══════════════════════════════════════════════════════════════════════════════
#  Тексты
# ══════════════════════════════════════════════════════════════════════════════

def text_main(active: bool, name: str, dedup: bool = True, admin: bool = False) -> str:
    p_status = "🟢 <b>Активен</b>"   if active else "🔴 <b>Остановлен</b>"
    d_status = "ВКЛ 👤" if dedup else "ВЫКЛ 👥"
    role     = " <i>(админ)</i>" if admin else ""
    return (
        f"👋 Привет, {hbold(name)}{role}!\n\n"
        f"🤖 <b>Парсер:</b> {p_status}\n"
        f"👤 <b>Уникальные авторы:</b> {d_status}\n\n"
        "Выбери раздел:"
    )


def text_not_authorized(name: str) -> str:
    return (
        f"👋 Привет, {hbold(name)}!\n\n"
        "⚠️ <b>Аккаунт Telegram не авторизован.</b>\n\n"
        "Юзербот не может парсить чаты без авторизации.\n"
        "Нажми кнопку ниже, чтобы войти в аккаунт:"
    )


def text_no_access() -> str:
    return (
        "⛔ <b>Нет доступа.</b>\n\n"
        "Обратись к администратору для получения доступа к боту."
    )


def text_chats(chats: list, page: int = 0) -> str:
    total = len(chats)
    if total == 0:
        return f"💬 {hbold('Отслеживаемые чаты')} (0):\n\n{hitalic('Список пуст')}"
    start      = page * CHATS_PAGE_SIZE
    end        = min(start + CHATS_PAGE_SIZE, total)
    page_chats = chats[start:end]
    body       = "\n".join(f"  • {hcode(chat_entry_label(c))}" for c in page_chats)
    pages_info = f" | стр. {page+1}/{(total-1)//CHATS_PAGE_SIZE+1}" if total > CHATS_PAGE_SIZE else ""
    tip        = "\n\n👆 Нажми на чат, чтобы <b>удалить</b> его."
    return f"💬 {hbold('Отслеживаемые чаты')} ({total}{pages_info}):\n\n{body}{tip}"


def text_keywords(keywords: list) -> str:
    body = "\n".join(f"  • {hcode(k)}" for k in keywords) if keywords else hitalic("Список пуст")
    tip  = "\n\n👆 Нажми на слово, чтобы <b>удалить</b> его." if keywords else ""
    return f"🔑 {hbold('Ключевые слова')} ({len(keywords)}):\n\n{body}{tip}"


def text_ignored(ignored: list) -> str:
    body = "\n".join(f"  • {hcode(u)}" for u in ignored) if ignored else hitalic("Список пуст")
    tip  = "\n\n👆 Нажми на пользователя, чтобы <b>удалить</b> его из игнора." if ignored else ""
    return (
        f"🚫 {hbold('Игнор-лист')} ({len(ignored)}):\n\n{body}{tip}\n\n"
        f"{hitalic('Сообщения от этих пользователей не будут вызывать уведомления.')}"
    )


def text_status(user_id: int) -> str:
    data     = load_data(user_id)
    chats    = data.get("chats", [])
    keywords = data.get("keywords", [])
    ignored  = data.get("ignored_users", [])
    active   = data.get("active", True)
    authed   = is_authorized(user_id)
    dedup    = data.get("dedup", True)
    p_status = "🟢 Активен"    if active else "🔴 Остановлен"
    a_status = "✅ Авторизован" if authed  else "❌ Не авторизован"
    d_status = "ВКЛ 👤"        if dedup   else "ВЫКЛ 👥"
    ch_str   = "\n".join(f"  • {hcode(chat_entry_label(c))}" for c in chats) or hitalic("пусто")
    kw_str   = "\n".join(f"  • {hcode(k)}" for k in keywords) or hitalic("пусто")
    ign_str  = "\n".join(f"  • {hcode(u)}" for u in ignored) or hitalic("пусто")
    running  = "✅ Запущен" if user_id in _shared.userbot_clients else "❌ Не запущен"
    return (
        f"📊 {hbold('Текущее состояние')}\n\n"
        f"👤 <b>Аккаунт:</b> {a_status}\n"
        f"⚡ <b>Парсер:</b> {p_status}\n"
        f"🔄 <b>Процесс:</b> {running}\n"
        f"👤 <b>Уникальные авторы:</b> {d_status}\n\n"
        f"💬 {hbold('Чаты')} ({len(chats)}):\n{ch_str}\n\n"
        f"🔑 {hbold('Ключевые слова')} ({len(keywords)}):\n{kw_str}\n\n"
        f"🚫 {hbold('Игнор-лист')} ({len(ignored)}):\n{ign_str}"
    )


def text_users(allowed: list[int]) -> str:
    if not allowed:
        return f"👥 {hbold('Пользователи')}\n\n{hitalic('Список пуст')}\n\nИспользуй /add <id> для добавления."
    body = "\n".join(f"  • <code>{uid}</code>" for uid in allowed)
    return (
        f"👥 {hbold('Допущенные пользователи')} ({len(allowed)}):\n\n{body}\n\n"
        "👆 Нажми на ID, чтобы <b>удалить</b> пользователя.\n"
        "Используй /add &lt;id&gt; для добавления новых."
    )


# ══════════════════════════════════════════════════════════════════════════════
#  /start
# ══════════════════════════════════════════════════════════════════════════════

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    uid = message.from_user.id

    if not check_access(uid):
        await message.answer(text_no_access())
        return

    await state.clear()
    admin = is_admin(uid)

    if not is_authorized(uid):
        await message.answer(
            text_not_authorized(message.from_user.first_name),
            reply_markup=kb_start_auth(),
        )
        return

    data = load_data(uid)
    await message.answer(
        text_main(data.get("active", True), message.from_user.first_name, data.get("dedup", True), admin),
        reply_markup=kb_main(data.get("active", True), data.get("dedup", True), admin),
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Команды администратора: /add, /remove
# ══════════════════════════════════════════════════════════════════════════════

@router.message(Command("add"))
async def cmd_add(message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        await message.answer("⛔ Только администраторы могут добавлять пользователей.")
        return

    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        await message.answer("Использование: /add <telegram_id>\nПример: /add 123456789")
        return

    target_id = int(parts[1])
    if target_id in cfg.admins:
        await message.answer(f"ℹ️ Пользователь <code>{target_id}</code> уже является администратором.")
        return

    added = add_user(target_id)
    if added:
        await message.answer(f"✅ Пользователь <code>{target_id}</code> добавлен.")
        # Уведомляем пользователя
        try:
            await bot.send_message(
                target_id,
                "✅ <b>Тебе выдан доступ к парсеру!</b>\n\nНапиши /start чтобы начать."
            )
        except Exception:
            await message.answer(f"⚠️ Не удалось отправить уведомление пользователю {target_id} (он ещё не писал боту).")
    else:
        await message.answer(f"ℹ️ Пользователь <code>{target_id}</code> уже в списке.")


@router.message(Command("remove"))
async def cmd_remove(message: Message):
    uid = message.from_user.id
    if not is_admin(uid):
        await message.answer("⛔ Только администраторы могут удалять пользователей.")
        return

    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        await message.answer("Использование: /remove <telegram_id>\nПример: /remove 123456789")
        return

    target_id = int(parts[1])
    if target_id in cfg.admins:
        await message.answer(f"⛔ Нельзя удалить администратора.")
        return

    removed = remove_user(target_id)

    # Останавливаем юзербот если запущен
    if target_id in _shared.userbot_clients:
        await stop_userbot_for(target_id)

    if removed:
        await message.answer(f"✅ Пользователь <code>{target_id}</code> удалён.")
        try:
            await bot.send_message(target_id, "❌ Твой доступ к парсеру был отозван.")
        except Exception:
            pass
    else:
        await message.answer(f"ℹ️ Пользователь <code>{target_id}</code> не найден в списке.")


@router.message(Command("users"))
async def cmd_users(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Только для администраторов.")
        return
    allowed = get_allowed()
    await message.answer(text_users(allowed), reply_markup=kb_users(allowed))


# ══════════════════════════════════════════════════════════════════════════════
#  Управление пользователями через инлайн-меню (для админов)
# ══════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu_users")
async def cb_menu_users(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Только для администраторов.", show_alert=True); return
    await state.clear()
    allowed = get_allowed()
    await call.message.edit_text(text_users(allowed), reply_markup=kb_users(allowed))
    await call.answer()


@router.callback_query(F.data.startswith("del_user:"))
async def cb_del_user(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Только для администраторов.", show_alert=True); return

    target_id = int(call.data.split(":", 1)[1])
    if target_id in cfg.admins:
        await call.answer("⛔ Нельзя удалить администратора.", show_alert=True); return

    remove_user(target_id)

    if target_id in _shared.userbot_clients:
        await stop_userbot_for(target_id)

    try:
        await bot.send_message(target_id, "❌ Твой доступ к парсеру был отозван.")
    except Exception:
        pass

    allowed = get_allowed()
    await call.message.edit_text(text_users(allowed), reply_markup=kb_users(allowed))
    await call.answer(f"🗑 Пользователь {target_id} удалён")


# ══════════════════════════════════════════════════════════════════════════════
#  Авторизация через бота
# ══════════════════════════════════════════════════════════════════════════════

async def deny(obj):
    if isinstance(obj, CallbackQuery):
        await obj.answer("⛔ Нет доступа.", show_alert=True)
    else:
        await obj.answer("⛔ Нет доступа.")


@router.callback_query(F.data.in_({"start_auth", "reauth"}))
async def cb_start_auth(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    if call.data == "reauth":
        session_file = Path(f"{session_name_for(uid)}.session")
        if session_file.exists():
            session_file.unlink()
        await stop_userbot_for(uid)

    await state.set_state(Auth.waiting_phone)
    await call.message.edit_text(
        "📱 <b>Шаг 1 из 2 — Номер телефона</b>\n\n"
        "Введи номер телефона аккаунта Telegram, "
        "от имени которого будет работать парсер.\n\n"
        f"Формат: {hcode('+79001234567')}",
        reply_markup=kb_cancel_auth(),
    )
    await call.answer()


@router.message(Auth.waiting_phone)
async def got_phone(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await deny(message); return

    phone = (message.text or "").strip()
    if not phone.startswith("+") or not phone[1:].isdigit():
        await message.answer(
            f"⚠️ Неверный формат. Введи номер с кодом страны:\n{hcode('+79001234567')}",
            reply_markup=kb_cancel_auth(),
        )
        return

    wait_msg = await message.answer("⏳ Отправляю код подтверждения…")

    try:
        client = TelegramClient(session_name_for(uid), cfg.api_id, cfg.api_hash)
        await client.connect()
        result = await client.send_code_request(phone)
        await state.update_data(phone=phone, phone_code_hash=result.phone_code_hash)
        _auth_clients[uid] = client

        await wait_msg.delete()
        await state.set_state(Auth.waiting_code)
        await message.answer(
            "📩 <b>Шаг 2 из 2 — Код из Telegram</b>\n\n"
            f"Код отправлен на номер {hcode(phone)}.\n"
            f"Введи его без пробелов: {hcode('12345')}",
            reply_markup=kb_cancel_auth(),
        )

    except FloodWaitError as e:
        await wait_msg.delete()
        await message.answer(
            f"⏳ Слишком много попыток. Подожди <b>{e.seconds} сек.</b> и попробуй снова.",
            reply_markup=kb_cancel_auth(),
        )
    except Exception as e:
        await wait_msg.delete()
        log.error("Ошибка при отправке кода user_id=%s: %s", uid, e)
        await message.answer(
            f"❌ Ошибка: {hcode(str(e))}\n\nПроверь номер и попробуй снова.",
            reply_markup=kb_cancel_auth(),
        )


@router.message(Auth.waiting_code)
async def got_code(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await deny(message); return

    code   = (message.text or "").strip().replace(" ", "")
    data   = await state.get_data()
    phone           = data["phone"]
    phone_code_hash = data["phone_code_hash"]
    client = _auth_clients.get(uid)

    if not client:
        await message.answer("❌ Сессия истекла. Начни авторизацию заново.", reply_markup=kb_start_auth())
        await state.clear()
        return

    try:
        await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
        await _finish_auth(message, state, client, uid)

    except PhoneCodeInvalidError:
        await message.answer("❌ <b>Неверный код.</b> Проверь и попробуй ещё раз.", reply_markup=kb_cancel_auth())
    except PhoneCodeExpiredError:
        await message.answer("❌ <b>Код истёк.</b> Нажми «Авторизоваться» чтобы запросить новый.", reply_markup=kb_start_auth())
        await state.clear()
    except SessionPasswordNeededError:
        await state.set_state(Auth.waiting_2fa)
        await message.answer(
            "🔐 <b>Двухфакторная аутентификация</b>\n\nВведи облачный пароль:",
            reply_markup=kb_cancel_auth(),
        )
    except Exception as e:
        log.error("Ошибка входа по коду user_id=%s: %s", uid, e)
        await message.answer(f"❌ Ошибка: {hcode(str(e))}", reply_markup=kb_cancel_auth())


@router.message(Auth.waiting_2fa)
async def got_2fa(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await deny(message); return

    password = (message.text or "").strip()
    client   = _auth_clients.get(uid)

    if not client:
        await message.answer("❌ Сессия истекла. Начни авторизацию заново.", reply_markup=kb_start_auth())
        await state.clear()
        return

    try:
        await client.sign_in(password=password)
        await _finish_auth(message, state, client, uid)

    except PasswordHashInvalidError:
        await message.answer("❌ <b>Неверный пароль.</b> Попробуй ещё раз:", reply_markup=kb_cancel_auth())
    except Exception as e:
        log.error("Ошибка 2FA user_id=%s: %s", uid, e)
        await message.answer(f"❌ Ошибка: {hcode(str(e))}", reply_markup=kb_cancel_auth())


async def _finish_auth(message: Message, state: FSMContext, client: TelegramClient, uid: int):
    me = await client.get_me()
    _auth_clients.pop(uid, None)
    await state.clear()

    # Запускаем юзербот для этого пользователя
    if _shared.aiogram_bot is not None:
        await start_userbot_for(uid)
    elif _shared.notifier is not None:
        await start_userbot_for(uid, _shared.notifier)

    data = load_data(uid)
    admin = is_admin(uid)
    name_display = f"@{me.username}" if me.username else f"{me.first_name}"
    await message.answer(
        f"✅ <b>Авторизация успешна!</b>\n\n"
        f"👤 Аккаунт: {hbold(name_display)}\n\n"
        "Юзербот запущен и слушает чаты.",
        reply_markup=kb_main(data.get("active", True), data.get("dedup", True), admin),
    )
    log.info("Авторизован user_id=%s как @%s", uid, me.username)


@router.callback_query(F.data == "cancel_auth")
async def cb_cancel_auth(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    client = _auth_clients.pop(uid, None)
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass

    await state.clear()
    admin = is_admin(uid)

    if is_authorized(uid):
        data = load_data(uid)
        await call.message.edit_text(
            text_main(data.get("active", True), call.from_user.first_name, data.get("dedup", True), admin),
            reply_markup=kb_main(data.get("active", True), data.get("dedup", True), admin),
        )
    else:
        await call.message.edit_text(text_not_authorized(call.from_user.first_name), reply_markup=kb_start_auth())
    await call.answer()


# ══════════════════════════════════════════════════════════════════════════════
#  Навигация
# ══════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "back_main")
async def cb_back_main(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.clear()
    data  = load_data(uid)
    admin = is_admin(uid)
    await call.message.edit_text(
        text_main(data.get("active", True), call.from_user.first_name, data.get("dedup", True), admin),
        reply_markup=kb_main(data.get("active", True), data.get("dedup", True), admin),
    )
    await call.answer()


@router.callback_query(F.data == "status")
async def cb_status(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.clear()
    await call.message.edit_text(text_status(uid), reply_markup=kb_back())
    await call.answer()


@router.callback_query(F.data.in_({"toggle_on", "toggle_off"}))
async def cb_toggle(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    data = load_data(uid)
    data["active"] = (call.data == "toggle_on")
    save_data(uid, data)
    await state.clear()
    admin = is_admin(uid)
    flag  = data["active"]
    await call.message.edit_text(
        text_main(flag, call.from_user.first_name, data.get("dedup", True), admin),
        reply_markup=kb_main(flag, data.get("dedup", True), admin),
    )
    await call.answer("🟢 Парсер включён" if flag else "🔴 Парсер остановлен")


@router.callback_query(F.data.in_({"dedup_on", "dedup_off"}))
async def cb_dedup(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    data = load_data(uid)
    data["dedup"] = (call.data == "dedup_on")
    save_data(uid, data)
    await state.clear()
    admin = is_admin(uid)
    flag  = data["active"]
    dedup = data["dedup"]
    await call.message.edit_text(
        text_main(flag, call.from_user.first_name, dedup, admin),
        reply_markup=kb_main(flag, dedup, admin),
    )
    status = "включён" if dedup else "выключен"
    await call.answer(f"👤 Режим уникальных авторов {status}")


# ══════════════════════════════════════════════════════════════════════════════
#  Чаты
# ══════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu_chats")
async def cb_menu_chats(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.clear()
    chats = load_data(uid).get("chats", [])
    await call.message.edit_text(text_chats(chats), reply_markup=kb_chats(chats, page=0))
    await call.answer()


@router.callback_query(F.data.startswith("chats_page:"))
async def cb_chats_page(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    page  = int(call.data.split(":")[1])
    chats = load_data(uid).get("chats", [])
    await call.message.edit_text(text_chats(chats), reply_markup=kb_chats(chats, page=page))
    await call.answer()


@router.callback_query(F.data == "add_chat")
async def cb_add_chat(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.set_state(Form.waiting_chat)
    await call.message.edit_text(
        "💬 <b>Добавление чата</b>\n\n"
        "Отправь <b>@username</b> или <b>числовой ID</b> чата/канала.\n\n"
        "Примеры:\n"
        f"  {hcode('@mychannel')}\n"
        f"  {hcode('-1001234567890')}\n\n"
        f"{hitalic('Авторизованный аккаунт должен состоять в этом чате!')}",
        reply_markup=kb_cancel(),
    )
    await call.answer()


@router.message(Form.waiting_chat)
async def got_chat(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await deny(message); return

    chat_val = normalize_chat(message.text or "")
    if not chat_val:
        await message.answer("⚠️ Некорректный ввод.", reply_markup=kb_cancel())
        return

    data     = load_data(uid)
    wait_msg = await message.answer("🔍 Проверяю чат…")
    client   = None
    _owned   = False
    try:
        ub = _shared.userbot_clients.get(uid)
        client = ub if (ub and ub.is_connected()) else None
        if client is None:
            client = TelegramClient(f"bot_helper_{uid}", cfg.api_id, cfg.api_hash)
            await client.connect()
            _owned = True

        try:
            entity_id = int(chat_val)
        except ValueError:
            entity_id = chat_val

        entity       = await client.get_entity(entity_id)
        chat_id_norm = str(entity.id)
        chat_title   = getattr(entity, "title", None) or getattr(entity, "username", chat_val)
        is_forum     = getattr(entity, "forum", False)

        if _owned:
            await client.disconnect()
        await wait_msg.delete()

    except Exception as exc:
        if client and _owned:
            try: await client.disconnect()
            except Exception: pass
        await wait_msg.delete()
        log.warning("Не удалось получить данные чата %s user_id=%s: %s", chat_val, uid, exc)
        chat_id_norm = chat_val
        chat_title   = chat_val
        is_forum     = False

    existing_ids = [str(c.get("id", "") if isinstance(c, dict) else c) for c in data["chats"]]

    if chat_id_norm in existing_ids and not is_forum:
        await message.answer(f"⚠️ Чат {hcode(chat_title)} уже есть в списке.", reply_markup=kb_cancel())
        await state.clear()
        return

    if is_forum:
        await state.update_data(pending_chat_id=chat_id_norm, pending_chat_title=chat_title, pending_chat_val=chat_val)
        await state.set_state(Form.waiting_topic)
        topics = await _fetch_forum_topics(uid, chat_val, chat_id_norm)
        if not topics:
            await message.answer(f"⚠️ Не удалось загрузить топики форума {hbold(chat_title)}.\nБудет добавлен весь форум.")
            await _save_chat_entry(message, state, uid, data, chat_id_norm, chat_title, None, None)
            return
        await message.answer(
            f"📋 <b>Форум:</b> {hbold(chat_title)}\nВыбери топик для отслеживания:",
            reply_markup=kb_topic_select(topics, chat_id_norm),
        )
    else:
        await _save_chat_entry(message, state, uid, data, chat_id_norm, chat_title, None, None)


async def _fetch_forum_topics(user_id: int, chat_val: str, chat_id_str: str) -> list[dict]:
    client = None
    _owned = False
    try:
        ub = _shared.userbot_clients.get(user_id)
        client = ub if (ub and ub.is_connected()) else None
        if client is None:
            client = TelegramClient(f"bot_helper_{user_id}", cfg.api_id, cfg.api_hash)
            await client.connect()
            _owned = True

        try:
            entity_id = int(chat_val)
        except ValueError:
            entity_id = chat_val

        result = await client(GetForumTopicsRequest(channel=entity_id, offset_date=0, offset_id=0, offset_topic=0, limit=100))
        topics = [{"id": t.id, "title": t.title} for t in result.topics]

        if _owned:
            await client.disconnect()
        return topics

    except Exception as exc:
        log.warning("Не удалось получить топики %s user_id=%s: %s", chat_val, user_id, exc)
        if client and _owned:
            try: await client.disconnect()
            except Exception: pass
        return []


async def _save_chat_entry(message, state, user_id, data, chat_id, chat_title, topic_id, topic_name):
    entry = {"id": chat_id, "title": chat_title, "topic_id": topic_id, "topic_name": topic_name}
    data["chats"].append(entry)
    save_data(user_id, data)
    await state.clear()
    await message.answer(
        f"✅ {hcode(chat_entry_label(entry))} добавлен!\n\n" + text_chats(data["chats"], max(0,(len(data["chats"])-1)//CHATS_PAGE_SIZE)),
        reply_markup=kb_chats(data["chats"], max(0,(len(data["chats"])-1)//CHATS_PAGE_SIZE)),
    )


@router.callback_query(F.data.startswith("select_topic:"))
async def cb_select_topic(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    parts = call.data.split(":", 2)
    if len(parts) != 3:
        await call.answer("⚠️ Ошибка данных", show_alert=True); return

    _, chat_id_str, topic_raw = parts
    fsm_data   = await state.get_data()
    chat_title = fsm_data.get("pending_chat_title", chat_id_str)
    chat_val   = fsm_data.get("pending_chat_val", chat_id_str)
    data       = load_data(uid)

    if topic_raw == "all":
        topic_id, topic_name = None, None
    else:
        topic_id = int(topic_raw)
        topics   = await _fetch_forum_topics(uid, chat_val, chat_id_str)
        topic_name = next((t["title"] for t in topics if t["id"] == topic_id), f"#{topic_id}")

    for c in data["chats"]:
        if isinstance(c, dict) and str(c.get("id")) == chat_id_str and c.get("topic_id") == topic_id:
            await call.message.edit_text(f"⚠️ {hcode(chat_entry_label(c))} уже есть в списке.", reply_markup=kb_cancel())
            await call.answer()
            await state.clear()
            return

    await _save_chat_entry(call.message, state, uid, data, chat_id_str, chat_title, topic_id, topic_name)
    await call.answer()


@router.callback_query(F.data.startswith("del_chat:"))
async def cb_del_chat(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    key  = call.data.split(":", 1)[1]
    data = load_data(uid)
    before = len(data["chats"])
    data["chats"] = [c for c in data["chats"] if chat_entry_key(c) != key]
    save_data(uid, data)
    await state.clear()
    await call.message.edit_text(text_chats(data["chats"], 0), reply_markup=kb_chats(data["chats"], 0))
    await call.answer(f"🗑 Удалено записей: {before - len(data['chats'])}")


# ══════════════════════════════════════════════════════════════════════════════
#  Добавление чатов из папки
# ══════════════════════════════════════════════════════════════════════════════

async def _get_userbot_client(user_id: int):
    """Возвращает подключённый клиент юзербота или None."""
    ub = _shared.userbot_clients.get(user_id)
    return ub if (ub and ub.is_connected()) else None


async def _fetch_folders(user_id: int) -> list[dict]:
    """Возвращает список пользовательских папок [{id, title}]."""
    client = await _get_userbot_client(user_id)
    if client is None:
        return []
    try:
        result = await client(GetDialogFiltersRequest())
        folders = []
        for f in result.filters:
            # Пропускаем встроенные фильтры (DialogFilterDefault / DialogFilterChatlist без id)
            fid = getattr(f, "id", None)
            title = getattr(f, "title", None)
            if fid is None or title is None:
                continue
            folders.append({"id": fid, "title": title})
        return folders
    except Exception as exc:
        log.warning("Не удалось получить папки user_id=%s: %s", user_id, exc)
        return []


async def _fetch_folder_chats(user_id: int, folder_id: int) -> list[dict]:
    """
    Возвращает список чатов из папки в виде:
    [{"id": str, "title": str}, ...]
    Форумы добавляются целиком (topic_id=None).
    """
    client = await _get_userbot_client(user_id)
    if client is None:
        return []
    try:
        result = await client(GetDialogFiltersRequest())
        target = None
        for f in result.filters:
            if getattr(f, "id", None) == folder_id:
                target = f
                break
        if target is None:
            return []

        include_peers = getattr(target, "include_peers", [])

        # ИСПРАВЛЕНИЕ #6: параллельный get_entity вместо последовательного
        # батчами по 25 чтобы не получить FloodWait
        async def resolve_peer(peer):
            try:
                entity = await client.get_entity(peer)
                cid    = str(entity.id)
                title  = getattr(entity, "title", None) or getattr(entity, "username", cid)
                return {"id": cid, "title": title}
            except Exception as e:
                log.warning("Не удалось резолвить peer в папке: %s", e)
                return None

        chats   = []
        batch   = 25
        for i in range(0, len(include_peers), batch):
            chunk   = include_peers[i:i + batch]
            results = await asyncio.gather(*[resolve_peer(p) for p in chunk])
            chats  += [r for r in results if r is not None]
            if i + batch < len(include_peers):
                await asyncio.sleep(0.5)  # небольшая пауза между батчами

        return chats
    except Exception as exc:
        log.warning("Не удалось получить чаты папки %s user_id=%s: %s", folder_id, user_id, exc)
        return []


@router.callback_query(F.data == "add_from_folder")
async def cb_add_from_folder(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    if not is_authorized(uid):
        await call.answer("⚠️ Сначала авторизуйся.", show_alert=True); return

    client = await _get_userbot_client(uid)
    if client is None:
        await call.answer("⚠️ Юзербот не запущен.", show_alert=True); return

    await call.answer()
    wait_msg = await call.message.edit_text("📁 Загружаю список папок…")

    folders = await _fetch_folders(uid)
    if not folders:
        await wait_msg.edit_text(
            "⚠️ Папки не найдены или не удалось получить список.\n\n"
            "Убедись что в Telegram созданы пользовательские папки.",
            reply_markup=kb_chats(load_data(uid).get("chats", []), 0),
        )
        return

    await wait_msg.edit_text(
        f"📁 <b>Выбери папку</b> ({len(folders)}):\n\n"
        f"{hitalic('Все чаты из папки будут добавлены в список отслеживания.')}",
        reply_markup=kb_folder_select(folders),
    )


@router.callback_query(F.data.startswith("select_folder:"))
async def cb_select_folder(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    await call.answer()
    folder_id = int(call.data.split(":", 1)[1])

    wait_msg = await call.message.edit_text("⏳ Загружаю чаты из папки…")

    folder_chats = await _fetch_folder_chats(uid, folder_id)
    if not folder_chats:
        await wait_msg.edit_text(
            "⚠️ Не удалось получить чаты из папки или папка пуста.",
            reply_markup=kb_chats(load_data(uid).get("chats", []), 0),
        )
        return

    data = load_data(uid)
    existing_ids = {str(c.get("id", "") if isinstance(c, dict) else c) for c in data["chats"]}

    added   = []
    skipped = []
    for chat in folder_chats:
        if chat["id"] in existing_ids:
            skipped.append(chat["title"])
            continue
        entry = {"id": chat["id"], "title": chat["title"], "topic_id": None, "topic_name": None}
        data["chats"].append(entry)
        existing_ids.add(chat["id"])
        added.append(chat["title"])

    save_data(uid, data)

    lines = []
    if added:
        lines.append(f"✅ <b>Добавлено ({len(added)}):</b>")
        lines += [f"  • {hcode(t)}" for t in added]
    if skipped:
        lines.append(f"\n⏭ <b>Уже были в списке ({len(skipped)}):</b>")
        lines += [f"  • {hcode(t)}" for t in skipped]

    summary = "\n".join(lines)
    await wait_msg.edit_text(
        f"📁 <b>Импорт из папки завершён</b>\n\n{summary}",
        reply_markup=kb_chats(data["chats"], 0),
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Ключевые слова
# ══════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu_keywords")
async def cb_menu_keywords(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.clear()
    keywords = load_data(uid).get("keywords", [])
    await call.message.edit_text(text_keywords(keywords), reply_markup=kb_keywords(keywords))
    await call.answer()


@router.callback_query(F.data == "add_kw")
async def cb_add_kw(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.set_state(Form.waiting_keyword)
    await call.message.edit_text(
        "🔑 <b>Добавление ключевого слова</b>\n\nОтправь слово или фразу.\nПоиск без учёта регистра.",
        reply_markup=kb_cancel(),
    )
    await call.answer()


@router.message(Form.waiting_keyword)
async def got_keyword(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await deny(message); return
    kw = (message.text or "").strip().lower()
    if not kw:
        await message.answer("⚠️ Пустой ввод.", reply_markup=kb_cancel())
        return
    data = load_data(uid)
    if kw in [k.lower() for k in data["keywords"]]:
        await message.answer(f"⚠️ Слово {hcode(kw)} уже есть в списке.", reply_markup=kb_cancel())
        return
    data["keywords"].append(kw)
    save_data(uid, data)
    await state.clear()
    await message.answer(f"✅ Слово {hcode(kw)} добавлено!\n\n" + text_keywords(data["keywords"]), reply_markup=kb_keywords(data["keywords"]))


@router.callback_query(F.data.startswith("del_kw:"))
async def cb_del_kw(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    kw   = call.data.split(":", 1)[1]
    data = load_data(uid)
    data["keywords"] = [k for k in data["keywords"] if k != kw]
    save_data(uid, data)
    await state.clear()
    await call.message.edit_text(text_keywords(data["keywords"]), reply_markup=kb_keywords(data["keywords"]))
    await call.answer(f"🗑 «{kw}» удалено")


# ══════════════════════════════════════════════════════════════════════════════
#  Игнор-лист
# ══════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "menu_ignored")
async def cb_menu_ignored(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.clear()
    ignored = load_data(uid).get("ignored_users", [])
    await call.message.edit_text(text_ignored(ignored), reply_markup=kb_ignored(ignored))
    await call.answer()


@router.callback_query(F.data == "add_ignored")
async def cb_add_ignored(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.set_state(Form.waiting_ignored_user)
    await call.message.edit_text(
        "🚫 <b>Добавление в игнор-лист</b>\n\n"
        "Отправь <b>@username</b> или числовой <b>ID</b> пользователя.\n\n"
        "Примеры:\n"
        f"  {hcode('@username')}\n"
        f"  {hcode('123456789')}\n\n"
        f"{hitalic('Сообщения от этого пользователя перестанут вызывать уведомления.')}",
        reply_markup=kb_cancel(),
    )
    await call.answer()


@router.message(Form.waiting_ignored_user)
async def got_ignored_user(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await deny(message); return

    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ Пустой ввод.", reply_markup=kb_cancel())
        return

    # Нормализуем: числовой ID оставляем как есть, username — с @
    try:
        entry = str(int(raw))          # числовой ID
    except ValueError:
        entry = ("" if raw.startswith("@") else "@") + raw.lstrip("@").lower()

    data = load_data(uid)
    ignored = data.setdefault("ignored_users", [])
    normalized_existing = [str(e).lower().lstrip("@") for e in ignored]
    if entry.lower().lstrip("@") in normalized_existing:
        await message.answer(f"⚠️ {hcode(entry)} уже в игнор-листе.", reply_markup=kb_cancel())
        return

    ignored.append(entry)
    save_data(uid, data)
    await state.clear()
    await message.answer(
        f"✅ {hcode(entry)} добавлен в игнор-лист!\n\n" + text_ignored(ignored),
        reply_markup=kb_ignored(ignored),
    )


@router.callback_query(F.data.startswith("del_ignored:"))
async def cb_del_ignored(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return

    entry = call.data.split(":", 1)[1]
    data  = load_data(uid)
    before = len(data.get("ignored_users", []))
    data["ignored_users"] = [u for u in data.get("ignored_users", []) if str(u) != entry]
    save_data(uid, data)
    await state.clear()
    ignored = data["ignored_users"]
    await call.message.edit_text(text_ignored(ignored), reply_markup=kb_ignored(ignored))
    await call.answer(f"✅ {entry} удалён из игнора" if len(ignored) < before else "⚠️ Не найдено")


# ══════════════════════════════════════════════════════════════════════════════
#  Очистка
# ══════════════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "confirm_clear")
async def cb_confirm_clear(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    await state.clear()
    await call.message.edit_text(
        "🧹 <b>Подтверди очистку</b>\n\nБудут удалены <b>все</b> чаты и ключевые слова.",
        reply_markup=kb_confirm_clear(),
    )
    await call.answer()


@router.callback_query(F.data == "do_clear")
async def cb_do_clear(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    if not check_access(uid):
        await deny(call); return
    data = load_data(uid)
    data["chats"]    = []
    data["keywords"] = []
    save_data(uid, data)
    await state.clear()
    admin = is_admin(uid)
    await call.message.edit_text(
        "✅ <b>Готово!</b> Все настройки очищены.\n\n"
        + text_main(data.get("active", True), call.from_user.first_name, data.get("dedup", True), admin),
        reply_markup=kb_main(data.get("active", True), data.get("dedup", True), admin),
    )
    await call.answer("🧹 Очищено!")


# ══════════════════════════════════════════════════════════════════════════════
#  Fallback
# ══════════════════════════════════════════════════════════════════════════════

@router.message()
async def fallback(message: Message, state: FSMContext):
    uid = message.from_user.id
    if not check_access(uid):
        await message.answer(text_no_access())
        return
    if await state.get_state() is not None:
        return
    admin = is_admin(uid)
    data  = load_data(uid)
    if not is_authorized(uid):
        await message.answer(text_not_authorized(message.from_user.first_name), reply_markup=kb_start_auth())
        return
    await message.answer("Используй меню 👇", reply_markup=kb_main(data.get("active", True), data.get("dedup", True), admin))


# ══════════════════════════════════════════════════════════════════════════════
#  Запуск
# ══════════════════════════════════════════════════════════════════════════════

async def main():
    log.info("Бот запущен…")

    from userbot import main as userbot_main
    await asyncio.gather(
        userbot_main(aiogram_bot=bot),
        dp.start_polling(bot),
    )


if __name__ == "__main__":
    asyncio.run(main())
