from babel import Locale


APPS = [
    "Telegram", "WhatsApp", "Viber", "Signal", "Discord", "Instagram", "Facebook",
    "TikTok", "Twitter / X", "VK", "OK (Одноклассники)", "Snapchat", "WeChat", "Line",
    "KakaoTalk", "Skype", "Google / Gmail", "YouTube", "Microsoft", "Yahoo", "Apple ID",
    "Amazon", "eBay", "AliExpress", "OLX", "Avito", "Uber", "Bolt", "Yandex", "Mail.ru",
    "Tinder", "Badoo", "Bumble", "Steam", "Epic Games", "PayPal", "Binance", "Coinbase",
    "Bybit", "OKX", "Revolut", "Airbnb", "Booking", "LinkedIn", "Pinterest", "Reddit",
    "Twitch", "Netflix", "Spotify", "OpenAI / ChatGPT", "Другое приложение",
]

SKIP_COUNTRIES = {"EU", "UN", "ZZ", "QO", "EZ", "AC", "CP", "DG", "EA", "IC", "TA", "XA", "XB"}
COUNTRIES = sorted(
    (
        (code, name)
        for code, name in Locale("ru").territories.items()
        if len(code) == 2 and code.isalpha() and code not in SKIP_COUNTRIES
    ),
    key=lambda item: item[1],
)
COUNTRY_MAP = dict(COUNTRIES)


def flag(code: str) -> str:
    code = code.upper()
    return "".join(chr(0x1F1E6 + ord(char) - 65) for char in code)
