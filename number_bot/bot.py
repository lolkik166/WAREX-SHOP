import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

# aiogram's recursive RichTextUnion currently puts Pydantic's FailFast metadata
# inside an Annotated union. Python requires that metadata to be hashable while
# building the union, so provide a value-based hash when the installed Pydantic
# version leaves this dataclass unhashable.
try:
    from pydantic import FailFast

    if FailFast.__hash__ is None:
        FailFast.__hash__ = lambda self: hash((type(self), self.fail_fast))
except ImportError:
    pass

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                           Message, ReplyKeyboardMarkup, WebAppInfo)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

from catalog_data import APPS, COUNTRIES, COUNTRY_MAP as CMAP, flag

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
logger = logging.getLogger(__name__)
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PAY_DETAILS = os.getenv("PAY_DETAILS", "Телефон для перевода: +7 XXX XXX-XX-XX")
DEFAULT_PRICE = int(os.getenv("DEFAULT_PRICE", "50"))
RENT_PRICE_PER_DAY = int(os.getenv("RENT_PRICE_PER_DAY", "60"))
MIN_TOPUP_RUB = 50
NUMBER_LIFETIME_SECONDS = 20 * 60
CHANNEL = os.getenv("CHANNEL", "")  # например @mychannel
CHANNEL_URL = os.getenv("CHANNEL_URL", "")  # https://t.me/mychannel
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "warexshop_bot").strip().lstrip("@")
if WEBAPP_URL and not WEBAPP_URL.startswith("https://"):
    raise RuntimeError("WEBAPP_URL должен быть публичной HTTPS-ссылкой Mini App")

SUPPORT_USERNAME = "Warex_Shop"  # юзернейм поддержки без @

# ОФЕРТА: поменяй name (название кнопки) и url (ссылка на документ)
OFFER_BUTTONS = [
    {"name": "Пользовательское соглашение", "url": "https://telegra.ph/"},
    {"name": "Политика конфиденциальности", "url": "https://telegra.ph/"},
]
OFFER_TEXT = "Перед началом работы ознакомься с документами ниже и нажми «Я прочитал и согласен»."

# Свои цены для отдельных приложений: {"Telegram": 80}
PRICES = {}

STATUS = {
    "new": "⏳ Не оплачен", "wait": "🕓 Ждёт подтверждения", "confirmed": "🔧 Выдаём номер",
    "number_sent": "📲 Номер отправлен · ждём код", "done": "✅ Выполнен",
    "expired": "⌛ Время номера истекло", "cancelled": "❌ Отменён",
}

db = sqlite3.connect(BASE_DIR / "bot.db", check_same_thread=False, timeout=15)
db.execute("PRAGMA busy_timeout=15000")
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, balance INTEGER DEFAULT 0,
  agreed INTEGER DEFAULT 0, channel_confirmed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  country TEXT, app TEXT, price INTEGER, method TEXT, status TEXT, created INTEGER,
  kind TEXT NOT NULL DEFAULT 'buy', duration_days INTEGER NOT NULL DEFAULT 0,
  receive_method TEXT NOT NULL DEFAULT 'sms', web_request_id TEXT, phone_sent_at INTEGER);
CREATE TABLE IF NOT EXISTS topups(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  amount INTEGER, status TEXT, created INTEGER);
""")
try:
    db.execute("ALTER TABLE users ADD COLUMN agreed INTEGER DEFAULT 0")
except sqlite3.OperationalError:
    pass
try:
    db.execute("ALTER TABLE users ADD COLUMN channel_confirmed INTEGER DEFAULT 0")
except sqlite3.OperationalError as exc:
    if "duplicate column" not in str(exc).lower():
        raise
for column, definition in (
    ("kind", "TEXT NOT NULL DEFAULT 'buy'"),
    ("duration_days", "INTEGER NOT NULL DEFAULT 0"),
    ("receive_method", "TEXT NOT NULL DEFAULT 'sms'"),
    ("web_request_id", "TEXT"),
    ("phone_sent_at", "INTEGER"),
):
    try:
        db.execute(f"ALTER TABLE orders ADD COLUMN {column} {definition}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
db.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_web_request_id ON orders(web_request_id) WHERE web_request_id IS NOT NULL")
db.commit()


def q(sql, args=()):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def debit_balance_order(order_id: int, user_id: int, amount: int) -> tuple[str, int]:
    db.execute("BEGIN IMMEDIATE")
    try:
        order = db.execute(
            "SELECT id FROM orders WHERE id=? AND user_id=? AND status='new'",
            (order_id, user_id),
        ).fetchone()
        if not order:
            db.rollback()
            return "processed", 0
        balance_row = db.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()
        balance = int(balance_row[0]) if balance_row else 0
        if balance < amount:
            db.rollback()
            return "insufficient", balance
        changed = db.execute(
            "UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
            (amount, user_id, amount),
        ).rowcount
        if not changed:
            db.rollback()
            return "insufficient", balance
        changed = db.execute(
            "UPDATE orders SET status='wait',method='balance' WHERE id=? AND user_id=? AND status='new'",
            (order_id, user_id),
        ).rowcount
        if not changed:
            db.rollback()
            return "processed", balance
        db.commit()
        return "ok", balance - amount
    except Exception:
        db.rollback()
        raise


class St(StatesGroup):
    topup_amount = State()
    give_number = State()
    give_code = State()
    choose_receive_method = State()
    rent_days = State()


dp = Dispatcher(storage=MemoryStorage())

menu_rows = [
    [KeyboardButton(text="🛒 Купить номер")],
    [KeyboardButton(text="👤 Мой профиль"), KeyboardButton(text="📜 История")],
    [KeyboardButton(text="💰 Баланс"), KeyboardButton(text="🆘 Поддержка")],
]
if WEBAPP_URL:
    menu_rows.insert(0, [KeyboardButton(text="🌐 Магазин номеров", web_app=WebAppInfo(url=WEBAPP_URL))])
MENU = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=menu_rows)


def mention(u):
    return f'<a href="tg://user?id={u.id}">{html.escape(u.full_name)}</a>'


def paged(items, page, per, cols, item_cb, page_cb, back=None):
    kb = InlineKeyboardBuilder()
    chunk = items[page * per:(page + 1) * per]
    for key, text in chunk:
        kb.button(text=text, callback_data=item_cb(key))
    kb.adjust(cols)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=page_cb(page - 1)))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{(len(items) - 1) // per + 1}", callback_data="noop"))
    if (page + 1) * per < len(items):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=page_cb(page + 1)))
    kb.row(*nav)
    if back:
        kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=back))
    return kb.as_markup()


def country_kb(page):
    items = [(c, f"{flag(c)} {n}") for c, n in COUNTRIES]
    return paged(items, page, 20, 2, lambda k: f"c:{k}", lambda p: f"cp:{p}")


def apps_kb(code, page):
    items = [(i, a) for i, a in enumerate(APPS)]
    return paged(items, page, 18, 2, lambda k: f"a:{code}:{k}", lambda p: f"ap:{code}:{p}", back="cp:0")


GATE_TEXT = "Чтобы пользоваться ботом, подпишись на канал и нажми «Я подписался» 👇"


def gate_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="📢 Перейти на канал", url=CHANNEL_URL)
    kb.button(text="✅ Я подписался", callback_data="checksub")
    kb.adjust(1)
    return kb.as_markup()


def has_channel_confirmation(uid: int) -> bool:
    row = q("SELECT channel_confirmed FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row[0])


def is_agreed(uid: int) -> bool:
    row = q("SELECT agreed FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row[0])


def offer_kb():
    kb = InlineKeyboardBuilder()
    for b in OFFER_BUTTONS:
        kb.button(text=b["name"], url=b["url"])
    kb.button(text="✅ Я прочитал и согласен", callback_data="agree")
    kb.adjust(1)
    return kb.as_markup()


class SubGate(BaseMiddleware):
    """Require agreement and the user's channel confirmation before bot actions."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if not user or user.id == ADMIN_ID:
            return await handler(event, data)
        q("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (user.id, user.full_name))
        if isinstance(event, CallbackQuery) and event.data in ("agree", "checksub"):
            return await handler(event, data)
        bot = data["bot"]
        if not is_agreed(user.id):
            text, kb = OFFER_TEXT, offer_kb()
        elif CHANNEL and not has_channel_confirmation(user.id):
            text, kb = GATE_TEXT, gate_kb()
        else:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer("Сначала выполни условия", show_alert=True)
            await bot.send_message(user.id, text, reply_markup=kb)
        else:
            await event.answer(text, reply_markup=kb)


dp.message.outer_middleware(SubGate())
dp.callback_query.outer_middleware(SubGate())


@dp.callback_query(F.data == "agree")
async def agree(c: CallbackQuery, bot: Bot):
    q("UPDATE users SET agreed=1 WHERE id=?", (c.from_user.id,))
    await c.message.delete()
    if not CHANNEL or has_channel_confirmation(c.from_user.id):
        await bot.send_message(c.from_user.id, "Спасибо! Выбирай в меню 👇", reply_markup=MENU)
    else:
        await bot.send_message(c.from_user.id, GATE_TEXT, reply_markup=gate_kb())
    await c.answer()


@dp.callback_query(F.data == "checksub")
async def check_sub(c: CallbackQuery, bot: Bot):
    if not is_agreed(c.from_user.id):
        await c.message.delete()
        await bot.send_message(c.from_user.id, OFFER_TEXT, reply_markup=offer_kb())
        return await c.answer()
    q("UPDATE users SET channel_confirmed=1 WHERE id=?", (c.from_user.id,))
    await c.message.delete()
    await bot.send_message(
        c.from_user.id,
        "Спасибо за подписку! Доступ открыт 👇\nЕсли заявка из магазина только что не прошла, отправь её ещё раз.",
        reply_markup=MENU,
    )
    await c.answer()


async def submit_start_order(m: Message, payload: str, bot: Bot):
    match = re.fullmatch(r"o_([A-Z]{2})([0-9a-f]{2})([br])(\d{2})([sc])([a-f0-9]{16})", payload)
    if not match:
        return await m.answer("Ссылка на заказ повреждена. Вернись в магазин и создай заявку заново.", reply_markup=MENU)
    country, app_hex, kind_code, days_text, receive_code, nonce = match.groups()
    app_index, days = int(app_hex, 16), int(days_text)
    if country not in CMAP or not 0 <= app_index < len(APPS):
        return await m.answer("Такой страны или приложения нет в каталоге. Создай заявку заново.", reply_markup=MENU)
    kind = "rent" if kind_code == "r" else "buy"
    receive_method = "call" if receive_code == "c" else "sms"
    if (kind == "rent" and not 1 <= days <= 30) or (kind == "buy" and days != 0):
        return await m.answer("Срок аренды в заявке указан неверно. Создай её заново.", reply_markup=MENU)

    user = m.from_user
    app = APPS[app_index]
    price = RENT_PRICE_PER_DAY * days if kind == "rent" else PRICES.get(app, DEFAULT_PRICE)
    request_id = f"start:{user.id}:{nonce}"
    db.execute("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (user.id, user.full_name))
    db.commit()
    try:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT id,user_id,status FROM orders WHERE web_request_id=?",
            (request_id,),
        ).fetchone()
        if existing:
            db.rollback()
            if existing[1] != user.id:
                return await m.answer("Эта ссылка не принадлежит твоему аккаунту. Создай новую заявку.", reply_markup=MENU)
            return await m.answer(
                f"✅ Заявка #{existing[0]} уже обработана и второй раз не списана.\n"
                f"Статус: {STATUS.get(existing[2], existing[2])}.",
                reply_markup=MENU,
            )
        balance_row = db.execute("SELECT balance FROM users WHERE id=?", (user.id,)).fetchone()
        balance = int(balance_row[0]) if balance_row else 0
        if balance < price:
            db.rollback()
            kb = InlineKeyboardBuilder()
            kb.button(text="➕ Пополнить баланс (от 50 ₽)", callback_data="topup")
            kb.adjust(1)
            return await m.answer(
                f"Для заявки нужно {price} ₽, на балансе {balance} ₽.\n"
                "Пополнить можно от 50 ₽; после подтверждения владельцем вернись в магазин и отправь заявку ещё раз.",
                reply_markup=kb.as_markup(),
            )
        order_id = db.execute(
            "INSERT INTO orders(user_id,country,app,price,method,status,created,kind,duration_days,receive_method,web_request_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (user.id, country, app, price, "balance", "wait", int(time.time()), kind, days, receive_method, request_id),
        ).lastrowid
        changed = db.execute(
            "UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
            (price, user.id, price),
        ).rowcount
        if not changed:
            db.rollback()
            return await m.answer("Баланс изменился. Обнови его в боте и отправь заявку ещё раз.", reply_markup=MENU)
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        existing = db.execute(
            "SELECT id,user_id,status FROM orders WHERE web_request_id=?",
            (request_id,),
        ).fetchone()
        if existing and existing[1] == user.id:
            return await m.answer(
                f"✅ Заявка #{existing[0]} уже создана. Статус: {STATUS.get(existing[2], existing[2])}.",
                reply_markup=MENU,
            )
        raise
    except Exception:
        db.rollback()
        logger.exception("Could not save Mini App start-link order for user %s", user.id)
        return await m.answer("Не получилось сохранить заявку. Баланс не списан — отправь её ещё раз.", reply_markup=MENU)

    order = get_order(order_id)
    try:
        await notify_admin(bot, order, user, "с баланса · Mini App")
    except Exception as exc:
        logger.warning("Order #%s saved but owner notification failed (%s)", order_id, type(exc).__name__)
        return await m.answer(
            f"Заявка #{order_id} сохранена, списано {price} ₽, но владельцу не удалось отправить уведомление. Напиши в поддержку.",
            reply_markup=MENU,
        )
    balance_after = balance - price
    receive_text = "SMS" if receive_method == "sms" else "звонок"
    kind_text = f"Аренда на {days} дн." if kind == "rent" else "Покупка номера"
    await m.answer(
        f"✅ Заявка #{order_id} отправлена владельцу.\n"
        f"{flag(country)} {CMAP[country]} · {html.escape(app)}\n"
        f"{kind_text} · {receive_text}\n"
        f"Списано {price} ₽. Остаток: {balance_after} ₽.\n\n"
        "⏱️ После отправки номер действует 20 минут. Статус смотри в разделе «📜 История».",
        reply_markup=MENU,
    )


@dp.message(CommandStart())
async def start(m: Message, state: FSMContext, bot: Bot):
    payload = (m.text or "").split(maxsplit=1)[1].split("@", 1)[0] if len((m.text or "").split(maxsplit=1)) > 1 else ""
    await state.clear()
    q("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (m.from_user.id, m.from_user.full_name))
    if payload.startswith("o_"):
        return await submit_start_order(m, payload, bot)
    if payload == "topup":
        await state.set_state(St.topup_amount)
        return await m.answer(f"💳 Пополнение баланса\n\nМинимальная сумма — {MIN_TOPUP_RUB} ₽. Введи сумму пополнения:", reply_markup=MENU)
    if payload == "balance":
        bal = q("SELECT balance FROM users WHERE id=?", (m.from_user.id,)).fetchone()[0]
        kb = InlineKeyboardBuilder()
        kb.button(text="➕ Пополнить баланс", callback_data="topup")
        if WEBAPP_URL:
            kb.button(text="🌐 Вернуться в магазин", web_app=WebAppInfo(url=WEBAPP_URL))
        kb.adjust(1)
        return await m.answer(f"💰 Баланс: <b>{bal} ₽</b>", reply_markup=kb.as_markup())
    await m.answer("Привет! Здесь можно купить или арендовать номер для приложения.", reply_markup=MENU)


@dp.callback_query(F.data == "noop")
async def noop(c: CallbackQuery):
    await c.answer()


@dp.message(F.text == "🛒 Купить номер")
async def buy(m: Message):
    await m.answer("Выбери страну:", reply_markup=country_kb(0))


@dp.callback_query(F.data.startswith("cp:"))
async def country_page(c: CallbackQuery):
    await c.message.edit_text("Выбери страну:", reply_markup=country_kb(int(c.data[3:])))
    await c.answer()


@dp.callback_query(F.data.startswith("c:"))
async def pick_country(c: CallbackQuery):
    code = c.data[2:]
    await c.message.edit_text(f"{flag(code)} {CMAP[code]}\nДля какого приложения нужен номер?",
                              reply_markup=apps_kb(code, 0))
    await c.answer()


@dp.callback_query(F.data.startswith("ap:"))
async def app_page(c: CallbackQuery):
    _, code, p = c.data.split(":")
    await c.message.edit_reply_markup(reply_markup=apps_kb(code, int(p)))
    await c.answer()


@dp.callback_query(F.data.startswith("a:"))
async def pick_app(c: CallbackQuery, state: FSMContext):
    try:
        _, code, idx_text = c.data.split(":")
        idx = int(idx_text)
        if code not in CMAP or not 0 <= idx < len(APPS):
            raise ValueError
    except (ValueError, AttributeError):
        return await c.answer("Некорректный выбор страны или приложения.", show_alert=True)
    await state.update_data(selected_country=code, selected_app_idx=idx)
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🛒 Купить · {PRICES.get(APPS[idx], DEFAULT_PRICE)} ₽", callback_data=f"kind:buy:{code}:{idx}")
    kb.button(text=f"📅 Аренда · {RENT_PRICE_PER_DAY} ₽/день", callback_data=f"kind:rent:{code}:{idx}")
    kb.button(text="↩️ Выбрать другое приложение", callback_data=f"c:{code}")
    kb.adjust(1)
    await c.message.edit_text(
        f"{flag(code)} {CMAP[code]} · {html.escape(APPS[idx])}\n\nВыбери: покупка номера или аренда.",
        reply_markup=kb.as_markup(),
    )
    await c.answer()


def receive_method_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📩 SMS", callback_data="receive:sms"),
        InlineKeyboardButton(text="📞 Звонок", callback_data="receive:call"),
    ]])


@dp.callback_query(F.data.startswith("kind:"))
async def choose_order_kind(c: CallbackQuery, state: FSMContext):
    try:
        _, kind, code, idx_text = c.data.split(":")
        idx = int(idx_text)
        if kind not in {"buy", "rent"} or code not in CMAP or not 0 <= idx < len(APPS):
            raise ValueError
    except (ValueError, AttributeError):
        return await c.answer("Некорректный выбор.", show_alert=True)
    data = await state.get_data()
    if data.get("selected_country") != code or data.get("selected_app_idx") != idx:
        return await c.answer("Снова выбери приложение из списка.", show_alert=True)
    await state.update_data(order_kind=kind)
    if kind == "rent":
        await state.set_state(St.rent_days)
        await c.message.answer("На сколько дней нужна аренда? Введи число от 1 до 30.")
        return await c.answer()
    await state.set_state(St.choose_receive_method)
    await c.message.answer("Как получить код подтверждения?", reply_markup=receive_method_kb())
    await c.answer()


@dp.message(St.rent_days, F.text)
async def choose_rent_days(m: Message, state: FSMContext):
    try:
        days = int((m.text or "").strip())
    except ValueError:
        return await m.answer("Введи количество дней числом от 1 до 30.")
    if not 1 <= days <= 30:
        return await m.answer("Аренда доступна от 1 до 30 дней.")
    await state.update_data(duration_days=days)
    await state.set_state(St.choose_receive_method)
    await m.answer("Как получить код подтверждения?", reply_markup=receive_method_kb())


@dp.callback_query(F.data.startswith("receive:"))
async def choose_receive_method(c: CallbackQuery, state: FSMContext):
    receive_method = c.data.split(":", 1)[1]
    if receive_method not in {"sms", "call"} or await state.get_state() != St.choose_receive_method.state:
        return await c.answer("Сначала выбери покупку или аренду из меню.", show_alert=True)
    data = await state.get_data()
    code, idx, kind = data.get("selected_country"), data.get("selected_app_idx"), data.get("order_kind")
    if code not in CMAP or not isinstance(idx, int) or not 0 <= idx < len(APPS) or kind not in {"buy", "rent"}:
        await state.clear()
        return await c.answer("Сессия заказа устарела. Начни выбор заново.", show_alert=True)
    days = int(data.get("duration_days", 0)) if kind == "rent" else 0
    if kind == "rent" and not 1 <= days <= 30:
        await state.clear()
        return await c.answer("Не указано количество дней аренды.", show_alert=True)
    app = APPS[idx]
    price = (RENT_PRICE_PER_DAY * days) if kind == "rent" else PRICES.get(app, DEFAULT_PRICE)
    oid = q(
        "INSERT INTO orders(user_id,country,app,price,method,status,created,kind,duration_days,receive_method) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (c.from_user.id, code, app, price, "", "new", int(time.time()), kind, days, receive_method),
    ).lastrowid
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="💰 Оплатить с баланса", callback_data=f"bal:{oid}")
    kb.button(text="💳 Оплатить переводом", callback_data=f"tr:{oid}")
    kb.button(text="❌ Отмена", callback_data=f"cancel:{oid}")
    kb.adjust(1)
    description = f"Аренда: {days} дн. × {RENT_PRICE_PER_DAY} ₽" if kind == "rent" else "Покупка номера"
    receive_label = "SMS" if receive_method == "sms" else "звонок"
    await c.message.answer(
        f"<b>Заказ #{oid}</b>\nСтрана: {flag(code)} {CMAP[code]}\nПриложение: {html.escape(app)}\n"
        f"Тип: {description}\nПолучение кода: {receive_label}\nЦена: <b>{price} ₽</b>\n\n"
        "⏱️ После отправки номер действует 20 минут. Оплачивай, если готов получить код сразу.",
        reply_markup=kb.as_markup(),
    )
    await c.answer()


def get_order(oid):
    return q(
        "SELECT id,user_id,country,app,price,method,status,kind,duration_days,receive_method,phone_sent_at "
        "FROM orders WHERE id=?",
        (oid,),
    ).fetchone()


def order_text(o):
    kind = o[7] if len(o) > 7 else "buy"
    days = o[8] if len(o) > 8 else 0
    receive = o[9] if len(o) > 9 else "sms"
    kind_text = f" · аренда {days} дн." if kind == "rent" else " · покупка"
    receive_text = " · звонок" if receive == "call" else " · SMS"
    return f"#{o[0]} · {flag(o[2])} {CMAP.get(o[2], o[2])} · {html.escape(o[3])} · {o[4]} ₽{kind_text}{receive_text}"


async def expire_order(oid: int, bot: Bot) -> bool:
    db.execute("BEGIN IMMEDIATE")
    order = db.execute(
        "SELECT user_id,price,method,phone_sent_at FROM orders WHERE id=? AND status='number_sent'",
        (oid,),
    ).fetchone()
    if not order or not order[3] or int(time.time()) - order[3] < NUMBER_LIFETIME_SECONDS:
        db.rollback()
        return False
    uid, price, method, _sent_at = order
    changed = db.execute(
        "UPDATE orders SET status='expired' WHERE id=? AND status='number_sent'",
        (oid,),
    ).rowcount
    if not changed:
        db.rollback()
        return False
    if method == "balance":
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (price, uid))
    db.commit()
    if method == "balance":
        user_text = f"Срок номера по заказу #{oid} (20 минут) истёк. {price} ₽ вернулись на баланс."
        admin_text = f"⌛ Заказ #{oid} истёк. {price} ₽ автоматически возвращены на баланс покупателя."
    else:
        user_text = f"Срок номера по заказу #{oid} (20 минут) истёк. Напиши владельцу, чтобы обсудить возврат."
        admin_text = f"⌛ Заказ #{oid} истёк. Проверь перевод и верни покупателю {price} ₽ вручную."
    try:
        await bot.send_message(uid, user_text)
        await bot.send_message(ADMIN_ID, admin_text)
    except Exception:
        logger.exception("Could not send expiry notice for order #%s", oid)
    return True


async def expiry_worker(bot: Bot):
    while True:
        cutoff = int(time.time()) - NUMBER_LIFETIME_SECONDS
        stale_orders = q(
            "SELECT id FROM orders WHERE status='number_sent' AND phone_sent_at IS NOT NULL AND phone_sent_at<=?",
            (cutoff,),
        ).fetchall()
        for (oid,) in stale_orders:
            try:
                await expire_order(oid, bot)
            except Exception:
                logger.exception("Could not expire order #%s", oid)
        await asyncio.sleep(30)


async def notify_admin(bot: Bot, o, user, how):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=f"ok:{o[0]}")
    kb.button(text="❌ Отменить", callback_data=f"no:{o[0]}")
    payment_note = "\n⚠️ Для перевода подтверждай только после фактического поступления денег." if "перевод" in how else ""
    await bot.send_message(ADMIN_ID, f"🔔 Новый заказ ({how}){payment_note}\n{order_text(o)}\nКлиент: {mention(user)}",
                           reply_markup=kb.as_markup())


@dp.message(F.web_app_data)
async def web_app_order(message: Message, bot: Bot):
    user = message.from_user
    if not user or not message.web_app_data:
        return
    try:
        payload = json.loads(message.web_app_data.data)
    except (TypeError, json.JSONDecodeError):
        return await message.answer("Не удалось прочитать заказ. Открой магазин и попробуй ещё раз.", reply_markup=MENU)
    if not isinstance(payload, dict) or payload.get("action") != "order":
        return await message.answer("Неизвестное действие магазина.", reply_markup=MENU)

    country = payload.get("country")
    app = payload.get("app")
    kind = payload.get("kind")
    receive_method = payload.get("receive_method")
    request_id = payload.get("request_id", "")
    try:
        days = int(payload.get("days", 0)) if kind == "rent" else 0
    except (TypeError, ValueError):
        days = 0
    if country not in CMAP or app not in APPS or kind not in {"buy", "rent"} or receive_method not in {"sms", "call"}:
        return await message.answer("Проверь страну, приложение, тип заказа и способ получения.", reply_markup=MENU)
    if not re.fullmatch(r"[a-f0-9]{32}", str(request_id)):
        return await message.answer("Не удалось проверить заявку. Обнови магазин и повтори заказ.", reply_markup=MENU)
    if kind == "rent" and not 1 <= days <= 30:
        return await message.answer("Срок аренды должен быть от 1 до 30 дней.", reply_markup=MENU)

    price = (RENT_PRICE_PER_DAY * days) if kind == "rent" else PRICES.get(app, DEFAULT_PRICE)
    db.execute("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (user.id, user.full_name))
    db.commit()
    try:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT id,status FROM orders WHERE web_request_id=?", (request_id,)).fetchone()
        if existing:
            db.rollback()
            return await message.answer(
                f"✅ Заявка №{existing[0]} уже принята и не списана повторно. Статус: {STATUS.get(existing[1], existing[1])}.",
                reply_markup=MENU,
            )
        balance_row = db.execute("SELECT balance FROM users WHERE id=?", (user.id,)).fetchone()
        balance_value = int(balance_row[0]) if balance_row else 0
        if balance_value < price:
            db.rollback()
            kb = InlineKeyboardBuilder()
            kb.button(text="➕ Пополнить через Telegram", callback_data="topup")
            kb.adjust(1)
            return await message.answer(
                f"Не хватает средств для заказа.\n💰 Баланс: {balance_value} ₽\n🧾 Нужно: {price} ₽\n\n"
                "Пополните баланс в Telegram, дождитесь подтверждения и откройте магазин снова.",
                reply_markup=kb.as_markup(),
            )
        cursor = db.execute(
            "INSERT INTO orders(user_id,country,app,price,method,status,created,kind,duration_days,receive_method,web_request_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (user.id, country, app, price, "balance", "wait", int(time.time()), kind, days, receive_method, request_id),
        )
        order_id = cursor.lastrowid
        deducted = db.execute(
            "UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
            (price, user.id, price),
        ).rowcount
        if not deducted:
            db.rollback()
            return await message.answer("Баланс изменился. Обнови его в боте и повтори заказ.", reply_markup=MENU)
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        existing = db.execute("SELECT id,status FROM orders WHERE web_request_id=?", (request_id,)).fetchone()
        if existing:
            return await message.answer(f"✅ Заявка №{existing[0]} уже принята.", reply_markup=MENU)
        raise
    except Exception:
        db.rollback()
        logger.exception("Could not save Mini App order for user %s", user.id)
        return await message.answer("Не получилось сохранить заказ. Деньги не списаны — попробуй ещё раз.", reply_markup=MENU)

    order = get_order(order_id)
    try:
        await notify_admin(bot, order, user, "с баланса · сайт")
        await message.answer(
            f"✅ Заявка №{order_id} отправлена владельцу.\n"
            f"Списано: {price} ₽. Новый баланс: {balance_value - price} ₽.\n"
            "Статус можно посмотреть в разделе «📜 История».",
            reply_markup=MENU,
        )
    except Exception:
        logger.exception("Order #%s was saved, but owner notification failed", order_id)
        await message.answer(
            f"Заявка №{order_id} сохранена, списано {price} ₽, но не удалось уведомить владельца. "
            "Напиши в поддержку и укажи номер заявки.",
            reply_markup=MENU,
        )


@dp.callback_query(F.data.startswith("cancel:"))
async def cancel_new(c: CallbackQuery):
    oid = int(c.data[7:])
    cur = q("UPDATE orders SET status='cancelled' WHERE id=? AND user_id=? AND status='new'", (oid, c.from_user.id))
    if not cur.rowcount:
        return await c.answer("Заказ уже обработан или не найден.", show_alert=True)
    await c.message.edit_text("Заказ отменён.")
    await c.answer()


@dp.callback_query(F.data.startswith("bal:"))
async def pay_balance(c: CallbackQuery, bot: Bot):
    o = get_order(int(c.data[4:]))
    if not o or o[1] != c.from_user.id:
        return await c.answer("Это не твой заказ.", show_alert=True)
    if o[6] != "new":
        return await c.answer("Заказ уже обработан", show_alert=True)
    status, bal = debit_balance_order(o[0], c.from_user.id, o[4])
    if status == "insufficient":
        return await c.answer(f"Не хватает средств. Баланс: {bal} ₽", show_alert=True)
    if status != "ok":
        return await c.answer("Заказ уже обработан", show_alert=True)
    await c.message.edit_text(f"✅ Оплачено с баланса. Заказ #{o[0]} ждёт подтверждения.")
    await notify_admin(bot, o, c.from_user, "с баланса")
    await c.answer()


@dp.callback_query(F.data.startswith("tr:"))
async def pay_transfer(c: CallbackQuery):
    oid = int(c.data[3:])
    o = get_order(oid)
    if not o or o[1] != c.from_user.id or o[6] != "new":
        return await c.answer("Заказ уже обработан или не найден.", show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Я оплатил", callback_data=f"paid:{oid}")
    kb.button(text="❌ Отмена", callback_data=f"cancel:{oid}")
    kb.adjust(1)
    await c.message.edit_text(f"<b>Заказ #{oid}</b>\nПереведи <b>{o[4]} ₽</b>\n{html.escape(PAY_DETAILS)}\n\n"
                              "⏱️ После отправки номер действует 20 минут.\n"
                              "После перевода нажми «Я оплатил». Владелец отдельно проверит поступление денег.",
                              reply_markup=kb.as_markup())
    await c.answer()


@dp.callback_query(F.data.startswith("paid:"))
async def paid(c: CallbackQuery, bot: Bot):
    o = get_order(int(c.data[5:]))
    if not o or o[1] != c.from_user.id:
        return await c.answer("Это не твой заказ.", show_alert=True)
    cur = q("UPDATE orders SET status='wait', method='transfer' WHERE id=? AND user_id=? AND status='new'", (o[0], c.from_user.id))
    if not cur.rowcount:
        return await c.answer("Заказ уже обработан", show_alert=True)
    await c.message.edit_text(f"🕓 Заказ #{o[0]}: ждём подтверждения оплаты.")
    await notify_admin(bot, o, c.from_user, "переводом")
    await c.answer()


@dp.callback_query(F.data.startswith("ok:"), F.from_user.id == ADMIN_ID)
async def admin_ok(c: CallbackQuery, state: FSMContext, bot: Bot):
    o = get_order(int(c.data[3:]))
    if not o:
        return await c.answer("Заказ не найден.", show_alert=True)
    cur = q("UPDATE orders SET status='confirmed' WHERE id=? AND status='wait'", (o[0],))
    if not cur.rowcount:
        return await c.answer("Уже обработано", show_alert=True)
    await state.set_state(St.give_number)
    await state.update_data(oid=o[0])
    await bot.send_message(o[1], f"✅ Заказ #{o[0]} подтверждён владельцем. Готовим номер.\n\n"
                           "После отправки номера у тебя будет 20 минут на получение кода.")
    kb = InlineKeyboardBuilder()
    kb.button(text="📞 Ввести номер", callback_data=f"phone:{o[0]}")
    await c.message.edit_text(f"✅ Подтверждено: {order_text(o)}\n\n"
                              "Пришли номер следующим сообщением. Номер будет у клиента 20 минут.",
                              reply_markup=kb.as_markup())
    await c.answer()


@dp.callback_query(F.data.startswith("phone:"), F.from_user.id == ADMIN_ID)
async def enter_phone(c: CallbackQuery, state: FSMContext):
    try:
        oid = int(c.data.split(":", 1)[1])
    except ValueError:
        return await c.answer("Некорректный номер заказа.", show_alert=True)
    o = get_order(oid)
    if not o or o[6] != "confirmed":
        return await c.answer("Заказ уже обработан или не найден.", show_alert=True)
    await state.set_state(St.give_number)
    await state.update_data(oid=oid)
    await c.answer("Пришли номер следующим сообщением")


@dp.message(St.give_number, F.from_user.id == ADMIN_ID)
async def give_number(m: Message, state: FSMContext, bot: Bot):
    oid = (await state.get_data()).get("oid")
    if not oid:
        await state.clear()
        return await m.answer("Нет ожидающего заказа. Открой заявку и нажми «Подтвердить».")
    o = get_order(oid)
    if not o or o[6] != "confirmed":
        await state.clear()
        return await m.answer("Заказ уже обработан или не найден.")
    phone = (m.text or "").strip()
    digits = re.sub(r"\D", "", phone)
    if not re.fullmatch(r"[+0-9()\s.-]+", phone) or not 5 <= len(digits) <= 18:
        return await m.answer("Пришли только номер телефона (можно с +, пробелами или скобками).")
    sent_at = int(time.time())
    cur = q("UPDATE orders SET status='number_sent',phone_sent_at=? WHERE id=? AND status='confirmed'", (sent_at, oid))
    if not cur.rowcount:
        await state.clear()
        return await m.answer("Заказ уже обработан.")
    receive_text = "SMS" if o[9] == "sms" else "звонок"
    customer_kb = InlineKeyboardBuilder()
    wait_label = "⌛ SMS ещё не пришло" if o[9] == "sms" else "⌛ Звонок ещё не поступил"
    customer_kb.button(text=wait_label, callback_data=f"codewait:{oid}")
    customer_kb.adjust(1)
    try:
        await bot.send_message(
            o[1],
            f"📲 <b>Номер по заказу #{oid}</b>\n\n<code>{html.escape(phone)}</code>\n\n"
            f"⏱️ Номер действует 20 минут с момента отправки. Ожидай {receive_text}.\n"
            "Если код не приходит, нажми кнопку ниже — я сообщу владельцу.",
            reply_markup=customer_kb.as_markup(),
        )
    except Exception as exc:
        q("UPDATE orders SET status='confirmed',phone_sent_at=NULL WHERE id=? AND status='number_sent'", (oid,))
        logger.warning("Could not deliver phone for order #%s (%s)", oid, type(exc).__name__)
        await state.clear()
        return await m.answer("Не получилось отправить номер покупателю. Заказ оставлен активным — нажми «Ввести номер» и попробуй ещё раз.")
    admin_kb = InlineKeyboardBuilder()
    admin_kb.button(text="🔢 Отправить код", callback_data=f"code:{oid}")
    await bot.send_message(ADMIN_ID, f"📲 Номер для заказа #{oid} отправлен покупателю.\n"
                           f"Действует 20 минут. Когда получишь {receive_text}, нажми кнопку и пришли код.",
                           reply_markup=admin_kb.as_markup())
    await m.answer(f"Номер отправлен покупателю по заказу #{oid}. Код пришли отдельным шагом кнопкой ниже.")
    await state.clear()


@dp.callback_query(F.data.startswith("code:"), F.from_user.id == ADMIN_ID)
async def enter_code(c: CallbackQuery, state: FSMContext, bot: Bot):
    try:
        oid = int(c.data.split(":", 1)[1])
    except ValueError:
        return await c.answer("Некорректный номер заказа.", show_alert=True)
    o = get_order(oid)
    if not o or o[6] != "number_sent":
        return await c.answer("Заказ уже обработан или срок номера истёк.", show_alert=True)
    if not o[10] or int(time.time()) - o[10] >= NUMBER_LIFETIME_SECONDS:
        await c.answer("20 минут истекли. Код отправить нельзя.", show_alert=True)
        await expire_order(oid, bot)
        return
    await state.set_state(St.give_code)
    await state.update_data(oid=oid)
    await c.answer("Пришли SMS-код следующим сообщением")


@dp.message(St.give_code, F.from_user.id == ADMIN_ID)
async def give_code(m: Message, state: FSMContext, bot: Bot):
    oid = (await state.get_data()).get("oid")
    if not oid:
        await state.clear()
        return await m.answer("Заказ для кода не выбран. Открой сообщение по заказу и нажми «Отправить код».")
    o = get_order(oid)
    if not o or o[6] != "number_sent":
        await state.clear()
        return await m.answer("Заказ уже обработан или срок номера истёк.")
    if not o[10] or int(time.time()) - o[10] >= NUMBER_LIFETIME_SECONDS:
        await state.clear()
        await expire_order(oid, bot)
        return await m.answer("20 минут истекли. Заказ отмечен как просроченный.")
    code = (m.text or "").strip()
    if not code or len(code) > 128:
        return await m.answer("Пришли код текстом (до 128 символов).")
    cur = q("UPDATE orders SET status='done' WHERE id=? AND status='number_sent'", (oid,))
    if not cur.rowcount:
        await state.clear()
        return await m.answer("Заказ уже обработан.")
    try:
        await bot.send_message(o[1], f"✅ <b>Код для заказа #{oid}</b>\n\n<code>{html.escape(code)}</code>\n\nЗаказ выполнен.")
    except Exception as exc:
        q("UPDATE orders SET status='number_sent' WHERE id=? AND status='done'", (oid,))
        logger.warning("Could not deliver code for order #%s (%s)", oid, type(exc).__name__)
        await state.clear()
        return await m.answer("Не получилось доставить код. Заказ оставлен ожидающим — нажми «Отправить код» и попробуй ещё раз.")
    await m.answer(f"Код отправлен покупателю по заказу #{oid}.")
    await state.clear()


@dp.callback_query(F.data.startswith("codewait:"))
async def customer_code_wait(c: CallbackQuery, bot: Bot):
    try:
        oid = int(c.data.split(":", 1)[1])
    except ValueError:
        return await c.answer("Некорректный заказ.", show_alert=True)
    o = get_order(oid)
    if not o or o[1] != c.from_user.id:
        return await c.answer("Это не твой заказ.", show_alert=True)
    if o[6] != "number_sent":
        return await c.answer("Заказ уже обработан или номер больше не действует.", show_alert=True)
    if not o[10] or int(time.time()) - o[10] >= NUMBER_LIFETIME_SECONDS:
        await expire_order(oid, bot)
        return await c.answer("Время номера истекло.", show_alert=True)
    receive_text = "SMS" if o[9] == "sms" else "звонок"
    await bot.send_message(ADMIN_ID, f"⌛ Покупатель сообщает: {receive_text} ещё не поступил.\n{order_text(o)}")
    await c.answer("Сообщил владельцу. Подожди немного.", show_alert=True)


@dp.callback_query(F.data.startswith("no:"), F.from_user.id == ADMIN_ID)
async def admin_no(c: CallbackQuery, bot: Bot):
    o = get_order(int(c.data[3:]))
    if not o:
        return await c.answer("Заказ не найден.", show_alert=True)
    db.execute("BEGIN IMMEDIATE")
    cur = db.execute("UPDATE orders SET status='cancelled' WHERE id=? AND status='wait'", (o[0],))
    if not cur.rowcount:
        db.rollback()
        return await c.answer("Уже обработано", show_alert=True)
    if o[5] == "balance":
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (o[4], o[1]))
    db.commit()
    if o[5] == "balance":
        await bot.send_message(o[1], f"❌ Заказ #{o[0]} отменён. {o[4]} ₽ вернулись на баланс.")
        await c.message.edit_text(f"❌ Отменено: {order_text(o)}\nДеньги вернулись на баланс клиента.")
    else:
        await bot.send_message(o[1], f"❌ Заказ #{o[0]} отменён. Деньги вернём переводом.")
        await c.message.edit_text(f"❌ Отменено: {order_text(o)}\n⚠️ Верни {o[4]} ₽ клиенту вручную.")
    await c.answer()


@dp.message(F.text == "💰 Баланс")
async def balance(m: Message):
    bal = q("SELECT balance FROM users WHERE id=?", (m.from_user.id,)).fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Пополнить", callback_data="topup")
    await m.answer(f"Твой баланс: <b>{bal} ₽</b>", reply_markup=kb.as_markup())


@dp.callback_query(F.data == "topup")
async def topup(c: CallbackQuery, state: FSMContext):
    await state.set_state(St.topup_amount)
    await c.message.answer(f"Введи сумму пополнения в рублях. Минимум — {MIN_TOPUP_RUB} ₽:")
    await c.answer()


@dp.message(St.topup_amount, F.text)
async def topup_amount(m: Message, state: FSMContext):
    if not m.text or not m.text.isdigit() or not MIN_TOPUP_RUB <= int(m.text) <= 100000:
        return await m.answer(f"Минимальное пополнение — {MIN_TOPUP_RUB} ₽. Введи целое число от {MIN_TOPUP_RUB} до 100000.")
    await state.clear()
    amount = int(m.text)
    tid = q("INSERT INTO topups(user_id,amount,status,created) VALUES(?,?,?,?)",
            (m.from_user.id, amount, "new", int(time.time()))).lastrowid
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Я оплатил", callback_data=f"tpaid:{tid}")
    await m.answer(f"Переведи <b>{amount} ₽</b>\n{html.escape(PAY_DETAILS)}\n\nПосле перевода нажми «Я оплатил».",
                   reply_markup=kb.as_markup())


@dp.callback_query(F.data.startswith("tpaid:"))
async def topup_paid(c: CallbackQuery, bot: Bot):
    tid = int(c.data[6:])
    cur = q("UPDATE topups SET status='wait' WHERE id=? AND user_id=? AND status='new'", (tid, c.from_user.id))
    if not cur.rowcount:
        return await c.answer("Уже отправлено", show_alert=True)
    amount = q("SELECT amount FROM topups WHERE id=?", (tid,)).fetchone()[0]
    await c.message.edit_text("🕓 Ждём подтверждения пополнения.")
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=f"tok:{tid}")
    kb.button(text="❌ Отменить", callback_data=f"tno:{tid}")
    await bot.send_message(ADMIN_ID, f"🔔 Пополнение #{tid}: {amount} ₽\n⚠️ Подтверждай только после фактического поступления денег.\nКлиент: {mention(c.from_user)}",
                           reply_markup=kb.as_markup())
    await c.answer()


@dp.callback_query(F.data.startswith("tok:"), F.from_user.id == ADMIN_ID)
async def topup_ok(c: CallbackQuery, bot: Bot):
    tid = int(c.data[4:])
    db.execute("BEGIN IMMEDIATE")
    topup = db.execute("SELECT user_id,amount FROM topups WHERE id=? AND status='wait'", (tid,)).fetchone()
    if not topup:
        db.rollback()
        return await c.answer("Уже обработано", show_alert=True)
    uid, amount = topup
    db.execute("UPDATE topups SET status='done' WHERE id=? AND status='wait'", (tid,))
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amount, uid))
    balance_now = db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]
    db.commit()
    kb = InlineKeyboardBuilder()
    if WEBAPP_URL:
        kb.button(text="🌐 Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))
    await bot.send_message(
        uid,
        f"✅ Баланс пополнен на {amount} ₽.\n💰 Теперь на балансе: {balance_now} ₽.",
        reply_markup=kb.as_markup() if WEBAPP_URL else MENU,
    )
    await c.message.edit_text(f"✅ Пополнение #{tid} подтверждено ({amount} ₽).")
    await c.answer()


@dp.callback_query(F.data.startswith("tno:"), F.from_user.id == ADMIN_ID)
async def topup_no(c: CallbackQuery, bot: Bot):
    tid = int(c.data[4:])
    db.execute("BEGIN IMMEDIATE")
    topup = db.execute("SELECT user_id,amount FROM topups WHERE id=? AND status='wait'", (tid,)).fetchone()
    if not topup:
        db.rollback()
        return await c.answer("Уже обработано", show_alert=True)
    uid, amount = topup
    db.execute("UPDATE topups SET status='cancelled' WHERE id=? AND status='wait'", (tid,))
    db.commit()
    await bot.send_message(uid, f"❌ Пополнение #{tid} отклонено. Деньги вернём переводом.")
    await c.message.edit_text(f"❌ Пополнение #{tid} отменено.\n⚠️ Верни {amount} ₽ клиенту вручную.")
    await c.answer()


@dp.message(F.text == "👤 Мой профиль")
async def profile(m: Message):
    bal = q("SELECT balance FROM users WHERE id=?", (m.from_user.id,)).fetchone()[0]
    n = q("SELECT COUNT(*) FROM orders WHERE user_id=? AND status='done'", (m.from_user.id,)).fetchone()[0]
    await m.answer(f"👤 {html.escape(m.from_user.full_name)}\nID: <code>{m.from_user.id}</code>\n"
                   f"Баланс: <b>{bal} ₽</b>\nКуплено номеров: {n}")


@dp.message(F.text == "🆘 Поддержка")
async def support(m: Message):
    kb = InlineKeyboardBuilder()
    kb.button(text="✉️ Написать в поддержку", url=f"https://t.me/{SUPPORT_USERNAME}")
    await m.answer("Возникла проблема или есть вопрос? Напиши нам, поможем.", reply_markup=kb.as_markup())


@dp.message(F.text == "📜 История")
async def history(m: Message):
    rows = q(
        "SELECT id,user_id,country,app,price,method,status,kind,duration_days,receive_method "
        "FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 15",
        (m.from_user.id,),
    ).fetchall()
    if not rows:
        return await m.answer("Покупок пока нет. Заказы появятся здесь.", reply_markup=MENU)
    lines = [f"{order_text(row)}\n{STATUS.get(row[6], row[6])}" for row in rows]
    await m.answer("📜 <b>История заказов</b>\n\n" + "\n\n".join(lines), reply_markup=MENU)


async def main():
    logging.basicConfig(level=logging.INFO)
    async with Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
        expiry_task = asyncio.create_task(expiry_worker(bot))
        try:
            await dp.start_polling(bot)
        finally:
            expiry_task.cancel()
            try:
                await expiry_task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    asyncio.run(main())
