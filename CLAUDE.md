# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Монорепо IT-Start: FastAPI core API (админка), aiogram 3 Telegram-бот, React admin SPA, общий доменный слой, Celery (worker + beat), Postgres, Redis. Управляет агрегацией/модерацией/рассылкой публикаций (jobs / internships / conferences / contests).

Основная документация и статус — `docs/roadmap.md`, `docs/gaps.md`, ТЗ в `docs/*.docx`, `docs/openapi.json`.

## Common commands

Python (Poetry, `python = ^3.10`):
- `poetry install` — установка зависимостей.
- `make test` / `poetry run pytest` — все тесты; CI требует `--cov-fail-under=80`.
- `poetry run pytest tests/test_publications_api.py::test_name -x` — один тест.
- `make lint` / `poetry run ruff check .` — линт.
- `poetry run black --check src tests` + `poetry run isort --check-only src tests` + `poetry run mypy src` — как в CI (`.github/workflows/ci.yml`).
- `poetry run itstart-core-api` — запуск FastAPI (`uvicorn` через `itstart_core_api.main:run`).
- `poetry run itstart-tg-bot` — запуск бота (перед стартом проверяет DB).

Миграции:
- `alembic upgrade head` — применение (использует `POSTGRES_DSN`). При docker-compose выполняется автоматически через `docker/entrypoint_core.sh`.
- `alembic revision -m "..." --autogenerate` — новая миграция (версии в `alembic/versions/`).

Docker:
- `make up` / `docker compose up --build -d` — весь стек: db, redis, core-api, tg-bot, celery-worker, celery-beat, admin. `.env` обязателен (см. `.env.example`).
- **Опциональный SSH-прокси для Telegram** (см. `docs/adr/0003-network-proxy-service.md`). Активируется профилем compose:
  ```
  COMPOSE_PROFILES=proxy
  TELEGRAM_PROXY_URL=http://proxy:8888
  PROXY_SSH_USER=root
  PROXY_SSH_HOST=<ip>
  PROXY_KEY_FILE=./secrets/itstart_proxy_key   # приватный SSH-ключ, должен быть добавлен в authorized_keys на удалённом сервере
  ```
  Без профиля сервис `proxy` не стартует; `tg-bot` идёт напрямую (или продолжает использовать `BOT_PROXY_URL` из `.env` как legacy-fallback). Переменная `BOT_PROXY_URL` остаётся для обратной совместимости — код читает `TELEGRAM_PROXY_URL` с fallback на `BOT_PROXY_URL`.

Frontend (`src/itstart_admin`):
- `cd src/itstart_admin && npm install`
- `npm run dev` (Vite, :5173), `npm run build`, `npm run lint`.
- Переменная сборки: `VITE_API_URL` (в Docker по умолчанию `/api`, проксируется nginx в `nginx.conf`).

## Architecture

**Доменный слой — source of truth.** `src/itstart_domain/models.py` содержит Pydantic-модели и enum'ы (`PublicationType`, `TagCategory`, `ParserType`, `AdminRole`). Все сервисы импортируют enum'ы отсюда; изменение домена = изменение миграции + schemas + repositories. Кастомный `StrEnum` определён в этом же файле (замена `enum.StrEnum` для 3.10).

**Core API (`src/itstart_core_api`)** — FastAPI, собирается в `main.create_app()`:
- `main.py` также держит startup-хуки: сидит тэги (`seed_tags`), дефолтного админа (из `ADMIN_DEFAULT_*`) и 5 парсеров (tbank, vk, nastachku, podlodka, internships). Изменения в списке сидируемых парсеров = правка `main.py`.
- `repositories.py` — async SQLAlchemy 2.0 репозитории; все query через них.
- `models.py` — SQLAlchemy модели (отдельно от Pydantic-доменa!).
- `schemas.py` — Pydantic-схемы API (read/write).
- `auth.py` — JWT (python-jose), Argon2 пароли (passlib), TOTP (pyotp), rate-limit на `/auth/login` через `rate_limiter.py` (Redis).
- `crypto.py` — PGP (python-gnupg / pgpy) для `contact_info_encrypted`.
- `celery_app.py` — **динамический beat-scheduler (`PublicationScheduler`)**: каждый tick подтягивает активные строки `publication_schedule` из БД и пересобирает расписание без рестарта. Static-задачи (`send_deadline_reminders`, `cleanup_old_publications`, `run_parsers`) добавляются всегда. При правке бит-расписания не нужно перезапускать сервис — достаточно CRUD через `/admin/schedule`.
- `parsing_service.py` — запускает парсеры как **внешние процессы** по `Parser.executable_file_path` (shlex.split), читает stdout как JSON-линии, нормализует, дедупит (URL + title+company+date), автотегирует (поиск подстрок по словарю из БД), пишет `parsing_result`. Ретраи 15/45 мин при ошибках, логирование в Sentry.
- `tasks.py` — Celery задачи: `send_publications(publication_type)` (фильтрует по типу; `[UPD]` префикс для `is_edited`), `send_deadline_reminders` (уважает `deadline_reminder` флаг), `cleanup_old_publications` (>90 дней), `run_parsers`.
- `config.py` — Pydantic Settings; DSN'ы по умолчанию смотрят на контейнеры `db`/`redis`.

**Парсеры (`parsers/*.py`)** — самостоятельные CLI-скрипты:
- `hh_parser.py` — **основной** источник вакансий, ходит по `hh.ru/search/vacancy?employer_id=X` и достаёт `datePosted`/`validThrough` из `application/ld+json` микроразметки `JobPosting`. Сидируется по одному Parser-строке на каждый `employer_id` из env `HH_EMPLOYER_IDS` (CSV). См. `docs/cr/0002-publication-freshness.md` A.3/A.4.
- `tbank_parser.py`, `vk_parser.py` — **отключены в default-сиде** (`is_active=false`): их API не возвращает `vacancy_created_at`, используются как fallback только после ручной починки (PR-5 через DevTools или Playwright).
- `nastachku_parser.py`, `podlodka_parser.py` — конференции (Podlodka с эвристикой года).
- `internships_parser.py` — стажировки (habr career / hh.ru).
- `sentry_service.py` — общий логгер.

Вызываются `parsing_service` через команду из `Parser.executable_file_path` (`python3 parsers/<name>.py --output -`). Stdout = JSON-элементы; новый источник = скрипт + строка в сиде `main.py` (или новая строка в БД через `/admin/parsers`).

**Telegram bot (`src/itstart_tg_bot`)** — aiogram 3, Dispatcher + FSM (сейчас **MemoryStorage**; миграция на Redis — открытый GAP-017). `bot.py` содержит `MAIN_MENU` reply-keyboard, хендлеры команд (`/start /help /subscribe /unsubscribe /preferences /jobs /internships /conferences /contests`), FSM для мастера подписки (choose_types → occupation → platform → extra). Блокировка пользователя (`my_chat_member`) вызывает `block_user` в `service.py`. Inline-кнопки и `/settings` — не реализованы (GAP-015/016).

**Admin SPA (`src/itstart_admin`)** — React 18 + Vite + TS + shadcn/ui + Tailwind + React Query + ky. Роутинг в `src/router/index.tsx`, гвард по ролям там же (moderator видит только публикации). `VITE_API_URL` — build-time, при смене пересобрать образ. Детали в `src/itstart_admin/README.md`.

**Контейнеры:**
- `Dockerfile.core` — общий образ для `core-api`, `celery-worker`, `celery-beat`; содержит `parsers/` и `alembic/`. `entrypoint_core.sh` выполняет `alembic upgrade head` перед стартом API.
- `Dockerfile.bot` — бот.
- `Dockerfile.admin` — multi-stage, Vite build → nginx с `src/itstart_admin/nginx.conf` (проксирует `/api` и `/openapi.json` в `core-api:8000`).

## Conventions & gotchas

- **Python 3.10**: не используйте 3.11+ синтаксис (`typing.Self`, `enum.StrEnum`, match-exhaustiveness). `from __future__ import annotations` — стандарт в большинстве модулей.
- **Async везде**: SQLAlchemy async (`asyncpg`), aiogram async, Celery задачи обёрнуты `asyncio.run(...)` в `celery_app.py`.
- **Тесты** используют `sqlite+aiosqlite:///:memory:` (см. `tests/conftest.py`); не все PG-специфичные запросы сработают — проверяйте при написании нового кода с сложным SQL.
- **Coverage** считается по `src/` c `omit` в `pyproject.toml` (main/celery_app/export/tag_seed/admin_users/bot/db исключены). CI падает ниже 80%.
- **line-length = 100** (black/isort/ruff). Ruff select: `E, F, I, B, UP`; игнор: `E501, B008, B904`.
- **Dependency overrides**: `app.state.session_maker` — фабрика сессий; новые роутеры подключают через `dependencies.py` (`get_session`).
- **Сидирование идемпотентно**: проверяет `get_by_username` / `source_name` перед созданием. При добавлении нового парсера обязательно реплицировать эту логику. Для `hh_parser.py` сидирование делается в цикле по `settings.hh_employer_ids` — `source_name=f"hh-{employer_id}"` уникален на employer.
- **`publication_type` в Celery kwargs** — строка (не enum) из-за JSON serializer; при добавлении нового типа обновите `PublicationType` + миграцию enum (`20251209_0008_*`) + обработку в `tasks.py`.
- **Frontend и backend** связаны через `docs/openapi.json` (фиксируется в репо) — при изменении схем API обновляйте этот файл.

## Working with gaps / roadmap

Перед планированием новой фичи проверить `docs/gaps.md` (snapshot 2025-12-12) и `docs/roadmap.md`. Типичные открытые пункты на момент написания этого файла: 2FA recovery codes, VPN enforcement на всём API, пагинация публикаций, PATCH всех полей включая теги, `[UPD]` при повторной рассылке, `/settings` в боте, Redis FSM, Google Sheets экспорт, enforcement ролей на `/admin/tags`. Статус мог измениться — сверяйтесь с `git log` и текущим кодом, а не только с snapshot'ом.
