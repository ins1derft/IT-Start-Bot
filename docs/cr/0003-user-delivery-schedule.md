# CR‑0003 — Персональное расписание доставки публикаций

Статус: Proposed  
Дата: 2026‑04‑19  
Автор: backend team  
Связанные документы: `docs/cr/0001-publications-freshness-and-schedule.md`, `docs/cr/0002-publication-freshness.md`, `docs/adr/0002-per-user-delivery-scheduling.md` (новый), `docs/gaps.md` (GAP‑015, GAP‑016), `docs/ТЗ. ТГ бот и канал.docx`

---

## 1. Проблема

Сейчас пользователь не может указать, **когда** ему должны приходить публикации. Бот отправляет всем подписчикам одновременно в момент срабатывания `send_publications(publication_type)` — в рамках глобального расписания `PublicationSchedule`, одинакового для всего типа публикаций.

Пользователь просит:
- выбирать время получения дайджеста (например, «в 9:00 по моему часовому поясу»);
- либо получать сразу;
- либо временно выключить уведомления по типу подписки без отписки.

Ожидаемая аудитория — до 300 пользователей, поэтому задача — **минимально корректный дизайн**, не high‑scale.

---

## 2. Корневые причины (код на момент написания)

- **`TgUserSubscription` (`src/itstart_core_api/models.py:100-116`)** содержит только `deadline_reminder: bool`. Ни времени, ни режима доставки.
- **`TgUser`** не хранит часовой пояс.
- **`send_publications` (`src/itstart_core_api/tasks.py:120-143`)** исполняет `for pub: for user: _send_telegram_message` в одном тике. «Отправлено» кодируется как `pub.status='sent'` на уровне публикации, а не на уровне пары (user, publication).
- **Нет таблицы доставок.** При любом изменении логики рассылки невозможно гарантировать идемпотентность: при рестарте воркера на середине — возможны повторы или пропуски.
- **Rate‑limit и retry** отсутствуют: `_send_telegram_message` (`tasks.py:37-43`) ловит исключение и логирует, без 429/retry_after.
- **FSM бота** (`src/itstart_tg_bot/bot.py:83-87`): `choose_types → occupation → platform → extra` — шагов про расписание нет. GAP‑015 (`/settings`) остаётся открытым.

Архитектурное обсуждение (почему таблица доставок + bucketing, а не ETA‑задачи) — в `docs/adr/0002-per-user-delivery-scheduling.md`.

---

## 3. Предлагаемое решение

### 3.1 Схема БД (alembic `0013_delivery_schedule`)

```sql
-- Параметры доставки у подписки
ALTER TABLE tg_user_subscriptions
  ADD COLUMN notify_mode TEXT NOT NULL DEFAULT 'immediate',
  ADD COLUMN notify_time TIME NULL;
-- notify_mode: 'immediate' | 'scheduled' | 'off'
-- notify_time обязателен при notify_mode='scheduled', иначе NULL
-- Время всегда интерпретируется как MSK (Europe/Moscow, UTC+3, без DST)

-- Журнал доставок: источник истины «что кому отправлено»
CREATE TABLE publication_delivery (
  user_id UUID NOT NULL REFERENCES tg_user(id) ON DELETE CASCADE,
  publication_id UUID NOT NULL REFERENCES publication(id) ON DELETE CASCADE,
  queued_at TIMESTAMP NOT NULL DEFAULT now(),
  sent_at TIMESTAMP NULL,
  error TEXT NULL,
  PRIMARY KEY (user_id, publication_id)
);
CREATE INDEX idx_delivery_pending ON publication_delivery (sent_at)
  WHERE sent_at IS NULL;
```

Поле `publication.status='sent'` **остаётся**, но меняет семантику: «публикация прошла модерацию и помещена в очередь доставки». Критерий «отправлено всем» = нет строк в `publication_delivery` с `sent_at IS NULL` для этой публикации.

### 3.2 Доменные типы (`src/itstart_domain/models.py`)

```python
class NotifyMode(StrEnum):
    immediate = "immediate"
    scheduled = "scheduled"
    off = "off"
```

SQLAlchemy: `TgUserSubscription.notify_mode: Mapped[NotifyMode]`, `notify_time: Mapped[datetime.time | None]`.

Таймзона — системная константа MSK (UTC+3) в `config.py`:
```python
default_timezone_offset_min: int = 180
```
Все `notify_time` хранятся и показываются как локальное MSK. Per‑user таймзона не поддерживается (аудитория — РФ, по ТЗ подтверждено).

### 3.3 Pipeline доставки

**Задача `enqueue_publication(pub_id)`** (Celery, триггерится при переходе `status='ready'`):

1. Выбирает пользователей по тегам, типу, freshness (см. CR‑0002).
2. Фильтрует по `sub.notify_mode != 'off'`.
3. Вставляет `publication_delivery` (идемпотентно, `INSERT … ON CONFLICT DO NOTHING`).
4. Для строк с `sub.notify_mode='immediate'` — тут же отправляет и ставит `sent_at`.

**Задача `deliver_due()`** (Celery beat, каждую минуту):

1. Вычисляет текущее локальное время: `msk_now = utc_now + 3 часа`.
2. Подбирает подписки, у которых `notify_mode='scheduled'` и `sub.notify_time` попадает в `[msk_now - 30s, msk_now + 30s]`.
3. Для каждой такой подписки берёт `publication_delivery WHERE sent_at IS NULL` этого пользователя, связанные с публикациями того же `publication_type`.
4. Формирует **один дайджест** (одно сообщение c N публикациями) и отправляет. При успехе — `sent_at = now()`, при 429 — ретрай с учётом `retry_after` (до 3 попыток), при других ошибках — записывает `error`.

### 3.4 Отправка сообщений и rate‑limit

Переписать `_send_telegram_message` (`tasks.py:37-43`):

- throttle: не более 20 сообщений в секунду глобально (aiohttp `asyncio.Semaphore` + `asyncio.sleep(0.05)` между отправками в рамках одной задачи);
- на ответ Telegram 429 — читать `parameters.retry_after`, спать `retry_after+1` сек, повторять до 3 раз;
- на прочие сетевые ошибки — exponential backoff (1s, 4s, 10s), затем `error` в `publication_delivery`.

Для 300 пользователей 20 msg/s — кратно с запасом, но защищает от взрывных случаев (массовая публикация после долгой паузы).

### 3.5 FSM бота

Расширить мастер подписки новыми шагами в `src/itstart_tg_bot/bot.py` после `choose_freshness` (из CR‑0002):

1. `choose_notify_mode`: inline‑кнопки «Сразу» / «В выбранное время» / «Выключить для этого типа».
2. Если «в выбранное время» → `choose_notify_time`: текстовый ввод `HH:MM`, валидация.
Таймзона не спрашивается — всё время по MSK (Europe/Moscow). Если в будущем появится необходимость в per‑user поясе — добавлять отдельной миграцией.

### 3.6 `/settings`

Реализация GAP‑015 в минимальном объёме: для каждой активной подписки показываем inline‑карточку с текущими настройками и кнопками «Сменить freshness» / «Сменить расписание» / «Выключить». GAP‑015 можно закрыть полностью позже, этот CR не обязан покрыть все аспекты `/settings`.

### 3.7 API (admin)

В админке модератору полезно:
- Видеть, сколько публикаций ждут доставки (`publication_delivery WHERE sent_at IS NULL`).
- По публикации видеть список адресатов и статусы доставки (для поддержки «почему юзер X не получил Y»).

Новые эндпоинты (за авторизацией moderator+):
- `GET /admin/publications/{id}/delivery` — список `{user_id, queued_at, sent_at, error}`.
- `GET /admin/delivery/stats` — агрегаты (pending, failed за 24ч).

Обновить `docs/openapi.json`.

### 3.8 Миграция поведения `send_publications`

Старая задача остаётся как legacy‑триггер: раньше она одновременно выполняла две роли (скедуллинг + отправка). После этого CR:

- Роль «пометить всё `status='ready'` готовым к раздаче» — переходит в новую задачу `enqueue_ready_publications()` (beat, каждые 5 мин). Она вызывает `enqueue_publication(pub_id)` для каждой `ready` публикации, для которой ещё нет строк в `publication_delivery`.
- Роль «по срабатыванию `PublicationSchedule` разослать дайджест в Telegram‑канал» — остаётся, переименовывается в `send_channel_digest(publication_type)`. Она работает **только с каналом** (`bot_channel_id`), не с per‑user. Cron‑расписание канала управляется CR‑0001.

Итого три независимых потока:
1. **enqueue** — готовые публикации помечаются к раздаче (пер‑юзер).
2. **deliver** — минутный воркер отправляет тем, у кого подошло время.
3. **channel** — канал получает дайджест по cron'у админа (CR‑0001).

### 3.9 Тесты

- `tests/test_delivery.py` (новый):
  - `enqueue_publication` вставляет строки для подписчиков, пропускает `notify_mode='off'`, идемпотентен при повторном вызове;
  - `deliver_due` отправляет только тем, у кого сейчас их `notify_time` в их таймзоне;
  - дайджест формируется одним сообщением;
  - 429 → retry до 3 раз;
  - сетевая ошибка → `error` в строке, `sent_at` остаётся NULL.
- `tests/test_bot_fsm.py`: FSM проходит через `choose_notify_mode` и `choose_notify_time`.
- `tests/test_tasks.py`: старый `send_publications` не дублирует отправку (strangler — оставить один прогон совместимости).

---

## 4. Порядок работ

1. Миграция 3.1 + доменные типы 3.2.
2. `publication_delivery` + `enqueue_publication` + обновлённый `_send_telegram_message` (3.4).
3. `deliver_due` (3.3) + dual‑run со старым `send_publications` (feature flag `DELIVERY_V2_ENABLED=false` по умолчанию).
4. FSM подписки (3.5).
5. `/settings` минимально (3.6).
6. Admin API (3.7) + обновление `openapi.json`.
7. Переключение `DELIVERY_V2_ENABLED=true`, удаление legacy кода (3.8).
8. Тесты (3.9) — параллельно со всеми шагами.

Шаги 1–3 за одним PR. 4–5 второй. 6–7 третий.

---

## 5. Риски и откатность

- **Двойная рассылка при переключении старого и нового пути.** Митигация: feature flag, и `publication_delivery` UNIQUE(user_id, publication_id) — вторая вставка не пройдёт.
- **Минутный воркер может пропустить пользователя, если минута и `notify_time` рассинхронизированы на секунды.** Tolerance ±30с в SQL, либо расширенная выборка по диапазону `[now_local - 1min, now_local]`.
- **Таймзона.** Все пользователи в MSK (UTC+3, без DST) — подтверждено. Per‑user timezone не хранится. При будущей экспансии на другие пояса — добавить колонку `TgUser.timezone_offset_min INT DEFAULT 180`, тривиальная миграция.
- **`publication_delivery` растёт.** 300 юзеров × 10 публ/день = 3k строк/день, 1.1M/год. Нужен периодический cleanup (доп. задача, удалять строки `sent_at < now - 90 дней`).
- **Telegram rate‑limit.** 20 msg/s глобально с запасом до 30 msg/s лимита. При массовой первичной рассылке (например, включили после долгой паузы и появилось 100 готовых публикаций) — размазано по минутному прогону.
- **Разная `freshness` у разных подписок одного юзера.** Корректно: фильтр применяется на уровне подписки в `enqueue_publication`.

---

## 6. Затрагиваемые файлы

- `alembic/versions/0013_delivery_schedule.py` (новый).
- `src/itstart_domain/models.py` — `NotifyMode` enum.
- `src/itstart_core_api/models.py` — `TgUserSubscription.notify_mode/notify_time`; новая ORM‑модель `PublicationDelivery`.
- `src/itstart_core_api/repositories.py` — `PublicationDeliveryRepository`.
- `src/itstart_core_api/tasks.py` — `enqueue_publication`, `enqueue_ready_publications`, `deliver_due`, `send_channel_digest`, новый `_send_telegram_message` с retry/throttle.
- `src/itstart_core_api/celery_app.py` — регистрация `deliver_due` (каждую минуту) и `enqueue_ready_publications` (каждые 5 мин).
- `src/itstart_core_api/config.py` — `delivery_v2_enabled`, `telegram_rate_limit_rps`.
- `src/itstart_core_api/schemas.py`, `src/itstart_core_api/publications.py` — admin endpoints `GET /admin/publications/{id}/delivery`, `GET /admin/delivery/stats`.
- `src/itstart_tg_bot/bot.py` — FSM шаги `choose_notify_mode`, `choose_notify_time`, `choose_timezone`; `/settings` обработчик.
- `src/itstart_tg_bot/service.py` — хелперы для `/settings` (get_subscriptions, update_notify_*).
- `docs/openapi.json` — обновить.
- Тесты: `tests/test_delivery.py`, `tests/test_bot_fsm.py`, `tests/test_tasks.py`.

---

## 7. Критерии приёмки

- Пользователь проходит FSM подписки и указывает: тип, теги, freshness, режим доставки, время (если `scheduled`).
- При `notify_mode='immediate'` новая публикация приходит в течение минуты после модерации.
- При `notify_mode='scheduled'` пользователь получает **один** дайджест в указанное MSK‑время ± 1 мин.
- При `notify_mode='off'` пользователь ничего не получает по этому типу, подписка остаётся в БД.
- Повторный прогон `deliver_due` не отправляет повторно — идемпотентность через `publication_delivery.sent_at`.
- В админке по публикации видны адресаты и статусы доставки; по общему числу pending/failed есть агрегат.
- 429 от Telegram не приводит к потере сообщения — ретрай читает `retry_after`.
- Все существующие тесты зелёные; новые тесты покрывают happy‑path и ретраи; coverage ≥ 80%.
