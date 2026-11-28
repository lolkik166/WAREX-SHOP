# WAREX Numbers bot

Telegram bot and Mini App shop for phone number order requests. The website opens the bot with a compact `/start` deep link, so orders work from the Main/Menu Mini App as well as a browser. The bot validates the Telegram sender, catalog selection, order type, rental duration, delivery method, and price before writing to the SQLite database. Client-provided prices and Telegram IDs are ignored.

## What it does

- Browse the country and app catalog.
- Buy for 50 RUB or rent for 60 RUB per day (1–30 days).
- Choose SMS or a voice call as the verification delivery method.
- Top up at least 50 RUB and pay from the internal balance.
- Admin confirms a top-up only after checking the actual transfer.
- Orders appear in the admin chat. After accepting, the owner sends the phone number, then sends the received code as a separate step.
- The number is available for 20 minutes after it is sent. If time expires, balance-paid orders are marked expired and refunded automatically; transfer payments require a manual refund.
- Order history and status are available in the bot.

The bot does not automatically source phone numbers or receive SMS from a carrier. The owner handles each order and enters the number/code manually. A user's “I paid” click only sends a review request; it never credits the balance by itself.

## Run locally on Windows

1. Install Python 3.11 or newer.
2. Open PowerShell in the `number_bot` folder.
3. Create and activate a virtual environment:

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

4. Install packages and create local settings:

   ```powershell
   python -m pip install -r requirements.txt
   Copy-Item .env.example .env
   notepad .env
   ```

5. Fill in `BOT_TOKEN`, `ADMIN_ID`, payment details, and channel settings in `.env`. Keep `.env` private.
6. Start the bot with `python bot.py`. Stop it with `Ctrl+C` in the same terminal.

The bot creates `bot.db` beside `bot.py` on first run. Keep this file to preserve balances and orders. Do not run two polling copies of the same bot token at once.

## Channel subscription check

Set `CHANNEL` to enable the join prompt and `CHANNEL_URL` to the channel's public link. After joining, users tap “Я подписался” to continue; the bot records this self-confirmation and does not need administrator rights in the channel. Telegram's Bot API only guarantees checking another user's membership when the bot is an administrator, so this button cannot independently prove that the user joined.

## GitHub Pages Mini App

The static website is published at:

`https://lolkik166.github.io/WAREX-SHOP/numbers/`

Set the same URL as `WEBAPP_URL` in the bot's local `.env`. The menu button opens the site inside Telegram. Orders are delivered to this bot over Telegram; there is no separate public order API. After changing the URL, restart the bot.

For Telegram's app menu, the bot can also be configured in BotFather with the same HTTPS URL. The bot's own “🌐 Магазин номеров” keyboard button works without embedding a token in the page.

## Deployment notes

- GitHub Pages hosts the static front end only. The bot process must remain running on a PC or on a Python host for orders, top-ups, and status updates to be processed.
- The SQLite database is local to the running bot; back it up while the bot is stopped.
- Never publish `.env`, `bot.db`, `.venv`, or logs.
