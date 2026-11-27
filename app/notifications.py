import logging
from urllib.parse import quote, urljoin

import httpx
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.config import get_settings

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "new": "Новый заказ",
    "awaiting_payment": "Ожидает оплаты",
    "payment_confirmed": "Оплата подтверждена",
    "completed": "Выполнен",
    "cancelled": "Отменён",
}


async def _send_telegram(chat_id: int, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    settings = get_settings()
    if not settings.bot_token:
        logger.warning("Telegram notification skipped: BOT_TOKEN is not configured")
        return
    payload: dict = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup.model_dump(mode="json", exclude_none=True)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(f"https://api.telegram.org/bot{settings.bot_token}/sendMessage", json=payload)
            response.raise_for_status()
            result = response.json()
            if not result.get("ok"):
                logger.warning("Telegram sendMessage returned ok=false")
    except (httpx.HTTPError, ValueError):
        logger.exception("Could not send Telegram notification")


def _mini_app_link(path: str) -> str:
    settings = get_settings()
    base = settings.mini_app_url or settings.webapp_url
    if not base:
        return ""
    return urljoin(base.rstrip("/") + "/", path.lstrip("/"))


async def notify_new_order(order) -> None:
    settings = get_settings()
    if not settings.admin_id:
        return
    title = (
        "🛍 Новый заказ WAREX SHOP\n\n"
        f"Заказ: #{order.id}\n"
        f"Подарок: {order.product_name}\n"
        f"Цена: {order.price_rub:,} ₽\n"
        f"Покупатель: {order.customer_name}"
        + (f" (@{order.username})" if order.username else "")
        + f"\nTelegram ID: {order.user_id}"
    )
    link = _mini_app_link(f"admin/?order_id={quote(str(order.id))}")
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть заказ", web_app=WebAppInfo(url=link))]]) if link.startswith("https://") else None
    await _send_telegram(settings.admin_id, title, markup)


async def notify_order_status(order) -> None:
    label = STATUS_LABELS.get(order.status, order.status)
    text = f"Статус вашего заказа WAREX SHOP #{order.id}: {label}.\nПодарок: {order.product_name}."
    if order.status == "payment_confirmed":
        text += " Оплата проверена администратором."
    await _send_telegram(order.user_id, text)
