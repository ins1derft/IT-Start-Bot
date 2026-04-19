# ADR-0002: Per-user Delivery Scheduling (publication_delivery + bucketing)

## Context

- Пользователи просят выбирать время получения дайджеста публикаций по каждому типу подписки (`jobs`/`internships`/`conferences`/`contests`): «сразу», «в 9:00 по моей таймзоне», «выключить по типу». См. `docs/cr/0003-user-delivery-schedule.md`.
- Текущий механизм: `send_publications(publication_type)` в одном тике проходит `for pub: for user: _send_telegram_message`. «Отправлено» помечается как `Publication.status='sent'` — состояние на уровне публикации, а не пары `(user, publication)`. При any введении per‑user окон эта модель рассыпается: одну публикацию надо отправить разным пользователям в разное время.
- Ожидаемая аудитория — до 300 пользователей. Telegram Bot API лимит — 30 msg/s глобально на бота. Даже худший кейс (300 users × 10 публикаций/день) = 3000 msg/день ≈ 2.5 минуты пиковой рассылки. Масштабируемость выше 300 — не требование.
- Нет таблицы доставок: при рестарте воркера на середине рассылки невозможно гарантировать ни идемпотентность, ни аудит «кто что получил».
- Альтернативные дизайны, которые рассматривали:
  1. **Celery ETA‑задачи per user**: `send_to_user.apply_async(eta=next_window)`. Гибко до минуты, но хранит N×M задач в Redis; при переконфигурации окон — stale jobs.
  2. **Bucketing по фикс‑окнам + tick каждые 15 мин**: 6 фикс‑окон, выбор юзеров SQL‑запросом. Предсказуемая нагрузка.
  3. **Свободное время + tick каждую минуту + таблица доставок**: пользователь выбирает `HH:MM`, beat раз в минуту разгребает. Принятый вариант.

## Decision

1. Ввести таблицу `publication_delivery(user_id, publication_id, queued_at, sent_at, error)` как **единственный источник истины** по доставке для per‑user канала. Первичный ключ — `(user_id, publication_id)`, что даёт естественную идемпотентность через `INSERT ... ON CONFLICT DO NOTHING`.
2. `Publication.status='sent'` перестаёт означать «отправлено всем»; теперь означает «допущено к рассылке» (после модерации). Критерий «отправлено всем» = в `publication_delivery` нет строк с `sent_at IS NULL` для этой публикации.
3. Поля доставки у подписки: `notify_mode ∈ {immediate, scheduled, off}`, `notify_time: TIME` (при `scheduled`). Время всегда интерпретируется как MSK (UTC+3, без DST) — аудитория РФ, подтверждено ТЗ. Per‑user таймзона не хранится; константа `default_timezone_offset_min=180` в `config.py`. При будущей экспансии — добавить колонку `TgUser.timezone_offset_min` и раскатить через миграцию.
4. Разделить пайплайн на три независимых потока:
   - `enqueue_publication(pub_id)` — триггерится при переходе `status='ready'`; создаёт строки в `publication_delivery` для каждого подходящего подписчика (после фильтров теги/тип/freshness). Для `notify_mode='immediate'` — сразу отправляет и помечает `sent_at`.
   - `deliver_due()` — Celery beat каждую минуту; выбирает подписчиков, у которых локальное время совпадает с `notify_time` ± 30с, формирует **один дайджест** из pending строк, отправляет, помечает `sent_at`.
   - `send_channel_digest(publication_type)` — отправка в Telegram канал, cron‑расписание из CR‑0001; не пересекается с per‑user.
5. Rate‑limit и retry: throttle 20 msg/s (запас от 30 msg/s лимита), на 429 читаем `parameters.retry_after` и ретраим до 3 раз; на сетевые ошибки — exponential backoff, затем запись в `error`.
6. Cleanup: отдельная Celery‑задача удаляет `publication_delivery WHERE sent_at < now - 90d`. Не блокирует основной путь.

## Status

Proposed (2026‑04‑19)

## Consequences

- **Плюсы.**
  - Явная идемпотентность: повторный прогон `deliver_due` не отправляет повторно, уникальность `(user_id, pub_id)` гарантирует.
  - Наблюдаемость: admin‑эндпоинт `GET /admin/publications/{id}/delivery` возвращает список адресатов со статусами; поддержка диагностики «почему юзер X не получил Y».
  - Предсказуемая нагрузка: SQL‑выборка «кому пора отправить» раз в минуту вместо N отдельных ETA‑задач.
  - Тестируемость: все три потока (enqueue/deliver/channel) — чистые функции над состоянием БД, легко покрываются unit‑тестами.
- **Минусы / ограничения.**
  - `publication_delivery` растёт (~3k строк/день при 300 юзерах) — нужна периодическая чистка.
  - Минутный tick не допускает расписание с точностью до секунды — достаточно для «9:00 утра», но не для «через 5 секунд после публикации».
  - Разрушается простое использование `Publication.status='sent'` как признака «всё отправлено» — коду, который на это полагался (если есть), нужна миграция на `NOT EXISTS publication_delivery WHERE sent_at IS NULL`.
  - Введение флага `DELIVERY_V2_ENABLED` на переходный период: если включить без миграции, legacy `send_publications` и новый `deliver_due` могут обрабатывать ту же публикацию — защищает UNIQUE в `publication_delivery`, но добавить в chekclist деплоя.
- **Требуемые миграции.**
  - alembic `0013_delivery_schedule`: новые колонки в `tg_user_subscriptions` (`notify_mode`, `notify_time`); новая таблица `publication_delivery` с индексом на pending. `tg_user` не трогаем.
  - Обновление `docs/openapi.json` с новыми admin‑эндпоинтами доставки.
  - FSM бота получает два новых шага (`choose_notify_mode`, `choose_notify_time`); `/settings` реализуется минимально для управления этими полями.
