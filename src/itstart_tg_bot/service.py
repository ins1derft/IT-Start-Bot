from __future__ import annotations

import datetime
import json
from collections.abc import Iterable
from uuid import UUID

import redis.asyncio as redis
from sqlalchemy import delete, func, select

from itstart_core_api import models
from itstart_core_api.repositories import (
    PublicationRepository,
    SubscriptionRepository,
    TagRepository,
    TgUserRepository,
    UserPreferenceRepository,
)
import datetime as _dt

from itstart_domain import FRESHNESS_DAYS, FreshnessWindow, NotifyMode, PublicationType

from .config import get_settings


def split_tokens(text: str) -> list[str]:
    return [t.strip().lower() for t in text.replace(",", " ").split() if t.strip()]


def parse_tokens(
    tokens: Iterable[str], tags: list
) -> tuple[list[PublicationType], list[UUID], list[str]]:
    pub_types: list[PublicationType] = []
    tag_ids: list[UUID] = []
    unknown: list[str] = []
    tag_lookup = {t.name.lower(): t.id for t in tags}
    for token in tokens:
        if token in ("jobs", "job"):
            pub_types.append(PublicationType.job)
        elif token in ("internships", "internship"):
            pub_types.append(PublicationType.internship)
        elif token in ("conferences", "conference"):
            pub_types.append(PublicationType.conference)
        elif token in ("contests", "contest", "hackathon", "hackathons", "хакатон", "хакатоны"):
            pub_types.append(PublicationType.contest)
        elif token.startswith("#"):
            token = token[1:]
            tid = tag_lookup.get(token.lower())
            if tid:
                tag_ids.append(tid)
            else:
                unknown.append(token)
        else:
            tid = tag_lookup.get(token.lower())
            if tid:
                tag_ids.append(tid)
            else:
                unknown.append(token)
    return list(set(pub_types)), list(set(tag_ids)), unknown


async def ensure_user(session, tg_id: int):
    user_repo = TgUserRepository(session)
    now = datetime.datetime.utcnow()
    return await user_repo.create_or_activate(tg_id, now)


async def subscribe_tokens(
    session,
    tg_id: int,
    tokens: Iterable[str],
    freshness: FreshnessWindow | None = None,
    notify_mode: NotifyMode | None = None,
    notify_time: _dt.time | None = None,
    notify_days_mask: int | None = None,
):
    tag_repo = TagRepository(session)
    tags = await tag_repo.get_all()
    pub_types, tag_ids, unknown = parse_tokens(tokens, tags)

    user = await ensure_user(session, tg_id)
    await session.flush()  # ensure user.id is available

    sub_repo = SubscriptionRepository(session)
    pref_repo = UserPreferenceRepository(session)

    if not pub_types:
        raise ValueError("Укажите тип публикаций: jobs, internships или conferences.")

    target_types = pub_types

    for ptype in target_types:
        sub = await sub_repo.upsert_subscription(
            user.id,
            ptype,
            freshness=freshness,
            notify_mode=notify_mode,
            notify_time=notify_time,
            notify_days_mask=notify_days_mask,
        )
        await session.flush()
        await sub_repo.add_tags(sub.id, tag_ids)

    await pref_repo.add(user.id, tag_ids)
    await session.commit()
    return {
        "types": target_types,
        "tags": tag_ids,
        "unknown": unknown,
        "freshness": freshness or FreshnessWindow.week,
        "notify_mode": notify_mode or NotifyMode.immediate,
        "notify_time": notify_time,
        "notify_days_mask": notify_days_mask if notify_days_mask is not None else 127,
    }


async def get_subscriptions(session, tg_id: int):
    """Возвращает подписки пользователя (только для активных пользователей)."""
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user or not user.is_active:
        return []
    result = await session.execute(
        select(models.TgUserSubscription).where(
            models.TgUserSubscription.user_id == user.id
        )
    )
    return list(result.scalars())


async def get_subscriptions_with_tags(session, tg_id: int):
    """Возвращает список (sub, tag_names: list[str]) для активного пользователя."""
    subs = await get_subscriptions(session, tg_id)
    if not subs:
        return []
    result: list[tuple] = []
    for sub in subs:
        rows = await session.execute(
            select(models.Tag.name)
            .join(
                models.TgUserSubscriptionTag,
                models.TgUserSubscriptionTag.tag_id == models.Tag.id,
            )
            .where(models.TgUserSubscriptionTag.subscription_id == sub.id)
        )
        tag_names = sorted(r[0] for r in rows.all())
        result.append((sub, tag_names))
    return result


async def set_subscription_freshness(
    session, tg_id: int, pub_type: PublicationType, freshness: FreshnessWindow
) -> bool:
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return False
    result = await session.execute(
        select(models.TgUserSubscription).where(
            models.TgUserSubscription.user_id == user.id,
            models.TgUserSubscription.publication_type == pub_type,
        )
    )
    sub = result.scalar_one_or_none()
    if not sub:
        return False
    sub.freshness = freshness
    await session.commit()
    return True


async def set_subscription_notify(
    session,
    tg_id: int,
    pub_type: PublicationType,
    mode: NotifyMode,
    notify_time: _dt.time | None = None,
    notify_days_mask: int | None = None,
) -> bool:
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return False
    result = await session.execute(
        select(models.TgUserSubscription).where(
            models.TgUserSubscription.user_id == user.id,
            models.TgUserSubscription.publication_type == pub_type,
        )
    )
    sub = result.scalar_one_or_none()
    if not sub:
        return False
    sub.notify_mode = mode
    sub.notify_time = notify_time if mode == NotifyMode.scheduled else None
    if notify_days_mask is not None:
        sub.notify_days_mask = notify_days_mask
    await session.commit()
    return True


async def set_subscription_days(
    session,
    tg_id: int,
    pub_type: PublicationType,
    notify_days_mask: int,
) -> bool:
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return False
    result = await session.execute(
        select(models.TgUserSubscription).where(
            models.TgUserSubscription.user_id == user.id,
            models.TgUserSubscription.publication_type == pub_type,
        )
    )
    sub = result.scalar_one_or_none()
    if not sub:
        return False
    sub.notify_days_mask = notify_days_mask
    await session.commit()
    return True


def parse_notify_time(value: str) -> _dt.time | None:
    value = value.strip()
    for fmt in ("%H:%M", "%H.%M"):
        try:
            return _dt.datetime.strptime(value, fmt).time().replace(second=0, microsecond=0)
        except ValueError:
            continue
    return None


async def unsubscribe_tokens(session, tg_id: int, tokens: Iterable[str]):
    tag_repo = TagRepository(session)
    tags = await tag_repo.get_all()
    pub_types, tag_ids, unknown = parse_tokens(tokens, tags)

    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return {"removed_types": [], "removed_tags": [], "unknown": tokens}

    if not tokens:
        # full unsubscribe
        user.is_active = False
        user.refused_at = datetime.datetime.utcnow()
        # Clearing preferences/subscriptions would require cascading; simplest is to mark inactive.
        await session.commit()
        return {"removed_types": ["all"], "removed_tags": ["all"], "unknown": []}

    # partial remove tags from subscriptions and preferences
    removed_types = []
    removed_tags = []

    if pub_types:
        await session.execute(
            delete(SubscriptionRepository(session).model).where(
                SubscriptionRepository(session).model.user_id == user.id,
                SubscriptionRepository(session).model.publication_type.in_(pub_types),
            )
        )
        removed_types = pub_types

    if tag_ids:
        # delete from user_preferences
        await session.execute(
            delete(UserPreferenceRepository(session).model).where(
                UserPreferenceRepository(session).model.user_id == user.id,
                UserPreferenceRepository(session).model.tag_id.in_(tag_ids),
            )
        )
        # также убираем теги из подписок пользователя
        await session.execute(
            delete(models.TgUserSubscriptionTag).where(
                models.TgUserSubscriptionTag.subscription_id.in_(
                    select(models.TgUserSubscription.id).where(
                        models.TgUserSubscription.user_id == user.id
                    )
                ),
                models.TgUserSubscriptionTag.tag_id.in_(tag_ids),
            )
        )
        # Возвращаем имена тегов для отображения пользователю.
        name_rows = await session.execute(
            select(models.Tag.name).where(models.Tag.id.in_(tag_ids))
        )
        removed_tags = [r[0] for r in name_rows.all()]

    await session.commit()
    return {
        "removed_types": [str(t) for t in removed_types],
        "removed_tags": removed_tags,
        "unknown": unknown,
    }


async def get_preferences(session, tg_id: int):
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return {}
    q = (
        TagRepository(session)
        .base_query()
        .join(
            UserPreferenceRepository(session).model,
            UserPreferenceRepository(session).model.tag_id == TagRepository(session).model.id,
        )
        .where(UserPreferenceRepository(session).model.user_id == user.id)
    )
    rows = (await session.execute(q)).scalars().all()
    grouped: dict[models.TagCategory, list[str]] = {}
    for t in rows:
        grouped.setdefault(t.category, []).append(t.name)
    return grouped


async def _user_defaults_for_search(
    session, tg_id: int | None, pub_type: PublicationType
) -> tuple[list, FreshnessWindow]:
    """Возвращает (tag_ids подписки, freshness) по user/pub_type; дефолт — week."""
    if tg_id is None:
        return [], FreshnessWindow.week
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return [], FreshnessWindow.week
    sub = (
        await session.execute(
            select(models.TgUserSubscription).where(
                models.TgUserSubscription.user_id == user.id,
                models.TgUserSubscription.publication_type == pub_type,
            )
        )
    ).scalar_one_or_none()
    if sub is None:
        return [], FreshnessWindow.week
    tag_rows = (
        await session.execute(
            select(models.TgUserSubscriptionTag.tag_id).where(
                models.TgUserSubscriptionTag.subscription_id == sub.id
            )
        )
    ).all()
    tag_ids = [r[0] for r in tag_rows]
    freshness = getattr(sub, "freshness", FreshnessWindow.week)
    return tag_ids, freshness


async def search_publications(
    session,
    pub_type: PublicationType,
    tokens: Iterable[str],
    tg_id: int | None = None,
):
    tag_repo = TagRepository(session)
    tags = await tag_repo.get_all()
    tokens_list = list(tokens)
    _, explicit_tag_ids, _ = parse_tokens(tokens_list, tags)

    # Если пользователь пришёл без явных тегов — применяем его сохранённые
    # теги подписки и окно свежести (иначе он получит «всё подряд»).
    sub_tag_ids: list = []
    freshness = FreshnessWindow.week
    if not explicit_tag_ids:
        sub_tag_ids, freshness = await _user_defaults_for_search(session, tg_id, pub_type)
    tag_ids = explicit_tag_ids or sub_tag_ids

    cache_key = None
    cache_client = None
    try:
        cache_client = redis.from_url(get_settings().redis_url, decode_responses=True)
        cache_key = (
            f"search:{pub_type}:{freshness.value}:"
            f"{'-'.join(sorted([str(t) for t in tag_ids]))}"
        )
        if cache_client:
            cached = await cache_client.get(cache_key)
            if cached:
                data = json.loads(cached)
                return data
    except Exception:
        cache_client = None

    repo = PublicationRepository(session)
    base_filters = [repo.model.type == pub_type, repo.model.is_declined.is_(False)]
    q = repo.base_query().where(*base_filters)

    if tag_ids:
        q = (
            q.join(models.PublicationTag, models.PublicationTag.publication_id == repo.model.id)
            .where(models.PublicationTag.tag_id.in_(tag_ids))
            .group_by(repo.model.id)
            .having(func.count(func.distinct(models.PublicationTag.tag_id)) == len(tag_ids))
        )

    age_days = FRESHNESS_DAYS.get(freshness)
    if age_days is not None:
        cutoff = datetime.datetime.utcnow() - datetime.timedelta(days=age_days)
        q = q.where(
            (repo.model.vacancy_created_at.is_not(None))
            & (repo.model.vacancy_created_at >= cutoff)
        )

    result = await session.execute(
        q.order_by(repo.model.vacancy_created_at.desc().nulls_last()).limit(10)
    )
    pubs = list(result.scalars())

    if cache_client and cache_key:
        try:
            await cache_client.set(
                cache_key,
                json.dumps([{"title": p.title, "company": p.company, "url": p.url} for p in pubs]),
                ex=300,
            )
        except Exception:
            pass
    return pubs


async def block_user(session, tg_id: int) -> bool:
    """Mark user as refused and clear preferences/subscriptions"""
    user_repo = TgUserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        return False

    user.is_active = False
    user.refused_at = datetime.datetime.utcnow()

    await session.execute(
        delete(UserPreferenceRepository(session).model).where(
            UserPreferenceRepository(session).model.user_id == user.id
        )
    )
    await session.execute(
        delete(SubscriptionRepository(session).model).where(
            SubscriptionRepository(session).model.user_id == user.id
        )
    )
    await session.commit()
    return True
