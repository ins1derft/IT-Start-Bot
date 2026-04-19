import datetime
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from itstart_core_api import models
from itstart_core_api.repositories import TagRepository
from itstart_domain import FreshnessWindow, NotifyMode, PublicationType, TagCategory
from itstart_tg_bot.service import (
    block_user,
    get_preferences,
    get_subscriptions,
    parse_notify_time,
    parse_tokens,
    search_publications,
    set_subscription_freshness,
    set_subscription_notify,
    split_tokens,
    subscribe_tokens,
    unsubscribe_tokens,
)


def make_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    return engine, Session


@pytest.mark.asyncio
async def test_parse_tokens_and_subscribe():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("remote", TagCategory.format)
        tag_repo.create("python", TagCategory.language)
        tag_repo.create("разработчик", TagCategory.occupation)
        tag_repo.create("ios", TagCategory.platform)
        await session.commit()

        tokens = ["jobs", "remote", "#python", "разработчик", "ios", "unknown"]
        tags = await tag_repo.get_all()
        types, tag_ids, unknown = parse_tokens(tokens, tags)
        assert PublicationType.job in types
        assert len(tag_ids) == 4
        assert "unknown" in unknown

        result = await subscribe_tokens(session, tg_id=123, tokens=tokens)
        assert result["types"]
        # preferences saved
        prefs = await get_preferences(session, 123)
        assert TagCategory.format in prefs

        # Unsubscribe tags only
        out = await unsubscribe_tokens(session, 123, ["remote"])
        assert out["removed_tags"]

        # Full unsubscribe
        out = await unsubscribe_tokens(session, 123, [])
        assert "all" in out["removed_types"]


@pytest.mark.asyncio
async def test_search_publications():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)

    async with Session() as session:
        tag_repo = TagRepository(session)
        t = tag_repo.create("python", TagCategory.language)
        await session.commit()
        pub = models.Publication(
            id=uuid4(),
            title="Py Dev",
            description="",
            type=PublicationType.job,
            company="Co",
            url="u",
            created_at=datetime.datetime.utcnow(),
            vacancy_created_at=datetime.datetime.utcnow(),
            status="new",
        )
        session.add(pub)
        session.add(models.PublicationTag(publication_id=pub.id, tag_id=t.id))
        await session.commit()

        pubs = await search_publications(session, PublicationType.job, ["python"])
        assert len(pubs) == 1


def test_split_tokens():
    txt = "jobs  remote, #python"
    assert split_tokens(txt) == ["jobs", "remote", "#python"]


@pytest.mark.asyncio
async def test_block_user_clears_preferences_and_subscriptions():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)

    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("remote", TagCategory.format)
        tag_repo.create("разработчик", TagCategory.occupation)
        tag_repo.create("python", TagCategory.language)
        await session.commit()

        # create subscriptions
        await subscribe_tokens(
            session, tg_id=321, tokens=["jobs", "remote", "разработчик", "python"]
        )
        prefs_before = await get_preferences(session, 321)
        assert prefs_before

        await block_user(session, 321)

        # verify user inactive and data removed
        user = (
            await session.execute(select(models.TgUser).where(models.TgUser.tg_id == 321))
        ).scalar_one()
        assert user.is_active is False
        prefs = await get_preferences(session, 321)
        assert prefs == {}


@pytest.mark.asyncio
async def test_subscribe_requires_type_and_details():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("python", TagCategory.language)
        tag_repo.create("разработчик", TagCategory.occupation)
        await session.commit()

        # No publication type
        with pytest.raises(ValueError):
            await subscribe_tokens(session, tg_id=999, tokens=["python"])

        # Type provided without occupation — now allowed
        result = await subscribe_tokens(session, tg_id=999, tokens=["jobs", "python"])
        assert PublicationType.job in result["types"]


@pytest.mark.asyncio
async def test_subscribe_saves_freshness_and_set_subscription_freshness_updates_it():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("python", TagCategory.language)
        await session.commit()

        result = await subscribe_tokens(
            session,
            tg_id=555,
            tokens=["jobs", "python"],
            freshness=FreshnessWindow.three_days,
        )
        assert result["freshness"] == FreshnessWindow.three_days

        subs = await get_subscriptions(session, 555)
        assert len(subs) == 1
        assert subs[0].freshness == FreshnessWindow.three_days

        ok = await set_subscription_freshness(
            session, 555, PublicationType.job, FreshnessWindow.month
        )
        assert ok is True

        subs_after = await get_subscriptions(session, 555)
        assert subs_after[0].freshness == FreshnessWindow.month


@pytest.mark.asyncio
async def test_subscribe_defaults_to_week_when_freshness_not_provided():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("python", TagCategory.language)
        await session.commit()

        await subscribe_tokens(session, tg_id=556, tokens=["jobs", "python"])
        subs = await get_subscriptions(session, 556)
        assert subs[0].freshness == FreshnessWindow.week


@pytest.mark.asyncio
async def test_set_subscription_notify_mode_and_time():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("python", TagCategory.language)
        await session.commit()

        await subscribe_tokens(session, tg_id=600, tokens=["jobs", "python"])

        import datetime

        ok = await set_subscription_notify(
            session,
            600,
            PublicationType.job,
            NotifyMode.scheduled,
            datetime.time(9, 30),
        )
        assert ok is True

        subs = await get_subscriptions(session, 600)
        assert subs[0].notify_mode == NotifyMode.scheduled
        assert subs[0].notify_time == datetime.time(9, 30)

        # переключение на off — notify_time сбрасывается
        ok = await set_subscription_notify(
            session, 600, PublicationType.job, NotifyMode.off
        )
        assert ok is True
        subs = await get_subscriptions(session, 600)
        assert subs[0].notify_mode == NotifyMode.off
        assert subs[0].notify_time is None


def test_parse_notify_time_accepts_valid_formats():
    import datetime

    assert parse_notify_time("09:00") == datetime.time(9, 0)
    assert parse_notify_time("18:30") == datetime.time(18, 30)
    assert parse_notify_time("9.00") == datetime.time(9, 0)
    assert parse_notify_time("garbage") is None
    assert parse_notify_time("25:00") is None


@pytest.mark.asyncio
async def test_search_uses_subscription_tags_and_freshness_when_tokens_empty():
    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)

    async with Session() as session:
        tag_repo = TagRepository(session)
        python_tag = tag_repo.create("python", TagCategory.language)
        java_tag = tag_repo.create("java", TagCategory.language)
        await session.commit()

        # подписка с тегом python + freshness=week
        await subscribe_tokens(
            session,
            tg_id=12345,
            tokens=["jobs", "python"],
            freshness=FreshnessWindow.week,
        )

        now = datetime.datetime.utcnow()

        fresh_python = models.Publication(
            id=uuid4(),
            title="Python fresh",
            description="d",
            type=PublicationType.job,
            company="ACME",
            url="url-python-fresh",
            created_at=now,
            vacancy_created_at=now,
            status="ready",
            is_declined=False,
        )
        stale_python = models.Publication(
            id=uuid4(),
            title="Python stale",
            description="d",
            type=PublicationType.job,
            company="ACME",
            url="url-python-stale",
            created_at=now,
            vacancy_created_at=now - datetime.timedelta(days=30),
            status="ready",
            is_declined=False,
        )
        fresh_java = models.Publication(
            id=uuid4(),
            title="Java fresh",
            description="d",
            type=PublicationType.job,
            company="ACME",
            url="url-java-fresh",
            created_at=now,
            vacancy_created_at=now,
            status="ready",
            is_declined=False,
        )
        session.add_all([fresh_python, stale_python, fresh_java])
        await session.flush()
        session.add_all(
            [
                models.PublicationTag(publication_id=fresh_python.id, tag_id=python_tag.id),
                models.PublicationTag(publication_id=stale_python.id, tag_id=python_tag.id),
                models.PublicationTag(publication_id=fresh_java.id, tag_id=java_tag.id),
            ]
        )
        await session.commit()

        pubs = await search_publications(
            session, PublicationType.job, tokens=[], tg_id=12345
        )
        titles = {p.title for p in pubs}
        # Только fresh_python: java фильтруется тегом подписки,
        # stale_python — freshness=week (7 дней) отсекает возраст 30 дней.
        assert titles == {"Python fresh"}


@pytest.mark.asyncio
async def test_unsubscribe_returns_tag_names_and_removes_from_subscription():
    from itstart_tg_bot.service import get_subscriptions_with_tags

    engine, Session = make_session()
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    async with Session() as session:
        tag_repo = TagRepository(session)
        tag_repo.create("python", TagCategory.language)
        tag_repo.create("remote", TagCategory.format)
        await session.commit()

        await subscribe_tokens(
            session, tg_id=7777, tokens=["jobs", "python", "remote"]
        )

        result = await unsubscribe_tokens(session, 7777, ["remote"])
        assert result["removed_tags"] == ["remote"]  # имена, а не UUID

        items = await get_subscriptions_with_tags(session, 7777)
        assert len(items) == 1
        _sub, tag_names = items[0]
        assert tag_names == ["python"]
