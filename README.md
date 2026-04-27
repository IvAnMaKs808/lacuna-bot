# LACUNA Bot

Telegram-бот записи в студию маникюра LACUNA. Часть портфолио [makstheonly.ru](https://makstheonly.ru/portfolio/5/).

**Живой бот:** [@lacuna_studio_bot](https://t.me/lacuna_studio_bot)

## Что делает

- Воронка записи в 6 шагов: услуга → день → время → имя → телефон → подтверждение.
- 6 услуг с разной длительностью (60–150 мин), расписание Пн–Сб 10:00–20:00.
- Проверка пересечений по времени — двое не запишутся на один слот.
- Уведомление админа в личный чат при каждой новой заявке.
- Авто-напоминание клиенту за 24 часа до визита.
- Команды: `/start`, `/отменить`, `/admin <secret>`.

## Стек

- Python 3.12
- [aiogram 3.13](https://docs.aiogram.dev/) — Telegram Bot API
- SQLite (через `sqlite3` из stdlib) — хранение записей
- [APScheduler 3.10](https://apscheduler.readthedocs.io/) — авто-напоминания
- FastAPI — тонкий обёрточный health-endpoint

## Локальный запуск

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e .

export BOT_TOKEN="ваш_токен_от_BotFather"
export ADMIN_SECRET="секретное_слово_для_/admin"
export DB_PATH="./data.db"

python bot.py
```

После старта откройте бот в Telegram, отправьте `/start`, потом `/admin <secret>` чтобы зарегистрировать себя как админ.

## Структура

```
bot.py            — весь бот в одном файле (~530 строк)
main.py           — FastAPI-обёртка для деплоя (Fly.io, Render и т.п.)
pyproject.toml    — зависимости
.env.example      — пример env-файла
```

## Деплой

Бот запускается одним процессом, не требует БД-сервера. Подходит любая площадка с поддержкой long-running Python-процесса:

- **Fly.io** — рекомендуется, нужен volume для `/data/app.db`.
- **Render.com** — Background Worker tier.
- **Свой VPS** — `systemd` unit + `python bot.py`.

Для Fly.io:
```bash
fly launch  # сгенерит Dockerfile + fly.toml
fly secrets set BOT_TOKEN=... ADMIN_SECRET=...
fly volumes create data --size 1
fly deploy
```

## Адаптация под другой бизнес

Поменять под барбершоп, СПА, репетитора и т.д. — это правка двух структур в `bot.py`:

1. `SERVICES` — список услуг с ценами и длительностью.
2. `SALON` — название, адрес, телефон, часы работы.

Остальное (FSM-сценарий, проверка слотов, напоминания, админ-уведомления) — универсально.

## Лицензия

Используется как пример работы. Если хотите такого же бота под свой бизнес — пишите [@makstheonly](https://t.me/makstheonly).
