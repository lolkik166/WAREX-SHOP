import asyncio
import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

load_dotenv()

from app.database import Base, SessionLocal, engine, ensure_telegram_product_photo_column
from app.models import Order, Product, SellerRequest

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger(__name__)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
WEBAPP_URL = (os.getenv("WEBAPP_URL", "") or "").strip()
SUPPORT_USERNAME = (os.getenv("SUPPORT_USERNAME", "Warex_shop") or "").strip().lstrip("@")

if not TOKEN or TOKEN.startswith("PASTE_"):
    raise RuntimeError("Укажите действующий BOT_TOKEN в корневом .env")
if not ADMIN_ID or ADMIN_ID == 123456789:
    raise RuntimeError("Укажите свой числовой Telegram ID в ADMIN_ID")
if WEBAPP_URL and (not WEBAPP_URL.startswith("https://") or "YOUR_GITHUB_NAME" in WEBAPP_URL):
    raise RuntimeError("WEBAPP_URL должен быть публичным HTTPS-адресом, если сайт используется")

# Ensure the shared database has the seller-requests table even if the bot starts first.
Base.metadata.create_all(bind=engine)
ensure_telegram_product_photo_column()

bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class SellerFlow(StatesGroup):
    request_details = State()
    owner_reply = State()


class ProductFlow(StatesGroup):
    name = State()
    description = State()
    price = State()
    quantity = State()
    photo = State()
    edit_stock_price = State()


class OrderFlow(StatesGroup):
    owner_reply = State()


def main_keyboard(telegram_id: int) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text="🛍 Каталог подарков", callback_data="shop:catalog")],
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders:mine"), InlineKeyboardButton(text="👤 Профиль", callback_data="profile:me")],
        [InlineKeyboardButton(text="💎 Предложить подарок", callback_data="seller:start")],
    ]
    if telegram_id == ADMIN_ID:
        buttons.append([InlineKeyboardButton(text="➕ Добавить подарок", callback_data="admin:product:add"), InlineKeyboardButton(text="🎁 Мои товары", callback_data="admin:products")])
        buttons.append([InlineKeyboardButton(text="🧾 Заказы магазина", callback_data="admin:orders"), InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")])
    if SUPPORT_USERNAME:
        buttons.append([InlineKeyboardButton(text="💬 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_request_keyboard(request_id: int, chat_active: bool = False) -> InlineKeyboardMarkup:
    if chat_active:
        rows = [[InlineKeyboardButton(text="✉️ Ответить продавцу", callback_data=f"seller:reply:{request_id}")]]
    else:
        rows = [[
            InlineKeyboardButton(text="✅ Принять и начать обсуждение", callback_data=f"seller:accept:{request_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"seller:reject:{request_id}"),
        ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def user_chat_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔒 Завершить обсуждение", callback_data=f"seller:close:{request_id}")
    ]])


def seller_instructions_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📝 Создать заявку", callback_data="seller:form"),
        InlineKeyboardButton(text="Отмена", callback_data="seller:cancel"),
    ]])


async def send_seller_instructions(message: Message) -> None:
    await message.answer(
        "💎✨ ПРЕДЛОЖИТЬ ПОДАРОК В WAREX SHOP ✨💎\n\n"
        "Чтобы мы могли проверить подарок:\n"
        "1️⃣ Откройте Telegram → свой профиль → раздел «Подарки».\n"
        "2️⃣ Выберите нужный подарок и включите видимость для всех, если такая настройка доступна.\n"
        "3️⃣ Скопируйте ссылку на подарок или укажите, где его посмотреть.\n"
        "4️⃣ Нажмите «📝 Создать заявку» и пришлите название, ссылку и желаемую цену.\n\n"
        "📩 Бот выдаст номер заявки, а владелец проверит её и ответит здесь. Если заявку примут, вы сможете обсудить условия в личном чате с ботом.\n\n"
        "🔒 Подарок не появится в каталоге автоматически — товары добавляет только владелец.\n"
        "⚠️ Не отправляйте пароли, коды входа или seed-фразы и не передавайте подарок до договорённости.",
        reply_markup=seller_instructions_keyboard(),
    )


def load_request(request_id: int) -> SellerRequest | None:
    with SessionLocal() as db:
        return db.get(SellerRequest, request_id)


async def send_admin_request(request: SellerRequest) -> None:
    username = f"@{request.username}" if request.username else "не указан"
    text = (
        f"💎 Заявка на продажу подарка №{request.id}\n\n"
        f"От: {request.customer_name}\n"
        f"Username: {username}\n"
        f"Telegram ID: {request.user_id}\n\n"
        f"Данные подарка:\n{request.details}"
    )
    await bot.send_message(ADMIN_ID, text, reply_markup=admin_request_keyboard(request.id))


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    start_args = (message.text or "").split(maxsplit=1)
    if len(start_args) == 2 and start_args[1].split("@", 1)[0] == "sell":
        await send_seller_instructions(message)
        return
    telegram_id = message.from_user.id if message.from_user else 0
    await message.answer(
        "🌌 Добро пожаловать в WAREX SHOP!\n"
        "🎁 Выбирайте Telegram-подарки прямо здесь, в боте.\n"
        "📦 Следите за заказами, а если хотите предложить свой подарок — отправьте заявку владельцу.\n\n"
        "🔐 Товары в каталоге размещает только владелец. Оплату он подтверждает вручную после проверки поступления денег.",
        reply_markup=main_keyboard(telegram_id),
    )


@dp.message(Command("admin"))
async def admin_command(message: Message) -> None:
    if not message.from_user or message.from_user.id != ADMIN_ID:
        await message.answer("Эта команда доступна только владельцу магазина.")
        return
    await message.answer("⚙️ Панель владельца WAREX SHOP\nВыберите действие:", reply_markup=main_keyboard(ADMIN_ID))


@dp.message(Command("cancel"))
async def cancel_any_flow(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено. Выберите раздел:", reply_markup=main_keyboard(message.from_user.id if message.from_user else 0))


def available_stock(db, product: Product) -> int:
    reserved = db.scalar(
        select(func.count(Order.id)).where(Order.product_id == product.id, Order.status.in_(["new", "awaiting_payment"]))
    ) or 0
    return max(0, product.quantity - reserved)


def rubles(value: int) -> str:
    return f"{value:,}".replace(",", " ") + " ₽"


ORDER_STATUS_LABELS = {
    "new": "🆕 Принят",
    "awaiting_payment": "💳 Ожидает оплаты",
    "payment_confirmed": "✅ Оплата проверена",
    "completed": "🎉 Выполнен",
    "cancelled": "❌ Отменён",
}


def menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")]])


@dp.callback_query(F.data == "menu:home")
async def show_home(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.message.answer("🌌 WAREX SHOP · выберите раздел:", reply_markup=main_keyboard(call.from_user.id))
    await call.answer()


@dp.callback_query(F.data == "profile:me")
async def show_profile(call: CallbackQuery) -> None:
    if not call.from_user:
        await call.answer("Не удалось определить Telegram-профиль.", show_alert=True)
        return
    with SessionLocal() as db:
        orders = db.scalars(select(Order).where(Order.user_id == call.from_user.id)).all()
        completed = [order for order in orders if order.status in {"payment_confirmed", "completed"}]
        spent = sum(order.price_rub for order in completed)
    username = f"@{call.from_user.username}" if call.from_user.username else "не указан"
    await call.message.answer(
        "👤 МОЙ ПРОФИЛЬ\n\n"
        f"🪪 Имя: {call.from_user.full_name}\n"
        f"🔗 Username: {username}\n"
        f"🆔 Telegram ID: {call.from_user.id}\n\n"
        f"📦 Заказов: {len(orders)}\n"
        f"✅ Завершено: {len(completed)}\n"
        f"💰 Покупок на сумму: {rubles(spent)}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders:mine")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")],
        ]),
    )
    await call.answer()


@dp.callback_query(F.data == "orders:mine")
async def show_my_orders(call: CallbackQuery) -> None:
    with SessionLocal() as db:
        orders = db.scalars(
            select(Order).where(Order.user_id == call.from_user.id).order_by(Order.created_at.desc()).limit(15)
        ).all()
        order_lines = [
            f"#{order.id} · {order.product_name} · {rubles(order.price_rub)}\n{ORDER_STATUS_LABELS.get(order.status, order.status)}"
            for order in orders
        ]
    text = "📦 МОИ ЗАКАЗЫ\n\n" + ("\n\n".join(order_lines) if order_lines else "Пока заказов нет. Откройте каталог, чтобы выбрать подарок 🎁")
    await call.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍 Каталог", callback_data="shop:catalog")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")],
    ]))
    await call.answer()


@dp.callback_query(F.data == "shop:catalog")
async def show_catalog(call: CallbackQuery) -> None:
    with SessionLocal() as db:
        products = db.scalars(
            select(Product).where(Product.is_active.is_(True)).order_by(Product.created_at.desc()).limit(50)
        ).all()
        entries = [(product.id, product.name, product.price_rub, available_stock(db, product)) for product in products]
    entries = [entry for entry in entries if entry[3] > 0]
    if not entries:
        await call.message.answer(
            "🎁 КАТАЛОГ WAREX SHOP\n\nПока нет подарков в наличии. Загляните позже!",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")]]),
        )
        await call.answer()
        return
    rows = [[InlineKeyboardButton(
        text=f"🎁 {name[:30]} · {rubles(price)} · {stock} шт.", callback_data=f"shop:product:{product_id}"
    )] for product_id, name, price, stock in entries]
    rows.append([InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders:mine"), InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    await call.message.answer("🛍 КАТАЛОГ ПОДАРКОВ\nВыберите подарок, чтобы посмотреть описание и оформить заказ:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@dp.callback_query(F.data.startswith("shop:product:"))
async def show_product(call: CallbackQuery) -> None:
    try:
        product_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер подарка.", show_alert=True)
        return
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product or not product.is_active:
            await call.answer("Подарок больше не доступен.", show_alert=True)
            return
        stock = available_stock(db, product)
        name, description, price = product.name, product.description, product.price_rub
        photo_id, image_path = product.telegram_file_id, product.image_path
    rows = []
    if stock:
        rows.append([InlineKeyboardButton(text="🛒 Купить", callback_data=f"shop:buy:{product_id}")])
    rows.extend([
        [InlineKeyboardButton(text="⬅️ Назад в каталог", callback_data="shop:catalog")],
        [InlineKeyboardButton(text="👤 Мой профиль", callback_data="profile:me")],
    ])
    caption = (
        f"🎁 {name}\n\n{(description or 'Красивый коллекционный Telegram-подарок.')[:3500]}\n\n"
        f"💰 Цена: {rubles(price)}\n📦 В наличии: {stock} шт."
    )
    try:
        if photo_id:
            await call.message.answer_photo(photo_id)
        elif image_path and (Path(os.getenv("UPLOAD_DIR", "./data/uploads")) / image_path).is_file():
            await call.message.answer_photo(FSInputFile(Path(os.getenv("UPLOAD_DIR", "./data/uploads")) / image_path))
    except TelegramAPIError:
        logger.exception("Could not send product photo for product #%s", product_id)
    await call.message.answer(caption, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@dp.callback_query(F.data.startswith("shop:buy:"))
async def buy_product(call: CallbackQuery) -> None:
    if call.message.chat.type != "private":
        await call.answer("Оформляйте заказ в личном чате с ботом.", show_alert=True)
        return
    try:
        product_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер подарка.", show_alert=True)
        return
    user = call.from_user
    idempotency_key = hashlib.sha256(call.id.encode("utf-8")).hexdigest()
    order = None
    is_new = False
    with SessionLocal() as db:
        order = db.scalar(select(Order).where(Order.user_id == user.id, Order.idempotency_key == idempotency_key))
        if order:
            pass
        else:
            product = db.scalar(select(Product).where(Product.id == product_id, Product.is_active.is_(True)))
            if not product:
                await call.answer("Подарок больше не доступен.", show_alert=True)
                return
            reserved = select(func.count(Order.id)).where(
                Order.product_id == product_id, Order.status.in_(["new", "awaiting_payment"])
            ).scalar_subquery()
            guard = db.execute(
                update(Product)
                .where(Product.id == product_id, Product.is_active.is_(True), Product.quantity > reserved)
                .values(updated_at=Product.updated_at)
                .execution_options(synchronize_session=False)
            )
            if guard.rowcount != 1:
                db.rollback()
                await call.answer("Подарок закончился или уже зарезервирован.", show_alert=True)
                return
            order = Order(
                user_id=user.id,
                username=user.username,
                customer_name=user.full_name[:128],
                product_id=product.id,
                product_name=product.name,
                price_rub=product.price_rub,
                idempotency_key=idempotency_key,
                status="new",
            )
            db.add(order)
            try:
                db.commit()
                db.refresh(order)
                is_new = True
            except (IntegrityError, OperationalError):
                db.rollback()
                order = db.scalar(select(Order).where(Order.user_id == user.id, Order.idempotency_key == idempotency_key))
                if not order:
                    await call.answer("Не удалось оформить заказ. Попробуйте ещё раз.", show_alert=True)
                    return
    await call.answer("Заявка оформлена ✅")
    await call.message.answer(
        f"✅ Заявка на покупку создана!\n\n🎁 {order.product_name}\n💰 {rubles(order.price_rub)}\n🔢 Номер заказа: #{order.id}\n\n"
        "Владелец напишет вам после проверки. Нажатие кнопки не подтверждает оплату.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders:mine")],
            [InlineKeyboardButton(text="🛍 Вернуться в каталог", callback_data="shop:catalog")],
        ]),
    )
    if is_new:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🛍 НОВЫЙ ЗАКАЗ WAREX SHOP\n\n🔢 Заказ #{order.id}\n🎁 {order.product_name}\n💰 {rubles(order.price_rub)}\n"
                f"👤 {order.customer_name}" + (f" (@{order.username})" if order.username else "") + f"\n🆔 Telegram ID: {order.user_id}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🧾 Открыть заказ", callback_data=f"admin:order:{order.id}")]]),
            )
        except TelegramAPIError:
            logger.exception("Could not notify administrator about order #%s", order.id)


def admin_order_keyboard(order: Order) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="✉️ Написать покупателю", callback_data=f"admin:order:reply:{order.id}")]]
    if order.status == "new":
        rows.append([InlineKeyboardButton(text="💳 Отправить реквизиты / ждать оплату", callback_data=f"admin:order:set:{order.id}:awaiting_payment")])
        rows.append([InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"admin:order:set:{order.id}:cancelled")])
    elif order.status == "awaiting_payment":
        rows.append([InlineKeyboardButton(text="✅ Деньги поступили (проверить)", callback_data=f"admin:order:verify:{order.id}")])
        rows.append([InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"admin:order:set:{order.id}:cancelled")])
    elif order.status == "payment_confirmed":
        rows.append([InlineKeyboardButton(text="🎉 Отметить выполненным", callback_data=f"admin:order:set:{order.id}:completed")])
    rows.extend([
        [InlineKeyboardButton(text="🧾 Все заказы", callback_data="admin:orders")],
        [InlineKeyboardButton(text="⚙️ Панель владельца", callback_data="admin:home")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_admin_order(call: CallbackQuery, order_id: int, answer_callback: bool = True) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order:
            await call.answer("Заказ не найден.", show_alert=True)
            return
        text = (
            f"🧾 ЗАКАЗ №{order.id}\n\n🎁 {order.product_name}\n💰 {rubles(order.price_rub)}\n"
            f"📌 Статус: {ORDER_STATUS_LABELS.get(order.status, order.status)}\n👤 {order.customer_name}"
            + (f" (@{order.username})" if order.username else "")
            + f"\n🆔 Telegram ID: {order.user_id}\n🕒 Создан: {order.created_at:%d.%m.%Y %H:%M}"
        )
        # Keep a detached snapshot for the keyboard after the session closes.
        order_snapshot = Order(id=order.id, status=order.status)
    await call.message.answer(text, reply_markup=admin_order_keyboard(order_snapshot))
    if answer_callback:
        await call.answer()


@dp.callback_query(F.data == "admin:home")
async def admin_home(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    await call.message.answer("⚙️ ПАНЕЛЬ ВЛАДЕЛЬЦА\nЧто делаем?", reply_markup=main_keyboard(ADMIN_ID))
    await call.answer()


@dp.callback_query(F.data == "admin:product:add")
async def admin_add_product_start(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Добавлять товары может только владелец.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Управляйте товарами только в личном чате с ботом.", show_alert=True)
        return
    await state.clear()
    await state.set_state(ProductFlow.name)
    await call.message.answer("➕ НОВЫЙ ПОДАРОК · шаг 1/5\n\nВведите название товара. Для отмены отправьте /cancel.")
    await call.answer()


@dp.message(ProductFlow.name, F.from_user.id == ADMIN_ID, F.text)
async def admin_product_name(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    if not name or len(name) > 120:
        await message.answer("Название должно быть от 1 до 120 символов. Попробуйте ещё раз.")
        return
    await state.update_data(product_name=name)
    await state.set_state(ProductFlow.description)
    await message.answer("📝 Шаг 2/5 · отправьте описание (до 4 000 символов) или отправьте «-», если описания нет.")


@dp.message(ProductFlow.name, F.from_user.id == ADMIN_ID)
async def admin_product_name_invalid(message: Message) -> None:
    await message.answer("Пришлите название текстом.")


@dp.message(ProductFlow.description, F.from_user.id == ADMIN_ID, F.text)
async def admin_product_description(message: Message, state: FSMContext) -> None:
    description = "" if message.text.strip() == "-" else message.text.strip()
    if len(description) > 4000:
        await message.answer("Описание слишком длинное: максимум 4 000 символов.")
        return
    await state.update_data(product_description=description)
    await state.set_state(ProductFlow.price)
    await message.answer("💰 Шаг 3/5 · введите цену в рублях целым числом, например 2500.")


@dp.message(ProductFlow.description, F.from_user.id == ADMIN_ID)
async def admin_product_description_invalid(message: Message) -> None:
    await message.answer("Отправьте описание текстом или «-».")


@dp.message(ProductFlow.price, F.from_user.id == ADMIN_ID, F.text)
async def admin_product_price(message: Message, state: FSMContext) -> None:
    try:
        price = int(message.text.strip().replace(" ", ""))
    except ValueError:
        await message.answer("Введите цену целым числом, например 2500.")
        return
    if not 1 <= price <= 100_000_000:
        await message.answer("Цена должна быть от 1 до 100 000 000 ₽.")
        return
    await state.update_data(product_price=price)
    await state.set_state(ProductFlow.quantity)
    await message.answer("📦 Шаг 4/5 · укажите количество подарков целым числом от 0 до 1 000 000.")


@dp.message(ProductFlow.price, F.from_user.id == ADMIN_ID)
async def admin_product_price_invalid(message: Message) -> None:
    await message.answer("Отправьте цену целым числом, например 2500.")


@dp.message(ProductFlow.quantity, F.from_user.id == ADMIN_ID, F.text)
async def admin_product_quantity(message: Message, state: FSMContext) -> None:
    try:
        quantity = int(message.text.strip().replace(" ", ""))
    except ValueError:
        await message.answer("Введите количество целым числом от 0 до 1 000 000.")
        return
    if not 0 <= quantity <= 1_000_000:
        await message.answer("Количество должно быть от 0 до 1 000 000.")
        return
    await state.update_data(product_quantity=quantity)
    await state.set_state(ProductFlow.photo)
    await message.answer("🖼 Шаг 5/5 · отправьте фотографию подарка или /skip, чтобы пропустить.")


@dp.message(ProductFlow.quantity, F.from_user.id == ADMIN_ID)
async def admin_product_quantity_invalid(message: Message) -> None:
    await message.answer("Отправьте количество целым числом.")


async def save_product_from_bot(message: Message, state: FSMContext, telegram_file_id: str | None = None) -> None:
    data = await state.get_data()
    product = Product(
        name=data["product_name"],
        description=data["product_description"],
        price_rub=data["product_price"],
        quantity=data["product_quantity"],
        is_active=True,
        telegram_file_id=telegram_file_id,
    )
    with SessionLocal() as db:
        db.add(product)
        db.commit()
        db.refresh(product)
        product_id, product_name = product.id, product.name
    await state.clear()
    await message.answer(
        f"✅ Подарок добавлен в каталог!\n\n🎁 {product_name}\n🔢 Номер товара: #{product_id}\n\nПокупатели уже могут его увидеть.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎁 Мои товары", callback_data="admin:products")],
            [InlineKeyboardButton(text="➕ Добавить ещё", callback_data="admin:product:add")],
        ]),
    )


@dp.message(ProductFlow.photo, F.from_user.id == ADMIN_ID, Command("skip"))
async def admin_product_skip_photo(message: Message, state: FSMContext) -> None:
    await save_product_from_bot(message, state)


@dp.message(ProductFlow.photo, F.from_user.id == ADMIN_ID, F.photo)
async def admin_product_save_photo(message: Message, state: FSMContext) -> None:
    await save_product_from_bot(message, state, message.photo[-1].file_id)


@dp.message(ProductFlow.photo, F.from_user.id == ADMIN_ID)
async def admin_product_photo_invalid(message: Message) -> None:
    await message.answer("Отправьте фотографию подарка или /skip.")


@dp.callback_query(F.data == "admin:products")
async def admin_products(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Список товаров доступен только владельцу.", show_alert=True)
        return
    with SessionLocal() as db:
        products = db.scalars(select(Product).order_by(Product.created_at.desc()).limit(50)).all()
        rows = [[InlineKeyboardButton(
            text=f"{'🟢' if item.is_active else '⚫'} {item.name[:32]} · {rubles(item.price_rub)}",
            callback_data=f"admin:product:view:{item.id}",
        )] for item in products]
    if not rows:
        rows.append([InlineKeyboardButton(text="➕ Добавить подарок", callback_data="admin:product:add")])
    rows.append([InlineKeyboardButton(text="⚙️ Панель владельца", callback_data="admin:home")])
    await call.message.answer("🎁 МОИ ТОВАРЫ\n🟢 — показывается в каталоге · ⚫ — скрыт", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@dp.callback_query(F.data.startswith("admin:product:view:"))
async def admin_product_view(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        product_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер товара.", show_alert=True)
        return
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product:
            await call.answer("Товар не найден.", show_alert=True)
            return
        product_name, description = product.name, product.description
        price, quantity, active = product.price_rub, product.quantity, product.is_active
        stock = available_stock(db, product)
    toggle_label = "🙈 Скрыть" if active else "👁 Показать"
    rows = [
        [InlineKeyboardButton(text="✏️ Изменить цену и количество", callback_data=f"admin:product:edit:{product_id}")],
        [InlineKeyboardButton(text=toggle_label, callback_data=f"admin:product:toggle:{product_id}")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"admin:product:delete:{product_id}")],
        [InlineKeyboardButton(text="⬅️ К товарам", callback_data="admin:products")],
    ]
    await call.message.answer(
        f"🎁 {product_name}\n\n{(description or 'Без описания.')[:3400]}\n\n💰 Цена: {rubles(price)}\n📦 Всего: {quantity}\n🛒 Доступно: {stock}\n📌 В каталоге: {'да' if active else 'нет'}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("admin:product:toggle:"))
async def admin_product_toggle(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        product_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер товара.", show_alert=True)
        return
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product:
            await call.answer("Товар не найден.", show_alert=True)
            return
        product.is_active = not product.is_active
        product.updated_at = datetime.now(timezone.utc)
        visible = product.is_active
        db.commit()
    await call.answer("Подарок показан в каталоге." if visible else "Подарок скрыт из каталога.", show_alert=True)


@dp.callback_query(F.data.startswith("admin:product:delete:"))
async def admin_product_delete(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        product_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер товара.", show_alert=True)
        return
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        if not product:
            await call.answer("Товар не найден.", show_alert=True)
            return
        open_orders = db.scalar(select(func.count(Order.id)).where(
            Order.product_id == product_id, Order.status.in_(["new", "awaiting_payment"])
        )) or 0
        if open_orders:
            await call.answer("Есть активный заказ. Сначала завершите или отмените его.", show_alert=True)
            return
        product_name = product.name
        db.delete(product)
        db.commit()
    await call.message.answer(f"🗑 «{product_name}» удалён из каталога.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎁 Мои товары", callback_data="admin:products")]]))
    await call.answer()


@dp.callback_query(F.data.startswith("admin:product:edit:"))
async def admin_product_edit_start(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        product_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер товара.", show_alert=True)
        return
    with SessionLocal() as db:
        if not db.get(Product, product_id):
            await call.answer("Товар не найден.", show_alert=True)
            return
    await state.set_state(ProductFlow.edit_stock_price)
    await state.update_data(edit_product_id=product_id)
    await call.message.answer("✏️ Введите новую цену и количество через пробел. Например: 2500 4\nДля отмены: /cancel")
    await call.answer()


@dp.message(ProductFlow.edit_stock_price, F.from_user.id == ADMIN_ID, F.text)
async def admin_product_edit_save(message: Message, state: FSMContext) -> None:
    values = message.text.split()
    if len(values) != 2:
        await message.answer("Нужно два целых числа: цена и количество, например 2500 4.")
        return
    try:
        price, quantity = (int(value) for value in values)
    except ValueError:
        await message.answer("Цена и количество должны быть целыми числами.")
        return
    if not 1 <= price <= 100_000_000 or not 0 <= quantity <= 1_000_000:
        await message.answer("Цена: от 1 до 100 000 000 ₽. Количество: от 0 до 1 000 000.")
        return
    data = await state.get_data()
    with SessionLocal() as db:
        product = db.get(Product, data.get("edit_product_id"))
        if not product:
            await state.clear()
            await message.answer("Товар уже удалён.")
            return
        product.price_rub = price
        product.quantity = quantity
        product.updated_at = datetime.now(timezone.utc)
        product_name = product.name
        db.commit()
    await state.clear()
    await message.answer(f"✅ Обновлено: {product_name} · {rubles(price)} · {quantity} шт.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎁 Мои товары", callback_data="admin:products")]]))


@dp.callback_query(F.data == "admin:orders")
async def admin_orders(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Заказы доступны только владельцу.", show_alert=True)
        return
    with SessionLocal() as db:
        orders = db.scalars(select(Order).order_by(Order.created_at.desc()).limit(30)).all()
        rows = [[InlineKeyboardButton(
            text=f"🧾 #{order.id} · {order.product_name[:24]} · {ORDER_STATUS_LABELS.get(order.status, order.status)}",
            callback_data=f"admin:order:{order.id}",
        )] for order in orders]
    if not rows:
        rows.append([InlineKeyboardButton(text="🛍 Открыть каталог", callback_data="shop:catalog")])
    rows.append([InlineKeyboardButton(text="⚙️ Панель владельца", callback_data="admin:home")])
    await call.message.answer("🧾 ЗАКАЗЫ МАГАЗИНА\nВыберите заказ:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@dp.callback_query(F.data.startswith("admin:order:verify:"))
async def admin_order_verify_prompt(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        order_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер заказа.", show_alert=True)
        return
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order or order.status != "awaiting_payment":
            await call.answer("Заказ не ожидает оплаты.", show_alert=True)
            return
    await call.message.answer(
        "⚠️ Перед подтверждением лично проверьте фактическое зачисление денег в банковском приложении. Скриншот или слова покупателя не подтверждают оплату.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Проверил поступление, подтвердить", callback_data=f"admin:order:set:{order_id}:payment_confirmed")
        ], [InlineKeyboardButton(text="↩️ Назад к заказу", callback_data=f"admin:order:{order_id}")]]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("admin:order:set:"))
async def admin_order_set_status(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    parts = call.data.split(":")
    if len(parts) != 5:
        await call.answer("Некорректное действие.", show_alert=True)
        return
    try:
        order_id = int(parts[3])
    except ValueError:
        await call.answer("Некорректный номер заказа.", show_alert=True)
        return
    new_status = parts[4]
    transitions = {
        "new": {"awaiting_payment", "cancelled"},
        "awaiting_payment": {"payment_confirmed", "cancelled"},
        "payment_confirmed": {"completed"},
        "completed": set(),
        "cancelled": set(),
    }
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order:
            await call.answer("Заказ не найден.", show_alert=True)
            return
        old_status = order.status
        if new_status not in transitions.get(old_status, set()):
            await call.answer("Этот переход статуса запрещён или заказ уже изменён.", show_alert=True)
            return
        now = datetime.now(timezone.utc)
        if new_status == "payment_confirmed":
            if order.product_id is None:
                await call.answer("Товар удалён; подтвердить заказ нельзя.", show_alert=True)
                return
            stock_change = db.execute(
                update(Product)
                .where(Product.id == order.product_id, Product.quantity > 0)
                .values(quantity=Product.quantity - 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if stock_change.rowcount != 1:
                db.rollback()
                await call.answer("Нет остатка для подтверждения заказа.", show_alert=True)
                return
        changed = db.execute(
            update(Order)
            .where(Order.id == order.id, Order.status == old_status)
            .values(status=new_status, payment_verified=(new_status == "payment_confirmed"), updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            db.rollback()
            await call.answer("Заказ уже изменён. Обновите список.", show_alert=True)
            return
        db.commit()
        db.refresh(order)
        order_user_id, product_name, order_id_value = order.user_id, order.product_name, order.id
    try:
        await bot.send_message(
            order_user_id,
            f"📣 Обновление WAREX SHOP · заказ #{order_id_value}\n\n🎁 {product_name}\n📌 {ORDER_STATUS_LABELS.get(new_status, new_status)}",
        )
    except TelegramAPIError:
        logger.exception("Could not notify customer about order #%s status change", order_id_value)
    await call.answer("Статус заказа обновлён ✅")
    await send_admin_order(call, order_id_value, answer_callback=False)


@dp.callback_query(F.data.startswith("admin:order:reply:"))
async def admin_order_reply_start(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        order_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер заказа.", show_alert=True)
        return
    with SessionLocal() as db:
        if not db.get(Order, order_id):
            await call.answer("Заказ не найден.", show_alert=True)
            return
    await state.set_state(OrderFlow.owner_reply)
    await state.update_data(order_reply_id=order_id)
    await call.message.answer(f"✉️ Напишите сообщение покупателю по заказу #{order_id}. Для отмены — /cancel.")
    await call.answer()


@dp.message(OrderFlow.owner_reply, F.from_user.id == ADMIN_ID, F.text)
async def admin_order_reply_send(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    if not text or len(text) > 3500:
        await message.answer("Сообщение должно быть до 3 500 символов. Попробуйте ещё раз или /cancel.")
        return
    data = await state.get_data()
    with SessionLocal() as db:
        order = db.get(Order, data.get("order_reply_id"))
        if not order:
            await state.clear()
            await message.answer("Заказ не найден.")
            return
        user_id, order_id = order.user_id, order.id
    try:
        await bot.send_message(user_id, f"💬 Сообщение владельца WAREX SHOP по заказу #{order_id}:\n\n{text}")
    except TelegramAPIError:
        logger.exception("Could not message buyer for order #%s", order_id)
        await message.answer("Не удалось отправить сообщение. Покупатель должен открыть бота командой /start.")
        return
    await state.clear()
    await message.answer(f"✅ Сообщение покупателю по заказу #{order_id} отправлено.")


@dp.callback_query(F.data == "admin:stats")
async def admin_stats(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Статистика доступна только владельцу.", show_alert=True)
        return
    with SessionLocal() as db:
        products = db.scalar(select(func.count(Product.id))) or 0
        active = db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True))) or 0
        total = db.scalar(select(func.count(Order.id))) or 0
        pending = db.scalar(select(func.count(Order.id)).where(Order.status.in_(["new", "awaiting_payment"]))) or 0
        closed = db.scalars(select(Order).where(Order.status.in_(["payment_confirmed", "completed"]))).all()
    await call.message.answer(
        "📊 СТАТИСТИКА WAREX SHOP\n\n"
        f"🎁 Товаров всего: {products}\n🟢 В каталоге: {active}\n"
        f"🧾 Заказов: {total}\n⏳ Ожидают решения: {pending}\n"
        f"✅ Продаж подтверждено: {len(closed)}\n💰 Подтверждённая выручка: {rubles(sum(order.price_rub for order in closed))}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚙️ Панель владельца", callback_data="admin:home")]]),
    )
    await call.answer()


@dp.callback_query(F.data == "seller:start")
async def seller_instructions(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await send_seller_instructions(call.message)
    await call.answer()


@dp.callback_query(F.data == "seller:form")
async def seller_form(call: CallbackQuery, state: FSMContext) -> None:
    if call.message.chat.type != "private":
        await call.answer("Заявку можно отправить только в личном чате с ботом.", show_alert=True)
        return
    await state.set_state(SellerFlow.request_details)
    await call.message.answer(
        "Отправьте данные одним сообщением. Например:\n\n"
        "Название/модель: …\n"
        "Ссылка или где посмотреть: …\n"
        "Желаемая цена: … ₽\n"
        "Комментарий: …\n\n"
        "Можно добавить другие важные условия. Максимум 2 000 символов."
    )
    await call.answer()


@dp.callback_query(F.data == "seller:cancel")
async def seller_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.message.answer("Создание заявки отменено.", reply_markup=main_keyboard(call.from_user.id))
    await call.answer()


@dp.message(SellerFlow.request_details, F.text)
async def seller_submit(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.chat.type != "private":
        await state.clear()
        return
    details = message.text.strip()
    if not details or len(details) > 2000:
        await message.answer("Текст заявки должен содержать от 1 до 2 000 символов. Попробуйте ещё раз.")
        return

    is_new = False
    with SessionLocal() as db:
        existing = db.scalar(
            select(SellerRequest).where(
                SellerRequest.user_id == message.from_user.id,
                SellerRequest.status == "pending",
            ).order_by(SellerRequest.created_at.desc())
        )
        if existing:
            request = existing
        else:
            request = SellerRequest(
                user_id=message.from_user.id,
                username=message.from_user.username,
                customer_name=message.from_user.full_name[:128],
                details=details,
                submission_message_id=message.message_id,
                status="pending",
            )
            db.add(request)
            try:
                db.commit()
                db.refresh(request)
                is_new = True
            except (IntegrityError, OperationalError):
                db.rollback()
                request = db.scalar(
                    select(SellerRequest).where(
                        SellerRequest.user_id == message.from_user.id,
                        SellerRequest.submission_message_id == message.message_id,
                    )
                )
                if not request:
                    await message.answer("Не удалось сохранить заявку. Попробуйте отправить её ещё раз позже.")
                    await state.clear()
                    return
    await state.clear()
    if is_new:
        admin_notified = True
        try:
            await send_admin_request(request)
        except TelegramAPIError:
            admin_notified = False
            logger.exception("Could not notify the shop administrator about seller request #%s", request.id)
    else:
        if request.status == "pending":
            await message.answer(f"У вас уже есть заявка №{request.id} на проверке. Дождитесь решения администратора.")
        else:
            await message.answer(f"Это сообщение уже зарегистрировано как заявка №{request.id} (статус: {request.status}).")
        return
    if not admin_notified:
        support = f"@{SUPPORT_USERNAME}" if SUPPORT_USERNAME else "службу поддержки"
        await message.answer(
            f"Заявка №{request.id} сохранена, но бот пока не смог уведомить владельца. "
            f"Напишите в поддержку {support} и укажите этот номер."
        )
        return
    await message.answer(
        f"✅ Заявка №{request.id} отправлена администратору.\n"
        "После проверки вы получите ответ здесь, в личном чате с ботом."
    )


@dp.message(SellerFlow.request_details)
async def seller_submit_non_text(message: Message) -> None:
    await message.answer("Отправьте текст заявки одним сообщением. Фотографии и файлы пока не принимаются.")


async def seller_decision(call: CallbackQuery, accepted: bool) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        request_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер заявки.", show_alert=True)
        return
    with SessionLocal() as db:
        request = db.get(SellerRequest, request_id)
        if not request:
            await call.answer("Заявка не найдена.", show_alert=True)
            return
        if request.status != "pending":
            await call.answer(f"Заявка уже обработана: {request.status}.", show_alert=True)
            return
        if accepted:
            db.execute(
                update(SellerRequest)
                .where(SellerRequest.user_id == request.user_id, SellerRequest.chat_active.is_(True))
                .values(chat_active=False)
            )
            request.status = "accepted"
            request.chat_active = True
        else:
            request.status = "rejected"
            request.chat_active = False
        request.reviewed_by = call.from_user.id
        request.reviewed_at = datetime.now(timezone.utc)
        request.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(request)
        user_id = request.user_id
    if accepted:
        try:
            await bot.send_message(
                user_id,
                f"✅ Заявка №{request_id} принята. Теперь можно обсудить условия здесь: отправьте сообщение в этот чат, и я передам его владельцу.",
                reply_markup=user_chat_keyboard(request_id),
            )
        except TelegramAPIError:
            logger.exception("Could not notify the seller about accepted request #%s", request_id)
        try:
            await call.message.edit_reply_markup(reply_markup=admin_request_keyboard(request_id, chat_active=True))
        except TelegramAPIError:
            pass
        await call.answer("Заявка принята. Обсуждение открыто через бота.")
    else:
        try:
            await bot.send_message(user_id, f"Заявка №{request_id} отклонена после проверки администратором.")
        except TelegramAPIError:
            logger.exception("Could not notify the seller about rejected request #%s", request_id)
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        await call.answer("Заявка отклонена.")


@dp.callback_query(F.data.startswith("seller:accept:"))
async def seller_accept(call: CallbackQuery) -> None:
    await seller_decision(call, accepted=True)


@dp.callback_query(F.data.startswith("seller:reject:"))
async def seller_reject(call: CallbackQuery) -> None:
    await seller_decision(call, accepted=False)


@dp.callback_query(F.data.startswith("seller:reply:"))
async def seller_owner_reply_start(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        request_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер заявки.", show_alert=True)
        return
    request = load_request(request_id)
    if not request or request.status != "accepted" or not request.chat_active:
        await call.answer("Обсуждение уже закрыто.", show_alert=True)
        return
    await state.set_state(SellerFlow.owner_reply)
    await state.update_data(seller_request_id=request_id)
    await call.message.answer(f"Напишите ответ продавцу по заявке №{request_id}. Для отмены нажмите /cancel.")
    await call.answer()


@dp.message(SellerFlow.owner_reply, Command("cancel"))
async def owner_cancel_reply(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Ответ отменён.")


@dp.message(SellerFlow.owner_reply, F.from_user.id == ADMIN_ID, F.text)
async def seller_owner_reply(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    request_id = data.get("seller_request_id")
    request = load_request(int(request_id)) if request_id else None
    if not request or request.status != "accepted" or not request.chat_active:
        await state.clear()
        await message.answer("Обсуждение уже закрыто или заявка не найдена.")
        return
    try:
        await bot.send_message(request.user_id, f"✉️ Ответ владельца по заявке №{request.id}:\n\n{message.text[:3500]}")
        await message.answer("Ответ отправлен продавцу.")
    except TelegramAPIError:
        logger.exception("Could not send reply for seller request #%s", request.id)
        await message.answer("Не удалось отправить ответ. Попробуйте ещё раз.")
        return
    await state.clear()


@dp.message(SellerFlow.owner_reply)
async def seller_owner_reply_non_text(message: Message) -> None:
    await message.answer("Отправьте ответ текстом или нажмите /cancel.")


@dp.callback_query(F.data.startswith("seller:close:"))
async def seller_close_chat(call: CallbackQuery) -> None:
    try:
        request_id = int(call.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await call.answer("Некорректный номер заявки.", show_alert=True)
        return
    with SessionLocal() as db:
        request = db.get(SellerRequest, request_id)
        if not request or request.user_id != call.from_user.id:
            await call.answer("Заявка не найдена.", show_alert=True)
            return
        if not request.chat_active:
            await call.answer("Обсуждение уже завершено.", show_alert=True)
            return
        request.chat_active = False
        request.updated_at = datetime.now(timezone.utc)
        db.commit()
    await call.message.answer(f"Обсуждение по заявке №{request_id} завершено.", reply_markup=main_keyboard(call.from_user.id))
    try:
        await bot.send_message(ADMIN_ID, f"🔒 Продавец завершил обсуждение по заявке №{request_id}.")
    except TelegramAPIError:
        logger.exception("Could not notify administrator that seller chat #%s closed", request_id)
    await call.answer()


@dp.message(F.text)
async def private_chat_relay(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.is_bot or message.chat.type != "private":
        return
    if message.from_user.id == ADMIN_ID:
        await message.answer("Для ответа продавцу используйте кнопку «Ответить продавцу» в заявке.")
        return
    with SessionLocal() as db:
        request = db.scalar(
            select(SellerRequest)
            .where(
                SellerRequest.user_id == message.from_user.id,
                SellerRequest.status == "accepted",
                SellerRequest.chat_active.is_(True),
            )
            .order_by(SellerRequest.created_at.desc())
            .limit(1)
        )
        if request:
            request_id = request.id
            user_name = request.customer_name
    if request:
        text = f"💬 Сообщение по заявке №{request_id} от {user_name} (Telegram ID {message.from_user.id}):\n\n{message.text[:3500]}"
        try:
            await bot.send_message(ADMIN_ID, text, reply_markup=admin_request_keyboard(request_id, chat_active=True))
            await message.answer("Сообщение передано владельцу. Ответ придёт сюда, в личный чат с ботом.")
        except TelegramAPIError:
            logger.exception("Could not relay seller message for request #%s", request_id)
            await message.answer("Не удалось передать сообщение. Попробуйте позже.")
        return
    await message.answer("Используйте кнопки меню. Обсуждать условия можно после принятия заявки владельцем.", reply_markup=main_keyboard(message.from_user.id))


@dp.message()
async def fallback(message: Message) -> None:
    await message.answer("Используйте кнопки меню или отправьте текст по принятой заявке.", reply_markup=main_keyboard(message.from_user.id if message.from_user else 0))


async def main() -> None:
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
