# WAREX SHOP

Премиальная витрина Telegram NFT Gifts сохранена в существующей тёмной стилистике. Проект объединяет каталог, заказы и панель владельца на FastAPI + SQLAlchemy, отдельный aiogram 3 бот и SQLite. API поддерживает PostgreSQL через `DATABASE_URL`.

## Что находится в проекте

- `web/index.html` — адаптивная витрина, работающая в браузере и Telegram Mini App.
- `web/admin.html` — панель владельца с управлением товарами, заказами и статистикой.
- `app/` — FastAPI, общая база, серверная проверка Telegram initData, обработка заказов и изображений.
- `bot.py` — существующий бот на aiogram 3: открывает магазин, показывает владельцу кнопку управления, сохраняет поддержку. Публичной функции выставления подарков на продажу нет.
- `.github/workflows/pages.yml` — автоматическая публикация статической витрины на GitHub Pages.
- `render.yaml` — запуск API на Render с постоянным диском для SQLite и фотографий.

## Требования

Python 3.11 или новее. Для публикации нужны аккаунты GitHub и хостинга API (инструкция ниже использует Render), публичный HTTPS URL, бот Telegram от BotFather и числовой Telegram ID владельца.

## Локальный запуск на Windows

В PowerShell из корня проекта:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

Откройте `.env` и заполните `BOT_TOKEN` и `ADMIN_ID`. Для локального API оставьте `API_PUBLIC_URL=http://127.0.0.1:8000`, `DATABASE_URL=sqlite:///./data/warex.db`, `UPLOAD_DIR=./data/uploads`. Каталог и просмотр сайта работают локально; авторизация Mini App и Telegram уведомления требуют реального BOT_TOKEN. Запустите API и бота в двух терминалах:

```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

```powershell
python bot.py
```

Локальный HTTP адрес нельзя открыть как Telegram Mini App: Telegram требует HTTPS. Публикуйте frontend и API перед полным end-to-end сценарием. Локально сайт доступен на `http://127.0.0.1:8000`.

## Telegram Mini App

1. Через официальный `@BotFather` создайте бота и получите токен. Не добавляйте токен в HTML, GitHub или сообщения.
2. Узнайте собственный числовой Telegram ID надёжным способом. Один и тот же ID указывается в `ADMIN_ID` в API и процессах бота.
3. Разверните frontend на HTTPS, а API на HTTPS. В GitHub Actions задайте переменную репозитория `WAREX_API_BASE_URL` равной origin backend, например `https://warex-shop-api.onrender.com` — без завершающего `/`.
4. Укажите в настройке переменных API `SITE_ORIGINS` origin GitHub Pages, например `https://my-name.github.io`; здесь указывается домен, без пути репозитория.
5. В настройках бота задайте `WEBAPP_URL` как полный HTTPS URL Pages, например `https://my-name.github.io/warex-shop/`. Он должен заканчиваться `/` и точно совпадать с доменом, зарегистрированным у BotFather для Mini App.
6. В настройке BotFather задайте домен Mini App и меню бота (`/setmenubutton`) на этот HTTPS адрес. Запустите `python bot.py` на постоянно работающем сервере.
7. Покупатели открывают магазин через `/start`. Кнопка администрирования показывается только Telegram ID из `ADMIN_ID`; API дополнительно проверяет подписанные initData и ID владельца при каждом административном запросе. Не передавайте Telegram ID клиента как замену initData.

## Публикация на GitHub Pages

1. Создайте пустой репозиторий GitHub (без README и шаблонов), затем в папке проекта выполните `git init -b main`, `git add .`, `git commit -m "Build WAREX SHOP marketplace"`, `git remote add origin https://github.com/ВАШ_АККАУНТ/ВАШ_РЕПОЗИТОРИЙ.git` и `git push -u origin main`.
2. В GitHub откройте **Settings → Secrets and variables → Actions → Variables → New repository variable**, имя `WAREX_API_BASE_URL`, значение — HTTPS URL backend.
3. В **Settings → Pages → Build and deployment** выберите **GitHub Actions**. После успешного Actions workflow страница будет доступна по URL вида `https://ВАШ_АККАУНТ.github.io/ВАШ_РЕПОЗИТОРИЙ/`.

GitHub Pages отдаёт только статические файлы: API, бот и база данных на Pages не запускаются. Поэтому frontend опубликован на GitHub Pages, а backend и бот работают на сервере. В репозиторий разрешено отправлять только `.env.example`; настоящий `.env`, база, загруженные фото и токены исключены через `.gitignore`.

## Backend на Render и постоянное хранилище

1. Создайте репозиторий GitHub и подключите его в Render через **New → Blueprint**. `render.yaml` создаст сервис API и диск `/var/data` под SQLite-файл и фотографии. Для постоянного диска обычно нужен платный тариф Render; без диска локальные файлы могут исчезнуть после перезапуска или нового развёртывания.
2. В Render добавьте значения `BOT_TOKEN`, `ADMIN_ID`, `WEBAPP_URL`, `MINI_APP_URL`, `SITE_ORIGINS`. `WEBAPP_URL`/`MINI_APP_URL` — полный HTTPS URL GitHub Pages, `SITE_ORIGINS` — `https://ВАШ_АККАУНТ.github.io` (дополнительные домены перечисляются через запятую).
3. После выдачи Render URL укажите его как GitHub Actions variable `WAREX_API_BASE_URL`, чтобы workflow собрал Pages с правильным API адресом. Перезапустите workflow.
4. На постоянном сервере запустите бота командой `python bot.py` с теми же `BOT_TOKEN`, `ADMIN_ID`, `WEBAPP_URL`, `SUPPORT_USERNAME`. Его можно запустить на выбранном постоянном хостинге как отдельный worker/службу. Не запускайте два polling процесса с одним токеном.

Для PostgreSQL задайте `DATABASE_URL` в формате SQLAlchemy, например `postgresql+psycopg://...`, и добавьте драйвер `psycopg[binary]` в окружение. При переходе с SQLite выполните резервное копирование/миграцию данных; автоматическую миграцию SQLite → PostgreSQL приложение не выполняет.

## Заказы и оплата

Создание заказа не переводит деньги и не подтверждает оплату. Заказ резервирует одну единицу подарка до отмены или подтверждения. Статус «Оплата подтверждена» доступен только владельцу, требует явного подтверждения в панели и списывает единицу остатка ровно один раз. При отмене резерв освобождается. После смены статуса бот отправляет сообщение покупателю; каждому новому заказу он отправляет владельцу уведомление с кнопкой перехода к заказу. Для уведомления пользователь предварительно должен нажать `/start` у бота.

Платёжный провайдер/приём денег не подключён, так как исходные материалы не содержали платёжных реквизитов или провайдера. Используйте статус подтверждения только после фактической ручной проверки зачисления; нажатие покупателем кнопки этого не делает. Внешняя передача подарка выполняется владельцем вручную и отмечается статусом «Выполнен».

## API и приватность

- `GET /api/products` — активный каталог; не раскрывает Telegram данные.
- `POST /api/orders`, `GET /api/orders/mine` — заказы текущего пользователя по валидной Telegram initData.
- `/api/admin/*` — всегда проверяет HMAC initData с серверным `BOT_TOKEN` и равенство Telegram ID к `ADMIN_ID`.
- Покупатель видит только свои заказы. Количество активных заявок резервирует товар. Повторная отправка одного idempotency key не создаёт дубликат.
- Загруженные фотографии проверяются, приводятся к WebP, ограничены 5 МБ и сохраняются в `UPLOAD_DIR`.
- Реквизиты оплаты не содержатся в публичном HTML. Не сообщайте токен бота и не подтверждайте оплату по скриншоту без проверки фактического зачисления.
