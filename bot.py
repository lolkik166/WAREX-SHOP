import asyncio
import logging
import os
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from dotenv import load_dotenv
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError

load_dotenv()

from app.database import Base, SessionLocal, engine
from app.models import SellerRequest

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
if not WEBAPP_URL.startswith("https://") or "YOUR_GITHUB_NAME" in WEBAPP_URL:
    raise RuntimeError("Укажите публичный HTTPS-адрес магазина в WEBAPP_URL")

# Ensure the shared database has the seller-requests table even if the bot starts first.
Base.metadata.create_all(bind=engine)

bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class SellerFlow(StatesGroup):
    request_details = State()
    owner_reply = State()


def main_keyboard(telegram_id: int) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text="🛍 Открыть WAREX SHOP", web_app=WebAppInfo(url=WEBAPP_URL))],
        [InlineKeyboardButton(text="💎 Продать подарок", callback_data="seller:start")],
    ]
    if telegram_id == ADMIN_ID:
        admin_url = WEBAPP_URL.rstrip("/") + "/admin/"
        buttons.append([InlineKeyboardButton(text="⚙️ Управление магазином", web_app=WebAppInfo(url=admin_url))])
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
        "💎 Заявка на продажу подарка\n\n"
        "Перед заявкой подготовьте подарок к просмотру: если Telegram позволяет, сделайте его видимым всем в профиле и скопируйте ссылку. "
        "Не передавайте подарок до согласования с владельцем. Не отправляйте пароли, коды входа или seed-фразы.\n\n"
        "В заявке укажите название/модель, ссылку или где посмотреть подарок, желаемую цену в рублях и комментарий. "
        "Заявка не размещает подарок в каталоге — её сначала проверит администратор. После принятия условия можно будет обсудить здесь, в личном чате с ботом.",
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
        "✦ WAREX SHOP · TELEGRAM NFT GIFTS\n\n"
        "Откройте магазин, чтобы посмотреть каталог и оформить заказ. "
        "Оплату подтверждает владелец после проверки поступления денег.\n\n"
        "Хотите предложить свой подарок — нажмите «Предложить подарок». Заявку сначала проверит администратор.",
        reply_markup=main_keyboard(telegram_id),
    )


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
