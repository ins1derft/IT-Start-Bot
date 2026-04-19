# CR‑0001 — Актуальность публикаций и cron‑расписание рассылок

Статус: Proposed  
Дата: 2026‑04‑18  
Автор: backend team  
Связанные документы: `docs/roadmap.md` (этапы 4, 6), `docs/gaps.md` (GAP‑014, GAP‑018), `docs/ТЗ. Агенты-парсеры.docx`, `docs/ТЗ. ТГ бот и канал.docx`

---

## 1. Проблема

Пользователи жалуются на две вещи:

1. **Неактуальные публикации.** Бот (`/jobs`, `/internships`, `/conferences`, `/contests`) и канал показывают вакансии, которые уже закрыты на источнике или дедлайн которых прошёл. Нет даты публикации и сортировки по свежести.
2. **Рассылка идёт «пулеметом».** Нет возможности задать «присылать собранный дайджест каждый вторник в 10:00 МСК» — настроить можно только `interval_minutes`, и рассылка выполняется в UTC.

Обе проблемы снижают доверие к боту и заваливают канал неактуальным контентом.

---

## 2. Корневые причины (код на момент написания)

### 2.1 Актуальность публикаций

- **`deadline_at` теряется в pipeline парсеров.** Модель `Publication` поддерживает `deadline_at` (`src/itstart_core_api/models.py:39`), но `_normalize_item` (`src/itstart_core_api/parsing_service.py:68`) не читает это поле из JSON, и `_ingest_items` (`src/itstart_core_api/parsing_service.py:198`) создаёт запись без него.  
  Последствие: `internships_parser.py:122` уже кладёт `deadline_at` в выдачу — но оно молча выбрасывается.
- **Парсеры в основном не извлекают дедлайн/дату окончания.** `tbank_parser.py:155`, `vk_parser.py`, `nastachku_parser.py`, `podlodka_parser.py` — не возвращают `deadline_at`. Только `internships_parser` (habr/career) — возвращает `unpublished_at`.
- **Нет механизма «вакансия закрыта на источнике».** Отсутствует поле `is_closed`/`closed_at`, нет отслеживания «видна в последнем прогоне парсера». `cleanup_old_publications` удаляет по `created_at < now - 90d` (`src/itstart_core_api/tasks.py:196`) — снятая с сайта вакансия остаётся в базе до 90 дней.
- **Поиск в боте не фильтрует по актуальности.** `search_publications` (`src/itstart_tg_bot/service.py:178`) фильтрует только `is_declined=False`. Ни `deadline_at >= now`, ни `status != 'sent_closed'`, ни «свежесть». Сортировка по `created_at` (время парсинга), а не `vacancy_created_at` (время публикации на источнике).
- **Рассылка (`send_publications`) тоже не фильтрует закрытые/просроченные** (`src/itstart_core_api/tasks.py:131`).
- **В сообщении не видно даты публикации.** `_format_publication` (`src/itstart_core_api/tasks.py:29`) показывает только `deadline` (и то — `.date()` без явного подписа).

### 2.2 Cron‑расписание

- **Модель `PublicationSchedule` хранит только `interval_minutes` и `start_time`** (`src/itstart_core_api/models.py:149`). Cron‑полей нет.
- **`PublicationScheduler._refresh_from_db`** строит `datetime.timedelta(minutes=row.interval_minutes)` (`src/itstart_core_api/celery_app.py:130`) — нет пути к `celery.schedules.crontab`.
- **Celery в UTC**: `timezone="UTC", enable_utc=True` (`src/itstart_core_api/celery_app.py:169`). Для «вторника 10:00 МСК» нужна поддержка TZ.
- **API и UI принимают только `*_interval_minutes`** (`src/itstart_core_api/schedule.py:57`, `src/itstart_admin/src/pages/schedule/*`).

---

## 3. Предлагаемое решение

Работа разбита на три этапа. Каждый этап самостоятельно ценен и деплоится отдельно.

### Этап A. Актуальность: дедлайны и фильтрация (≈ 2–3 дня)

**A.1. Схема БД (alembic `0010_publication_freshness`).**
- `publication`: новые столбцы `is_closed BOOL NOT NULL DEFAULT FALSE`, `closed_at TIMESTAMP NULL`, `last_seen_at TIMESTAMP NULL` (для отслеживания «видна в последнем прогоне парсера»).
- Индекс `idx_publication_active (type, is_closed, deadline_at)` для быстрой выборки в боте.

**A.2. Pipeline парсеров (`parsing_service.py`).**
- В `_normalize_item` добавить чтение `deadline_at` из raw JSON через `_parse_datetime`; положить в `NormalizedItem`.
- В `_ingest_items`:
  - При создании `Publication` прокидывать `deadline_at`; ставить `last_seen_at = now`.
  - Если публикация уже есть (дубль) — не скипать полностью, а обновлять `last_seen_at` и при изменившемся `deadline_at` обновлять его.
- Вернуть в результат `_ingest_items` список URL'ов, увиденных в этом прогоне (для шага A.3).

**A.3. Авто‑закрытие снятых с источника.**
- Новая Celery‑задача `mark_stale_publications` (раз в сутки):
  - Для каждого парсера: если с `last_seen_at` прошло > `stale_threshold_days` (конфиг, default 14) и публикация ещё `is_closed = FALSE` → ставим `is_closed = TRUE`, `closed_at = now`.
- Альтернатива (проще, но резче): при каждом успешном прогоне парсера закрывать публикации этого `source_id`, которых нет в свежей выдаче — **оставляем для этапа B**, потому что требует изменений в парсерах (`list_all` vs `list_new`).

**A.4. Парсеры — извлечение дедлайна где возможно.**
- `tbank_parser.py`: в `fetch_api_page` API возвращает `publicationEndDate`/`unpublishDate` (нужно проверить) → положить в `deadline_at`. Если нет — парсить из описания регэкспом «до DD.MM.YYYY».
- `vk_parser.py`: проверить наличие `publishedUntil`/`deadline` в HTML карточки.
- `nastachku_parser.py`, `podlodka_parser.py`: конференции/хакатоны — как правило у события есть `event_date` / регистрация до. Использовать как `deadline_at`.
- `internships_parser.py`: уже корректно — только нужно, чтобы pipeline его наконец сохранял (см. A.2).

**A.5. Фильтрация в боте и рассылке.**
- `search_publications` (`src/itstart_tg_bot/service.py`):
  ```sql
  WHERE type = :t
    AND is_declined = FALSE
    AND is_closed = FALSE
    AND (deadline_at IS NULL OR deadline_at >= now())
  ORDER BY COALESCE(vacancy_created_at, created_at) DESC
  LIMIT 10
  ```
- `send_publications` (`src/itstart_core_api/tasks.py`): те же доп. фильтры.
- `send_deadline_reminders`: без изменений (и так фильтрует по `deadline_at`).

**A.6. Формат сообщения.**
- `_format_publication`: добавить «📅 Опубликовано: DD.MM.YYYY» из `vacancy_created_at`; «⏰ Дедлайн: DD.MM.YYYY» с подписью.
- В боте выдача `/jobs`: префикс `1/10`, `2/10` + краткий счётчик в заголовке.

**A.7. Тесты.**
- `tests/test_parsers.py`: нормализация `deadline_at`, обновление `last_seen_at` для дубля.
- `tests/test_bot_service.py`: `search_publications` не возвращает просроченные/закрытые.
- `tests/test_tasks.py`: `send_publications` пропускает закрытые; `mark_stale_publications` корректно помечает.

### Этап B. Cron‑расписание рассылок (≈ 2 дня)

**B.1. Схема БД (alembic `0011_publication_schedule_cron`).**
- Расширить `publication_schedule`:
  - `schedule_kind` `TEXT NOT NULL DEFAULT 'interval'` (enum‑like: `interval` | `cron`).
  - `cron_minute TEXT NULL` (например `0`), `cron_hour TEXT` (`10`), `cron_day_of_week TEXT` (`tue`), `cron_day_of_month TEXT` (`*`), `cron_month_of_year TEXT` (`*`).
  - `timezone TEXT NOT NULL DEFAULT 'Europe/Moscow'`.
  - `interval_minutes` остаётся, становится nullable при `schedule_kind='cron'`.
- Хранение как пять полей (а не cron‑строкой) потому что `celery.schedules.crontab` принимает их напрямую, и UI проще валидировать.

**B.2. `PublicationScheduler._refresh_from_db` (`src/itstart_core_api/celery_app.py`).**
- При `schedule_kind == 'cron'` использовать:
  ```python
  from celery.schedules import crontab
  schedule = crontab(
      minute=row.cron_minute or '0',
      hour=row.cron_hour or '*',
      day_of_week=row.cron_day_of_week or '*',
      day_of_month=row.cron_day_of_month or '*',
      month_of_year=row.cron_month_of_year or '*',
  )
  ```
- `timezone` из строки: переключиться на `timezone="Europe/Moscow"` в celery‑конфиге **по умолчанию** и переопределять через env `CELERY_TIMEZONE`. Crontab timezone‑aware автоматически.
- Если одна запись — cron, другая — interval, обе корректно сосуществуют.

**B.3. API (`src/itstart_core_api/schedule.py`).**
- `PublicationScheduleRead` / `PublicationScheduleUpdate` (в `schemas.py`): добавить поля `schedule_kind`, `cron_minute`, `cron_hour`, `cron_day_of_week`, `cron_day_of_month`, `cron_month_of_year`, `timezone`.
- Валидация: при `schedule_kind='cron'` хотя бы один из `cron_*` должен быть заполнен; при `interval` — `interval_minutes > 0`.
- Default‑сидирование в `_ensure_defaults`: оставить existing interval‑defaults; новые поля NULL.

**B.4. Admin UI (`src/itstart_admin/src/pages/schedule/*`).**
- Переключатель «Интервал / По расписанию (cron)» на строку типа.
- Для cron: удобный form‑builder «день недели», «час», «минута», «таймзона» (селект `Europe/Moscow` / `UTC` / …). Превью: «каждый вторник в 10:00 МСК».
- Запись сохраняется через PATCH.

**B.5. Поведение рассылки.**
- По ТЗ: один `send_publications(publication_type)` при срабатывании. Уже выбирает только `status in ('new','ready')`, поэтому при cron `TUE 10:00` раз в неделю уйдут все накопленные публикации. Это ок как digest, но нужно проверить:
  - Если публикаций за неделю 100+, отправка в канал 100 отдельных сообщений = спам/rate‑limit Telegram.
  - **Решение**: добавить `chunk_size` (конфиг, default 20) — в рамках одного запуска `send_publications` отправляем не больше N, остальные остаются `new` до следующего срабатывания. Или формируем многопостовой digest (один пост = до 10 публикаций). **Рекомендуется** chunk‑size — меньше инвазивности.
- `last_sent_at` на `publication_schedule` (опционально, для телеметрии/UI «последний запуск X, следующий Y»).

**B.6. Тесты.**
- `tests/test_schedule.py`: PATCH cron‑полей, валидация, defaults.
- `tests/test_parsing_service.py` или новый `test_celery_schedule.py`: `PublicationScheduler` строит crontab для cron‑записи (unit, без реального Celery beat — достаточно проверить `schedule` dict).

### Этап C. Наблюдаемость и UX (≈ 1 день, опционально)

- Admin SPA: колонка «Последний прогон / следующее срабатывание» на странице расписания; значок «сколько публикаций ждут отправки».
- Admin SPA: фильтр «только активные» на странице публикаций (по умолчанию включён), отдельная вкладка «Закрытые».
- Bot `/help`: обновить подсказку — «показываются только открытые вакансии».

---

## 4. Порядок работ (предлагаемый sprint)

1. A.1 (миграция) + A.2 (normalize/ingest) + A.5 (фильтры) — сразу закрывает 80% жалоб.
2. A.3 (auto‑close stale) + A.6 (формат сообщения).
3. A.4 (дедлайны в парсерах) — делается по одному источнику, можно частично.
4. B.1 + B.2 + B.3 (cron backend).
5. B.4 (UI) + B.5 (chunk‑size).
6. C (наблюдаемость).

Каждый шаг = отдельный PR. A‑этап можно выкатывать инкрементально (сначала миграция + фильтры, потом источники).

---

## 5. Риски и откатность

- **A.1 миграция добавляет колонки с default‑значениями** — безопасна, откатывается через `downgrade`.
- **A.3 `mark_stale_publications` может ложно закрыть вакансию**, если источник временно недоступен. Митигация: порог `stale_threshold_days=14` + проверка, что у парсера за этот период были успешные прогоны (`parsing_result.success`).
- **A.4 парсинг дедлайна из описания регэкспом** — хрупко для tbank/vk. Решение: не валить ингест при неудаче парсинга даты — просто оставить `deadline_at=NULL` (поведение по умолчанию совместимо).
- **B.1 миграция `publication_schedule`** — nullable поля, обратно совместимо.
- **B.2 смена таймзоны Celery** — если уже есть работающие планы в UTC, «мигрировать» их в MSK при первом старте: static‑расписания в `_build_beat_schedule` остаются в timedelta (независимы от TZ), dynamic — через cron (TZ‑aware). Проверить unit‑тестом.
- **B.5 chunk‑size** — если пропустить, внезапная digest‑рассылка из 500 публикаций порвёт rate‑limit Telegram (30 msg/s).

---

## 6. Затрагиваемые файлы (ориентировочно)

- `alembic/versions/0010_publication_freshness.py` (новый)
- `alembic/versions/0011_publication_schedule_cron.py` (новый)
- `src/itstart_core_api/models.py` — `Publication.is_closed/closed_at/last_seen_at`; `PublicationSchedule.schedule_kind/cron_*/timezone`.
- `src/itstart_core_api/schemas.py` — Pydantic схемы.
- `src/itstart_core_api/parsing_service.py` — `_normalize_item`, `_ingest_items`.
- `src/itstart_core_api/tasks.py` — `send_publications`, новая `mark_stale_publications`, формат.
- `src/itstart_core_api/celery_app.py` — cron‑ветка в `PublicationScheduler`, TZ.
- `src/itstart_core_api/schedule.py` — API.
- `src/itstart_tg_bot/service.py` — `search_publications`.
- `src/itstart_admin/src/pages/schedule/*`, `src/itstart_admin/src/components/schedule/*`, hooks/types — UI.
- `parsers/{tbank,vk,nastachku,podlodka}_parser.py` — извлечение `deadline_at`.
- Тесты: `tests/test_parsers.py`, `tests/test_bot_service.py`, `tests/test_tasks.py`, `tests/test_schedule.py`.

---

## 7. Критерии приёмки

- В боте `/jobs` не показывает публикации с `deadline_at < now` или `is_closed = TRUE`.
- Сортировка в выдаче — по дате публикации на источнике (`vacancy_created_at`) от новых к старым.
- В каждом сообщении видна дата публикации и дедлайн (если есть).
- В админке можно настроить: «рассылка jobs каждый вторник 10:00 MSK»; после сохранения Celery beat подхватывает без рестарта (существующий `PublicationScheduler` это умеет).
- Ежесуточная задача помечает снятые с источника вакансии `is_closed=TRUE` в разумный срок (≤ 14 дней).
- Все существующие тесты зелёные; coverage не падает ниже 80%.
