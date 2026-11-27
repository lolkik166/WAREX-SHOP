import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl

from fastapi import Depends, Header, HTTPException

from app.config import get_settings


@dataclass(frozen=True)
class TelegramUser:
    user_id: int
    username: str | None
    full_name: str


def validate_init_data(init_data: str) -> TelegramUser:
    settings = get_settings()
    if not settings.bot_token:
        raise HTTPException(status_code=503, detail="Telegram auth is not configured")
    if not init_data or len(init_data) > 16_384:
        raise HTTPException(status_code=401, detail="Open WAREX SHOP from Telegram")
    try:
        values_list = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        values = dict(values_list)
        if len(values) != len(values_list):
            raise ValueError("duplicate field")
        supplied_hash = values.pop("hash")
        auth_date = int(values["auth_date"])
        user = json.loads(values["user"])
        user_id = int(user["id"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Invalid Telegram authorization data") from None
    if auth_date > int(time.time()) + 60 or int(time.time()) - auth_date > settings.init_data_max_age_seconds:
        raise HTTPException(status_code=401, detail="Telegram authorization has expired. Reopen the Mini App.")
    data_check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, supplied_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram authorization signature")
    first = str(user.get("first_name", "")).strip()
    last = str(user.get("last_name", "")).strip()
    username = user.get("username")
    return TelegramUser(user_id, str(username)[:64] if username else None, (first + " " + last).strip()[:128] or "Покупатель")


def get_telegram_user(x_telegram_init_data: str | None = Header(default=None)) -> TelegramUser:
    return validate_init_data(x_telegram_init_data or "")


def admin_from_init_data(user: TelegramUser = Depends(get_telegram_user)) -> TelegramUser:
    settings = get_settings()
    if not settings.admin_id or user.user_id != settings.admin_id:
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user
