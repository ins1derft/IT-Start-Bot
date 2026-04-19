# CR‑0002 — Свежесть публикаций по возрасту источника и per‑user фильтр

Статус: Proposed  
Дата: 2026‑04‑19  
Автор: backend team  
Связанные документы: `docs/cr/0001-publications-freshness-and-schedule.md`, `docs/roadmap.md`, `docs/gaps.md`, `docs/ТЗ. Агенты-парсеры.docx`

---

## 1. Проблема

Пользователь видит в боте/канале вакансии **2023–2024 годов**, хотя ожидает только актуальные. Жалоба: «актуальность должен устанавливать сам пользователь — за текущий день, 3 дня, неделю, 2 недели, месяц, 3 месяца».

CR‑0001 закрыл соседнюю проблему — *закрытые и просроченные* публикации (через `deadline_at`, `is_closed`, `last_seen_at`). Этот CR — про другое: **возраст публикации на источнике** (`vacancy_created_at`) и настраиваемое окно свежести для подписчика. Вакансия может быть не закрыта и без дедлайна, но быть опубликованной год назад — пользователь не хочет её видеть.

---

## 2. Корневые причины (код на момент написания)

### 2.1 Парсеры не отдают реальную дату публикации

- **`tbank_parser.py:161`**: `vacancy_created_at: None` — поле жёстко null, из ответа API не извлекается (хотя в ответе есть `publishedAt` / эквивалент).
- **`vk_parser.py:146`**: `vacancy_created_at: None` — то же самое (у поста VK есть `date`, unix timestamp).
- **`podlodka_parser.py:74`**: использует `datetime.now().year` для парсинга даты мероприятия — если событие прошло в 2024, в БД появляется запись с "2024‑XX‑YY" даже при парсинге в 2026.
- **`nastachku_parser.py:98-110`**: парсит из текста, работает, но плохо устойчив к старым/необычным форматам.
- **`internships_parser.py:110`**: использует `published_at` из API корректно.

### 2.2 Нормализация молча "омолаживает" старую публикацию

- **`src/itstart_core_api/parsing_service.py:83`**: `vacancy_created_at = _parse_datetime(raw.get("vacancy_created_at"), created_at)` — при `None` fallback на `created_at` (= "когда мы спарсили"). Публикация 2023 года, парсер которой не достаёт даты, попадает в БД со сегодняшней датой.

### 2.3 Нет hard cut по возрасту

- **`_ingest_items` (`parsing_service.py:175-218`)** принимает любой возраст: валидация только по обязательным текстовым полям.
- **`cleanup_old_publications` (`tasks.py:196`)** удаляет по `created_at`, а не по `vacancy_created_at` — значит вакансия может сидеть в БД годами, если её парсер периодически «подновляет».

### 2.4 Нет per‑user окна свежести

- **`TgUserSubscription` (`src/itstart_core_api/models.py:100-116`)** содержит только `deadline_reminder: bool`.
- Нет поля `freshness` / `max_age_days`, нет шага в FSM подписки (`src/itstart_tg_bot/bot.py:83-87`: `choose_types → occupation → platform → extra`).

### 2.5 Рассылка и поиск не фильтруют по возрасту

- **`send_publications` (`tasks.py:131-136`)** берёт `status in ('new','ready')` без учёта `vacancy_created_at`.
- **`search_publications` в боте** (`src/itstart_tg_bot/service.py:178`, упомянут в CR‑0001) — так же.

---

## 3. Предлагаемое решение

Три слоя защиты: фиксим источник данных, режем хард‑кап в ingestion, даём пользователю настраивать окно.

### Слой A. Реальная `vacancy_created_at` из источников (разный объём работы по источникам)

Живая проверка (2026‑04‑19) показала, что доступность даты на источниках **разная**; часть парсеров требует отдельного исследования.

**A.1. `nastachku_parser.py` — без изменений.** Regex уже требует 4‑значный год (`r"(\d{1,2})(?:\s*[-–]\s*\d{1,2})?\s+([а-яё]+)\s+(\d{4})"`), парсит корректно.

**A.2. `podlodka_parser.py` — добавить эвристику «если день уже прошёл → следующий год».** На странице (Tilda) `.t513__time` содержит только «день+месяц» без года. Раздел с прошедшими конференциями отсутствует — все карточки это анонсы будущих событий:

```python
now = datetime.now(timezone.utc)
try:
    dt = datetime(year=now.year, month=month, day=int(day), tzinfo=timezone.utc)
    if dt.date() < now.date():
        dt = dt.replace(year=now.year + 1)
    event_iso = dt.isoformat()
except ValueError:
    event_iso = None
```

**A.3/A.4. TBank и VK — заменены на `hh_parser.py` с фильтром по `employer_id`.**

Разведка 2026‑04‑19 показала, что ни tbank.ru, ни team.vk.company не выставляют `vacancy_created_at` в публичном HTML/API:

- TBank API `/pfpjobs/papi/getVacancies` — `publishedAt` отсутствует; `getVacancy*` → 404/405; detail URL редиректит в каталог.
- VK team.vk.company/vacancy/* — клиентский рендер без JSON‑LD и без `__NEXT_DATA__`.

Решение: **вместо патча сломанных source‑specific парсеров используется единый `parsers/hh_parser.py`** с фильтрацией по `employer_id`. hh.ru на каждой detail‑странице отдаёт `application/ld+json` с микроразметкой `JobPosting`, откуда парсер достаёт:

- `title`, `description` (HTML → текст), `hiringOrganization.name` → `company`, `jobLocation.address.addressLocality` → город (не используется сейчас, задел);
- `datePosted` → `vacancy_created_at` (ISO‑8601 с таймзоной);
- `validThrough` → `deadline_at`.

**Сидирование** (`src/itstart_core_api/main.py`): при старте API для каждого `employer_id` из env `HH_EMPLOYER_IDS` создаётся отдельная строка `Parser` с `source_name=hh-<id>`, `executable_file_path=python3 parsers/hh_parser.py --employer <id> --output -`, интервал 180 минут.

**Default set:** `HH_EMPLOYER_IDS=78638,15478,1740` (TBank, VK, Яндекс). Добавление/удаление компании — или правкой env и рестартом core-api, или напрямую через `/admin/parsers` в админке.

**Legacy `tbank_parser.py` / `vk_parser.py`** остаются в репо, но сидируются с `is_active=False`. Включать обратно — только если кто-то починит источник даты (DevTools HAR / Playwright‑рендер); до тех пор они дублировали бы работу `hh_parser.py` без добавленной ценности.

**Ограничения и риски:**

- hh.ru — не единственный источник вакансий для этих компаний; карьерный сайт TBank/VK может выкладывать часть позиций только там. Чтобы это обнаружить и при необходимости восстановить tbank/vk — оставляем их скрипты.
- `api.hh.ru` блокирует зарубежные IP; парсер идёт по публичному `hh.ru/search/vacancy`, который работает, но может потребовать прокси при разворачивании стека за пределами РФ. Используется `trust_env=True` в `requests.Session`, так что при `HTTPS_PROXY=http://proxy:8888` в environment контейнера `celery-worker` парсер уйдёт через proxy (см. ADR‑0003).
- hh.ru не возвращает `validThrough` без `validThrough`‑поля — иногда он отсутствует, тогда `deadline_at=null` (это корректно для `Publication`).

После стабилизации — переключить `PUBLICATION_ACCEPT_MISSING_DATE=false`: hh‑парсер всегда отдаёт дату, fallback уже не нужен.

**A.5. `internships_parser.py` — без изменений.** Уже отдаёт `vacancy_created_at` из API.

### Слой B. Hard cut в ingestion (≈ 0.5 дня)

**B.1. Конфиг.** В `src/itstart_core_api/config.py`:
```python
publication_max_age_days: int = Field(90, validation_alias="PUBLICATION_MAX_AGE_DAYS")
```

**B.2. Фильтр в `_ingest_items`** (`parsing_service.py`):
```python
age_limit = datetime.timedelta(days=settings.publication_max_age_days)
if (now - normalized.vacancy_created_at) > age_limit:
    logger.info("skip stale publication", extra={"url": normalized.url, "age_days": (now - normalized.vacancy_created_at).days})
    continue
```

**B.3. Что делать с `vacancy_created_at is None`** (парсер ещё не починен или не нашёл дату).

Решение: **feature flag `PUBLICATION_ACCEPT_MISSING_DATE`** в `config.py`:

```python
publication_accept_missing_date: bool = Field(True, validation_alias="PUBLICATION_ACCEPT_MISSING_DATE")
```

Default `True` на переходный период (tbank/vk ещё не отдают дату — без флага потеряем весь ingest этих источников). В `_ingest_items`:

```python
if normalized.vacancy_created_at is None:
    if not settings.publication_accept_missing_date:
        logger.info("skip publication without vacancy_created_at", extra={"url": normalized.url, "parser_id": str(parser.id)})
        continue
    logger.warning("accepting publication without real publish date", extra={"url": normalized.url, "parser_id": str(parser.id)})
```

При fallback (`None` принимается) — публикация не «омолаживается»: `vacancy_created_at` остаётся `NULL` в БД (колонку надо сделать nullable на уровне модели; сейчас она NOT NULL). Это требует:
- миграцию `0012_user_freshness` расширить: `ALTER TABLE publication ALTER COLUMN vacancy_created_at DROP NOT NULL;`
- при отсутствии даты рассылка и поиск применяют правило: `vacancy_created_at IS NULL` попадает в выдачу только если у подписки `freshness='all'`, иначе отфильтровывается (честнее — мы не знаем возраст).

После того как парсеры tbank/vk починены (см. A.3/A.4) — переключаем `PUBLICATION_ACCEPT_MISSING_DATE=false` в prod, потом удаляем флаг и возвращаем NOT NULL.

**B.4. Cleanup по правильной дате.** `cleanup_old_publications` (`tasks.py:196`): заменить `Publication.created_at < threshold` на `Publication.vacancy_created_at < threshold`. Default `days=90` оставить. Миграция старых записей не нужна — чистит по нарастанию.

### Слой C. Per‑user окно свежести (≈ 1–2 дня)

**C.1. Схема БД (alembic `0012_user_freshness`).**

```sql
ALTER TABLE tg_user_subscriptions
  ADD COLUMN freshness TEXT NOT NULL DEFAULT 'week';
```

Значения: `day` (1), `3d` (3), `week` (7), `2w` (14), `month` (30), `3m` (90), `all` (без ограничения). Храним как строку, маппинг в дни — в коде (см. C.2).

В доменном слое (`src/itstart_domain/models.py`):

```python
class FreshnessWindow(StrEnum):
    day = "day"
    three_days = "3d"
    week = "week"
    two_weeks = "2w"
    month = "month"
    three_months = "3m"
    all = "all"

FRESHNESS_DAYS: dict[FreshnessWindow, int | None] = {
    FreshnessWindow.day: 1,
    FreshnessWindow.three_days: 3,
    FreshnessWindow.week: 7,
    FreshnessWindow.two_weeks: 14,
    FreshnessWindow.month: 30,
    FreshnessWindow.three_months: 90,
    FreshnessWindow.all: None,
}
```

SQLAlchemy: `TgUserSubscription.freshness: Mapped[FreshnessWindow]`.

**C.2. FSM подписки.**

В `src/itstart_tg_bot/bot.py` текущие шаги `choose_types → occupation → platform → extra` → добавить шаг `choose_freshness` (в конце, после `extra`). 7 inline‑кнопок (день / 3 дня / неделя / 2 недели / месяц / 3 месяца / все). Выбранное значение пишется в каждую создаваемую `TgUserSubscription` (одно значение для всех выбранных типов публикаций; если нужна гранулярность «разный freshness на разные типы», UI усложняется — оставим на вторую итерацию).

**C.3. `/settings`.**

В CR‑0001 не предусмотрен; в `docs/gaps.md` есть GAP‑015 про `/settings`. Этот CR не берёт всю команду на себя, но описывает необходимый кусок: при открытии `/settings` показываем по каждой подписке кнопку текущего freshness и возможность сменить.

**C.4. Фильтр в рассылке и поиске.**

В `_eligible_subscriptions` (`tasks.py:55-86`) — добавить:
```python
age_days = FRESHNESS_DAYS.get(sub.freshness)
if age_days is not None:
    age = (datetime.datetime.utcnow() - pub.vacancy_created_at).days
    if age > age_days:
        continue
```

В `search_publications` (`src/itstart_tg_bot/service.py`) — аналогично, но с учётом: поиск вызывается из команды типа `/jobs`, user.tg_id → preferences. Если у пользователя несколько подписок с разным freshness для одного типа (не должно быть, т.к. `UniqueConstraint('user_id', 'publication_type')`) — берём значение соответствующей подписки.

**C.5. Показ даты в сообщении.**

Частично сделано в CR‑0001 (A.6). Если 0001 уже слит — ничего делать; если нет — добавить строку `📅 Опубликовано: DD.MM.YYYY` из `vacancy_created_at`.

### Слой D. Тесты (≈ 0.5 дня)

- `tests/test_parsers.py`:
  - парсер TBank возвращает `vacancy_created_at` из API (мок fixture);
  - парсер VK возвращает `vacancy_created_at` из `date` timestamp;
  - podlodka с несуществующей датой → `None` (не `now().year`).
- `tests/test_parsing_service.py`:
  - `_ingest_items` отбрасывает публикацию с `vacancy_created_at` старше `max_age_days`;
  - `_ingest_items` отбрасывает при `vacancy_created_at is None` (политика по умолчанию).
- `tests/test_tasks.py`:
  - `_eligible_subscriptions` уважает `sub.freshness`;
  - `cleanup_old_publications` чистит по `vacancy_created_at`.

---

## 4. Порядок работ

1. B.1, B.2, B.4 — hard cut (серверный, моментально отрезает мусор, даже если парсеры ещё не починены).
2. C.1, C.2, C.4 — поле, миграция, FSM‑шаг, фильтр при рассылке.
3. A.1 / A.2 / A.3 / A.4 — фикс парсеров по одному, независимые PR.
4. D — тесты во всех трёх волнах.

Можно выкатывать 1 и 2 параллельно. 3 — после того, как hard cut показал себя стабильно.

---

## 5. Риски и откатность

- **B.3 флаг `PUBLICATION_ACCEPT_MISSING_DATE=True`** на переходный период — публикации от tbank/vk продолжат попадать в БД со `vacancy_created_at=NULL`. Поведение фильтра: `NULL` виден только при подписке с `freshness='all'`. Риск: пользователь с default `week` не увидит эти публикации до починки парсеров. Митигация — ускорить A.3/A.4 (parser fix) и в UI `/settings` явно показывать «эти вакансии не имеют даты публикации, показываем только при freshness='all'».
- **C.1 default `freshness='week'`** — для существующих подписок может отрезать публикации, которые они раньше получали. Это желательное поведение (соответствует жалобе), но стоит предупредить в release notes.
- **Пересечение с CR‑0001 A.5** — оба CR правят `search_publications` и `send_publications`. Если оба сливаются одновременно, нужен мердж фильтров. Делаем один PR по фильтру поиска / рассылки, чтобы избежать ручного мерджа.
- **Миграция `0012_user_freshness`** — добавляет NOT NULL колонку с default, безопасно.

---

## 6. Затрагиваемые файлы

- `alembic/versions/0012_user_freshness.py` — новая миграция.
- `src/itstart_domain/models.py` — `FreshnessWindow` enum, `FRESHNESS_DAYS`.
- `src/itstart_core_api/models.py` — `TgUserSubscription.freshness`.
- `src/itstart_core_api/schemas.py` — read/write schema для подписки, `/settings`.
- `src/itstart_core_api/config.py` — `publication_max_age_days`.
- `src/itstart_core_api/parsing_service.py` — hard cut в `_ingest_items`.
- `src/itstart_core_api/tasks.py` — `_eligible_subscriptions`, `cleanup_old_publications`.
- `src/itstart_tg_bot/bot.py` — FSM‑шаг `choose_freshness`, inline‑кнопки.
- `src/itstart_tg_bot/service.py` — фильтр в `search_publications`.
- `parsers/tbank_parser.py`, `parsers/vk_parser.py`, `parsers/podlodka_parser.py`, `parsers/nastachku_parser.py` — извлечение даты.
- Тесты: `tests/test_parsers.py`, `tests/test_parsing_service.py`, `tests/test_tasks.py`.

---

## 7. Критерии приёмки

- Ни одна публикация со `vacancy_created_at` старше `PUBLICATION_MAX_AGE_DAYS` не сохраняется в БД (проверяется в логах и метрике `skip stale publication`).
- Парсеры tbank/vk/podlodka выдают реальную дату в ≥ 95% случаев (проверка на синтетических/живых прогонах).
- Пользователь может выбрать окно свежести при подписке (через FSM) и в `/settings`.
- В рассылку пользователю не попадают публикации старше его окна.
- `cleanup_old_publications` удаляет по `vacancy_created_at`, не по `created_at`.
- Все существующие тесты зелёные; coverage не падает ниже 80%.
