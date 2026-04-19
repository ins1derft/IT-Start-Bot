from __future__ import annotations

import datetime
import logging
from collections.abc import Iterable
from uuid import UUID

import httpx
from sqlalchemy import and_, delete, select

from itstart_domain import FRESHNESS_DAYS, FreshnessWindow, NotifyMode, PublicationType

from .config import Settings, get_settings
from .db import build_engine, build_session_maker
from .models import (
    Publication,
    PublicationDelivery,
    PublicationTag,
    Tag,
    TgUser,
    TgUserSubscription,
    TgUserSubscriptionTag,
)
from .parsing_service import run_due_parsers
from .repositories import PublicationRepository

logger = logging.getLogger(__name__)


def _format_publication(pub: Publication, tags: list[str], updated: bool = False) -> str:
    prefix = "[UPD] " if updated else ""
    tag_str = " " + " ".join(f"#{t}" for t in tags) if tags else ""
    deadline_at = getattr(pub, "deadline_at", None)
    deadline = f"\nДедлайн: {deadline_at.date()}" if deadline_at else ""
    return f"{prefix}{pub.title} — {pub.company}\n{pub.url}{deadline}{tag_str}"


async def _send_telegram_message(token: str, chat_id: int | str, text: str) -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            await client.post(url, json={"chat_id": chat_id, "text": text})
        except Exception:  # pragma: no cover - network failures are logged
            logger.exception("Failed to send Telegram message", extra={"chat_id": chat_id})


async def _send_telegram_message_with_retry(
    token: str, chat_id: int | str, text: str, max_attempts: int = 3
) -> str | None:
    """Отправляет сообщение с ретраями при 429 и сетевых ошибках.

    Возвращает None при успехе, строку-ошибку при окончательной неудаче.
    """
    import asyncio

    async with httpx.AsyncClient(timeout=10) as client:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        last_error: str | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                resp = await client.post(url, json={"chat_id": chat_id, "text": text})
                if resp.status_code == 429:
                    payload = resp.json() if resp.content else {}
                    retry_after = int(payload.get("parameters", {}).get("retry_after", 1))
                    last_error = f"429 retry_after={retry_after}"
                    await asyncio.sleep(retry_after + 1)
                    continue
                if resp.status_code >= 400:
                    last_error = f"{resp.status_code} {resp.text[:200]}"
                    # 4xx кроме 429 — не ретраим (токен, chat_id и т.п.)
                    return last_error
                return None
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(2 ** (attempt - 1))
        return last_error


async def _collect_pub_tags(session, pub_id) -> list[str]:
    rows = await session.execute(
        select(Tag.name)
        .join(PublicationTag, PublicationTag.tag_id == Tag.id)
        .where(PublicationTag.publication_id == pub_id)
    )
    return [r[0] for r in rows.all()]


def _passes_freshness(
    sub: TgUserSubscription, pub: Publication, now: datetime.datetime
) -> bool:
    """True, если публикация попадает в окно свежести подписки.

    Публикации без `vacancy_created_at` (дата на источнике неизвестна) видны
    только при `freshness='all'` — иначе мы не можем честно судить о возрасте.
    """
    freshness = getattr(sub, "freshness", FreshnessWindow.week)
    max_days = FRESHNESS_DAYS.get(freshness)
    if max_days is None:
        return True
    if pub.vacancy_created_at is None:
        return False
    return (now - pub.vacancy_created_at).days <= max_days


async def _eligible_subscriptions(
    session, pub: Publication
) -> Iterable[tuple[TgUserSubscription, TgUser]]:
    # fetch publication tags once
    pub_tag_rows = await session.execute(
        PublicationTag.__table__.select().where(PublicationTag.publication_id == pub.id)
    )
    pub_tag_ids = {r.tag_id for r in pub_tag_rows}

    subs_result = await session.execute(
        select(TgUserSubscription, TgUser)
        .join(TgUser, TgUserSubscription.user_id == TgUser.id)
        .where(
            and_(
                TgUserSubscription.publication_type == pub.type,
                TgUser.is_active.is_(True),
            )
        )
    )
    now = datetime.datetime.utcnow()
    subs: list[tuple[TgUserSubscription, TgUser]] = []
    for sub, user in subs_result:
        if not _passes_freshness(sub, pub, now):
            continue
        # get tags for subscription
        tags_rows = await session.execute(
            TgUserSubscriptionTag.__table__.select().where(
                TgUserSubscriptionTag.subscription_id == sub.id
            )
        )
        required = {t.tag_id for t in tags_rows}
        if required and not required.issubset(pub_tag_ids):
            continue
        subs.append((sub, user))
    return subs


async def _send_single_publication(session, settings, pub: Publication) -> None:
    tags = await _collect_pub_tags(session, pub.id)
    text = _format_publication(pub, tags, updated=getattr(pub, "is_edited", False))

    if settings.bot_token and settings.bot_channel_id:
        await _send_telegram_message(settings.bot_token, settings.bot_channel_id, text)

    subs = await _eligible_subscriptions(session, pub)
    if settings.bot_token:
        for _sub, user in subs:
            await _send_telegram_message(settings.bot_token, user.tg_id, text)

    pub.status = "sent"
    pub.updated_at = datetime.datetime.utcnow()


async def send_publication_with_session(session, settings, pub: Publication) -> None:
    await _send_single_publication(session, settings, pub)


def _parse_publication_type(value: PublicationType | str | None) -> PublicationType | None:
    if value is None:
        return None
    if isinstance(value, PublicationType):
        return value
    try:
        return PublicationType(value)
    except ValueError:
        raise ValueError(f"Unknown publication_type: {value}")


async def send_publications(publication_type: PublicationType | str | None = None) -> None:
    """Send new/ready publications to channel and subscribers, mark as sent.

    If `publication_type` is provided, sends only that type (used by per-type schedules).
    """
    settings = get_settings()
    engine = build_engine(settings)
    Session = build_session_maker(engine)

    async with Session() as session:
        repo = PublicationRepository(session)
        q = repo.base_query().where(
            and_(Publication.status.in_(["new", "ready"]), Publication.is_declined.is_(False)),
        )
        pub_type = _parse_publication_type(publication_type)
        if pub_type is not None:
            q = q.where(Publication.type == pub_type)

        res = await session.execute(q)
        pubs = list(res.scalars())

        for pub in pubs:
            await _send_single_publication(session, settings, pub)
        await session.commit()


async def send_publication_now(pub_id: UUID) -> bool:
    """Send a single publication immediately (used by approve-and-send)."""
    settings = get_settings()
    engine = build_engine(settings)
    Session = build_session_maker(engine)

    async with Session() as session:
        repo = PublicationRepository(session)
        pub = await repo.get(pub_id)
        if not pub or pub.is_declined:
            return False
        await _send_single_publication(session, settings, pub)
        await session.commit()
    return True


async def send_deadline_reminders() -> None:
    settings = get_settings()
    engine = build_engine(settings)
    Session = build_session_maker(engine)
    now = datetime.datetime.utcnow()
    target_from = now
    target_to = now + datetime.timedelta(days=3)

    async with Session() as session:
        res = await session.execute(
            select(Publication).where(
                Publication.deadline_at.is_not(None),
                Publication.deadline_at >= target_from,
                Publication.deadline_at <= target_to,
                Publication.is_declined.is_(False),
                Publication.deadline_notified.is_(False),
            )
        )
        pubs = list(res.scalars())
        for pub in pubs:
            subs = await _eligible_subscriptions(session, pub)
            tags = await _collect_pub_tags(session, pub.id)
            text = (
                _format_publication(pub, tags, updated=False)
                + "\nНапоминание о дедлайне через 3 дня."
            )
            if settings.bot_token:
                for sub, user in subs:
                    if getattr(sub, "deadline_reminder", True):
                        await _send_telegram_message(settings.bot_token, user.tg_id, text)
            pub.deadline_notified = True
        await session.commit()


async def cleanup_old_publications(days: int = 90) -> None:
    settings = get_settings()
    engine = build_engine(settings)
    Session = build_session_maker(engine)
    threshold = datetime.datetime.utcnow() - datetime.timedelta(days=days)
    async with Session() as session:
        # Чистим по vacancy_created_at (реальной дате публикации на источнике);
        # если её нет — ориентируемся на created_at (дата парсинга).
        await session.execute(
            delete(Publication).where(
                (Publication.vacancy_created_at.is_not(None))
                & (Publication.vacancy_created_at < threshold)
            )
        )
        await session.execute(
            delete(Publication).where(
                Publication.vacancy_created_at.is_(None),
                Publication.created_at < threshold,
            )
        )
        await session.commit()


def _msk_now(settings: Settings) -> datetime.datetime:
    """Возвращает текущее локальное время МСК (без tzinfo) согласно offset из конфига."""
    return datetime.datetime.utcnow() + datetime.timedelta(
        minutes=settings.default_timezone_offset_min
    )


async def enqueue_publication(pub_id: UUID, *, send_immediate: bool = True) -> int:
    """Набирает строки publication_delivery для подписчиков публикации.

    Для подписок с notify_mode='immediate' сразу отправляет и ставит sent_at.
    Возвращает количество новых строк в очереди (до немедленной отправки).
    """
    settings = get_settings()
    engine = build_engine(settings)
    Session = build_session_maker(engine)

    async with Session() as session:
        pub = await session.get(Publication, pub_id)
        if not pub or pub.is_declined:
            return 0
        subs = await _eligible_subscriptions(session, pub)
        queued = 0
        immediate: list[tuple[TgUserSubscription, TgUser]] = []
        for sub, user in subs:
            notify_mode = getattr(sub, "notify_mode", NotifyMode.immediate)
            if notify_mode == NotifyMode.off:
                continue
            existing = await session.get(PublicationDelivery, (user.id, pub.id))
            if existing is not None:
                if notify_mode == NotifyMode.immediate and existing.sent_at is None:
                    immediate.append((sub, user))
                continue
            session.add(
                PublicationDelivery(
                    user_id=user.id,
                    publication_id=pub.id,
                    queued_at=datetime.datetime.utcnow(),
                )
            )
            queued += 1
            if notify_mode == NotifyMode.immediate:
                immediate.append((sub, user))
        await session.flush()

        if send_immediate and settings.bot_token and immediate:
            tags = await _collect_pub_tags(session, pub.id)
            text = _format_publication(
                pub, tags, updated=getattr(pub, "is_edited", False)
            )
            for _sub, user in immediate:
                error = await _send_telegram_message_with_retry(
                    settings.bot_token, user.tg_id, text
                )
                delivery = await session.get(PublicationDelivery, (user.id, pub.id))
                if delivery is None:
                    continue
                if error is None:
                    delivery.sent_at = datetime.datetime.utcnow()
                    delivery.error = None
                else:
                    delivery.error = error
        await session.commit()
        return queued


async def enqueue_ready_publications() -> int:
    """Проходит по публикациям `ready/new` и раскидывает их по очередям подписчиков."""
    settings = get_settings()
    if not settings.delivery_v2_enabled:
        return 0
    engine = build_engine(settings)
    Session = build_session_maker(engine)

    async with Session() as session:
        res = await session.execute(
            select(Publication.id).where(
                Publication.is_declined.is_(False),
                Publication.status.in_(["new", "ready"]),
            )
        )
        pub_ids = [row[0] for row in res.all()]

    processed = 0
    for pub_id in pub_ids:
        await enqueue_publication(pub_id, send_immediate=True)
        processed += 1
    return processed


async def deliver_due() -> int:
    """Отправляет дайджесты пользователям, у которых сейчас их notify_time (MSK).

    Возвращает число отправленных дайджестов.
    """
    settings = get_settings()
    if not settings.delivery_v2_enabled or not settings.bot_token:
        return 0
    engine = build_engine(settings)
    Session = build_session_maker(engine)

    msk_now = _msk_now(settings).time()

    async with Session() as session:
        res = await session.execute(
            select(TgUserSubscription, TgUser)
            .join(TgUser, TgUserSubscription.user_id == TgUser.id)
            .where(
                TgUserSubscription.notify_mode == NotifyMode.scheduled,
                TgUserSubscription.notify_time.is_not(None),
                TgUser.is_active.is_(True),
            )
        )
        rows = list(res.all())

    def _within_window(t: datetime.time) -> bool:
        now_minutes = msk_now.hour * 60 + msk_now.minute
        t_minutes = t.hour * 60 + t.minute
        return abs(now_minutes - t_minutes) <= 0  # минутное окно, ровно совпавшее

    msk_weekday = _msk_now(settings).weekday()  # Mon=0 ... Sun=6
    dispatched = 0
    async with Session() as session:
        for sub, user in rows:
            if sub.notify_time is None or not _within_window(sub.notify_time):
                continue
            mask = getattr(sub, "notify_days_mask", 127) or 0
            if not mask & (1 << msk_weekday):
                continue
            pending = await session.execute(
                select(PublicationDelivery, Publication)
                .join(Publication, Publication.id == PublicationDelivery.publication_id)
                .where(
                    PublicationDelivery.user_id == user.id,
                    PublicationDelivery.sent_at.is_(None),
                    Publication.type == sub.publication_type,
                    Publication.is_declined.is_(False),
                )
                .order_by(Publication.vacancy_created_at.desc().nulls_last())
            )
            pairs = list(pending.all())
            if not pairs:
                continue
            lines: list[str] = []
            for _delivery, pub in pairs:
                tags = await _collect_pub_tags(session, pub.id)
                lines.append(_format_publication(pub, tags))
            text = "\n\n".join(lines)
            error = await _send_telegram_message_with_retry(
                settings.bot_token, user.tg_id, text
            )
            now_utc = datetime.datetime.utcnow()
            for delivery, _pub in pairs:
                attached = await session.get(
                    PublicationDelivery, (delivery.user_id, delivery.publication_id)
                )
                if attached is None:
                    continue
                if error is None:
                    attached.sent_at = now_utc
                    attached.error = None
                else:
                    attached.error = error
            if error is None:
                dispatched += 1
        await session.commit()
    return dispatched


async def run_parsers() -> None:
    """Entry point for Celery to execute due parsers and store results."""

    settings = get_settings()
    engine = build_engine(settings)
    Session = build_session_maker(engine)

    async with Session() as session:
        await run_due_parsers(session, settings)
