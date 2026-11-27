import asyncio
import os

from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
WEBAPP_URL = (os.getenv("WEBAPP_URL", "") or "").strip()
SUPPORT_USERNAME = (os.getenv("SUPPORT_USERNAME", "Warex_shop") or "").strip().lstrip("@")

if not TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в .env")
if not ADMIN_ID:
    raise RuntimeError("Укажите Telegram ID владельца в ADMIN_ID")
if not WEBAPP_URL.startswith("https://"):
    raise RuntimeError("WEBAPP_URL должен быть публичным HTTPS-адресом Mini App")

bot = Bot(TOKEN)
dp = Dispatcher()


def main_keyboard(telegram_id: int) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text="🛍 Открыть WAREX SHOP", web_app=WebAppInfo(url=WEBAPP_URL))]]
    if telegram_id == ADMIN_ID:
        admin_url = WEBAPP_URL.rstrip("/") + "/admin/"
        buttons.append([InlineKeyboardButton(text="⚙️ Управление магазином", web_app=WebAppInfo(url=admin_url))])
    if SUPPORT_USERNAME:
        buttons.append([InlineKeyboardButton(text="💬 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.message(CommandStart())
async def start(message: Message) -> None:
    is_admin = bool(message.from_user and message.from_user.id == ADMIN_ID)
    await message.answer(
        "✦ WAREX SHOP · TELEGRAM NFT GIFTS\n\n"
        "Откройте каталог, чтобы посмотреть подарки, цены и оформить заказ. "
        "Заказ не подтверждает оплату — её проверяет владелец магазина.\n\n"
        "По вопросам напишите в поддержку.",
        reply_markup=main_keyboard(message.from_user.id if message.from_user else 0),
    )


async def main() -> None:
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
