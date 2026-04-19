# IT-Start Bot / Core API

Монорепо для Telegram-бота (aiogram 3) и backend админки (FastAPI) с общим доменным слоем.

## Структура

- `src/itstart_domain` — общие доменные модели и enum’ы.
- `src/itstart_core_api` — FastAPI-приложение админки и внутренних API.
- `src/itstart_tg_bot` — Telegram-бот.
- `docs/` — проектная документация (ТЗ, устав, схема БД).

## Быстрый старт

1. Создать `.env` на основе `.env.example` (DSN по умолчанию: `postgresql+asyncpg://itstart:itstart@localhost:5432/itstart`).
2. Установить зависимости: `poetry install` (Python 3.10+) — создаст изолированный venv.
3. Применить миграции: `alembic upgrade head` (используется DSN из `alembic.ini` или переменная `POSTGRES_DSN`).
4. Запустить API: `poetry run itstart-core-api`.
5. Запустить бота: `poetry run itstart-tg-bot` (перед стартом проверяет подключение к БД).

## Docker

Все сервисы стека (`core-api`, `tg-bot`, `celery-worker`, `celery-beat`, `admin`, `proxy`) подтянутся как готовые образы из DockerHub (`munirsunchalyaev/itstart-*:latest`), собирать локально не нужно.

```bash
cp .env.example .env              # заполнить BOT_TOKEN, SECRET_KEY и пр.
docker compose --env-file .env up -d
```

- Переменные берутся из `.env` (DSN по умолчанию смотрят на контейнеры `db`, `redis`).
- Миграции применяются автоматически при старте `core-api`.
- Для включения SSH‑прокси к Telegram (только там, где `api.telegram.org` недоступен) добавить в `.env` `COMPOSE_PROFILES=proxy` и заполнить `PROXY_SSH_HOST` / `PROXY_SSH_USER` / `PROXY_KEY_FILE`.
- Обновить до последних образов без пересборки: `docker compose pull && docker compose up -d`.
- Пересобрать образы локально (когда правишь код): `docker build -t munirsunchalyaev/itstart-core:latest -f Dockerfile.core .` (аналогично для `Dockerfile.bot`, `Dockerfile.admin`, `Dockerfile.proxy`).

## Качество

- black + isort + ruff + mypy (pre-commit настроен).
- Полные type hints обязательны.
