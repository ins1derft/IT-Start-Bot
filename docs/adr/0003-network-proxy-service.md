# ADR-0003: Optional Network Proxy Service (SSH‑tunnelled HTTP proxy)

## Context

- Telegram Bot API (`api.telegram.org`) недоступен напрямую с dev‑машин / production‑серверов в юрисдикции, где крутится стек. Подтверждено диагностикой: `curl --connect-timeout 5 https://api.telegram.org/` → timeout; через SSH‑туннель на удалённый прокси (`ssh -L 8888:127.0.0.1:8888 root@<host> -N`) → `HTTP 302` за 1.1с.
- Текущее решение (см. `src/itstart_tg_bot/bot.py`, `src/itstart_tg_bot/config.py`): aiogram‑сессия конфигурируется через env‑переменную `BOT_PROXY_URL`, по умолчанию пусто → без прокси. Для Docker задан `BOT_PROXY_URL=http://host.docker.internal:8888`, что требует, чтобы **пользователь вручную поддерживал SSH‑туннель на хосте**. Это хрупко: после перезагрузки / падения ssh — бот молча теряет связь с Telegram.
- Парсеры (tbank/vk/hh/podlodka/nastachku) работают против РФ‑источников и в прокси пока **не нуждаются**, но это может измениться. Sentry, если инстанс за границей — тоже может потребовать прокси.
- Требование: прокси должен быть **отключаемой фичей через env**, чтобы в dev/CI/чистом окружении стек работал без дополнительных танцев.

Рассмотренные альтернативы:
1. **A. `BOT_PROXY_URL` как единственный управляющий флаг** — текущее. Требует ручной SSH‑туннель на хосте.
2. **B. Расширенный набор env (`NETWORK_PROXY_ENABLED/URL/USER/PASS/SCOPE`)** — гибко, но пользователь всё ещё поддерживает туннель сам.
3. **C. Стандартные `HTTPS_PROXY`/`NO_PROXY` + `trust_env=True`** — универсально для httpx/aiohttp, но не работает для aiogram (он требует явный `AiohttpSession(proxy=...)`), и всё ещё требует внешний туннель.
4. **D. Отдельный proxy‑сервис в docker‑compose**, который сам поднимает SSH‑туннель и экспонирует прокси внутри docker‑сети. Остальные сервисы ходят через `http://proxy:8888` по docker‑DNS.

## Decision

Принять **вариант D**: отдельный docker‑compose сервис `proxy` (именно под SSH‑туннель в удалённый HTTP‑прокси), включаемый через Docker Compose profile.

1. **Новый сервис `proxy`** в `docker-compose.yml`:
   - Образ: минимальный базовый (`alpine:3.20`) + `openssh-client` + `autossh`. Команда: `autossh -M 0 -N -L 0.0.0.0:8888:127.0.0.1:8888 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o StrictHostKeyChecking=accept-new -i /run/secrets/proxy_key ${PROXY_SSH_USER}@${PROXY_SSH_HOST}`.
   - `autossh` обеспечивает автоматический reconnect при разрыве.
   - SSH‑ключ монтируется через Docker secret или read‑only bind‑mount (`~/.ssh/itstart_proxy_key:/run/secrets/proxy_key:ro`); публичный ключ публикуется в `authorized_keys` удалённого сервера.
   - Healthcheck: `nc -z 127.0.0.1 8888` — проверяет, что SSH‑туннель поднят и локальный listener отвечает.
2. **Условное включение через compose profiles** (сервис `proxy` помечен профилем — без активации профиля **не** стартует и не потребляет ресурсов):
   ```yaml
   proxy:
     profiles: ["proxy"]
     ...
   tg-bot:
     ...
     environment:
       TELEGRAM_PROXY_URL: ${TELEGRAM_PROXY_URL:-}
     depends_on:
       proxy:
         condition: service_healthy
         required: false  # compose 2.20+: не блокирует tg-bot, когда proxy не активен
   ```

   **Включено (prod с блокировкой Telegram):**
   ```
   COMPOSE_PROFILES=proxy
   TELEGRAM_PROXY_URL=http://proxy:8888
   PROXY_SSH_USER=root
   PROXY_SSH_HOST=<ip>
   ```

   **Выключено (dev/CI/площадки без блокировок):** в `.env` оставляем пустыми:
   ```
   COMPOSE_PROFILES=
   TELEGRAM_PROXY_URL=
   ```
   Или вообще не задаём эти переменные. Сервис `proxy` не стартует, `tg-bot` получает пустой `TELEGRAM_PROXY_URL` → в коде `bot.py` выбирает ветку «без прокси» (напрямую к `api.telegram.org`). Стек запускается 1‑в‑1 как до ADR‑0003, ничего дополнительно выпускать/настраивать не нужно.

   Явный инвариант: **отсутствие SSH‑ключа на хосте и отсутствие активного профиля `proxy` не должны мешать поднять стек**. `tg-bot` не должен иметь жёсткого `depends_on` на `proxy` без `required: false`.
3. **Клиенты прокси**:
   - **tg‑bot**: читает `TELEGRAM_PROXY_URL`, если задан — передаёт в `AiohttpSession(proxy=...)` (текущая логика в `bot.py` остаётся).
   - **Парсеры**: получают стандартный `HTTPS_PROXY=${TELEGRAM_PROXY_URL}` через environment **только если включён профиль `proxy`**. Парсерам, которые должны идти без прокси, выставляем `NO_PROXY` с доменами источника (`tbank.ru`, `vk.com` и т.д.). По умолчанию парсеры **не** используют прокси (РФ‑источники доступны напрямую); чтобы включить — добавить в env сервиса парсера. Конкретнее — per‑parser поле `use_proxy: bool` в таблице `Parser`, default `false`.
   - **Sentry**: SDK уважает `HTTPS_PROXY` когда `trust_env=True` (по умолчанию у sentry‑sdk). Включать через тот же профиль.
4. **Переименование** (совместимость): `BOT_PROXY_URL` → `TELEGRAM_PROXY_URL` (семантически корректнее: это прокси до Telegram, не «бота»). Во время миграционного периода config читает оба имени с предпочтением нового.
5. **Логи и наблюдаемость**:
   - `proxy` контейнер логирует autossh reconnects.
   - `bot` логирует `proxy: enabled url=http://proxy:8888` или `proxy: disabled` на старте — для быстрой диагностики.

## Status

Proposed (2026‑04‑19)

## Consequences

- **Плюсы.**
  - Пользователю не нужно держать `ssh -L ...` в терминале на хосте — тоннель живёт внутри docker, перезапускается с контейнером.
  - Явный on/off через compose profile: на машинах без блокировок (dev, CI, прод площадка без геоблока) прокси просто не активируется — `COMPOSE_PROFILES` пустой, стек стартует как сейчас. Никаких заглушек, mock‑сервисов или условных веток в коде клиента не появляется — код всегда читает `TELEGRAM_PROXY_URL`, и при пустом значении идёт напрямую.
  - `autossh` обеспечивает автоматическое восстановление туннеля при разрывах.
  - Централизация: если завтра нужно переключить на другой прокси‑сервер — правка одной env + compose, без трогания кода клиентов.
  - `depends_on: service_healthy` гарантирует, что `tg-bot` не стартует раньше живого прокси.
- **Минусы / ограничения.**
  - Требуется SSH‑ключ для удалённого прокси. В dev — удобно пробросить bind‑mount `~/.ssh/itstart_proxy_key`; в prod — нужен secret management (Docker secret / внешний vault). Документировать в README.
  - Compose profiles требуют `docker compose v2` (есть, в проекте уже используется 2.x — проверено).
  - Парсеры, которые всё‑таки упираются в геоблок (если появятся), должны явно принять `HTTPS_PROXY` — per‑parser решение через поле `Parser.use_proxy`.
  - Health‑check `nc -z` проверяет только локальный listener, не end‑to‑end (не гарантирует, что удалённый прокси тоже жив). End‑to‑end проверка (например, `curl --proxy http://127.0.0.1:8888 https://api.telegram.org -o /dev/null -m 5`) дороже по времени и зависимостям; оставляем на health probe уровень tg‑bot: при первой 429/timeout → alert.
  - `host.docker.internal` больше не используется для прокси — ссылки в старых `.env` нужно обновить.
- **Миграционные шаги при первом деплое ADR‑0003**:
  1. Выпустить ключ `itstart_proxy_key`, добавить публичную часть в `authorized_keys` на `82.148.7.211`.
  2. Обновить `.env`: заменить `BOT_PROXY_URL=http://host.docker.internal:8888` на `TELEGRAM_PROXY_URL=http://proxy:8888` и добавить `COMPOSE_PROFILES=proxy`, `PROXY_SSH_USER`, `PROXY_SSH_HOST`.
  3. Добавить сервис `proxy` в `docker-compose.yml` под профилем.
  4. Правка `config.py`: добавить алиас `TELEGRAM_PROXY_URL`, оставить `BOT_PROXY_URL` на переходный период с DeprecationWarning.
  5. Обновить `README.md` / `CLAUDE.md`: раздел «Network proxy (optional)» — где брать ключ, как активировать профиль.
