from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import shlex
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import sentry_sdk
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from itstart_domain import PublicationType, TagCategory

from .config import Settings
from .models import Parser, ParsingResult, Publication, Tag
from .repositories import ParserRepository, PublicationRepository, TagRepository

logger = logging.getLogger(__name__)


class ParserExecutionError(RuntimeError):
    pass


@dataclass
class NormalizedItem:
    title: str
    company: str
    description: str
    url: str
    type: PublicationType
    created_at: datetime.datetime
    vacancy_created_at: datetime.datetime | None


@dataclass
class ParserRunStats:
    parser_id: str
    success: bool
    received: int
    saved: int


def _parse_datetime(
    value: Any, fallback: datetime.datetime | None
) -> datetime.datetime | None:
    if isinstance(value, datetime.datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.datetime.fromisoformat(value)
        except ValueError:
            return fallback
    elif isinstance(value, int | float):
        dt = datetime.datetime.fromtimestamp(value)
    else:
        return fallback

    if dt.tzinfo:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return dt


def _normalize_item(raw: dict[str, Any], now: datetime.datetime) -> NormalizedItem | None:
    title = str(raw.get("title") or "").strip()
    description = str(raw.get("description") or "").strip()
    url = str(raw.get("url") or "").strip()
    if not title or not description or not url:
        return None

    company = str(raw.get("company") or "Unknown").strip() or "Unknown"
    type_val = raw.get("type") or PublicationType.job.value
    try:
        pub_type = PublicationType(type_val)
    except ValueError:
        pub_type = PublicationType.job

    created_at = _parse_datetime(raw.get("created_at"), now) or now
    vacancy_created_at = _parse_datetime(raw.get("vacancy_created_at"), None)

    return NormalizedItem(
        title=title,
        company=company,
        description=description,
        url=url,
        type=pub_type,
        created_at=created_at,
        vacancy_created_at=vacancy_created_at,
    )


async def _execute_parser_command(command: str, cwd: str | None = None) -> list[dict[str, Any]]:
    tokens = shlex.split(command)
    if tokens and tokens[0] == "python":
        tokens[0] = sys.executable
    elif tokens and tokens[0].endswith(".py"):
        tokens = [sys.executable, *tokens]

    run_cwd = cwd if cwd and os.path.isdir(cwd) else None

    proc = await asyncio.create_subprocess_exec(
        *tokens,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=run_cwd,
    )
    stdout, stderr = await proc.communicate()
    out_text = (stdout or b"").decode()
    err_text = (stderr or b"").decode()
    if proc.returncode != 0:
        raise ParserExecutionError(
            f"Parser command failed with code {proc.returncode}",
            err_text,
        )

    if not out_text.strip():
        return []

    try:
        return json.loads(out_text)
    except json.JSONDecodeError:
        path = out_text.strip()
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        raise ParserExecutionError("Parser output is not valid JSON", err_text)


async def _recent_results(session: AsyncSession, parser_id) -> list[ParsingResult]:
    res = await session.execute(
        select(ParsingResult)
        .where(ParsingResult.parser_id == parser_id)
        .order_by(ParsingResult.date.desc())
        .limit(5)
    )
    return list(res.scalars())


def _failure_streak(results: Iterable[ParsingResult]) -> int:
    streak = 0
    for item in results:
        if item.success:
            break
        streak += 1
    return streak


def _is_due(parser: Parser, results: list[ParsingResult], now: datetime.datetime) -> bool:
    if not parser.is_active:
        return False
    if now < parser.parsing_start_time:
        return False
    last_result = results[0] if results else None
    if not last_result:
        return True

    if last_result.success:
        due_at = last_result.date + datetime.timedelta(minutes=parser.parsing_interval)
    else:
        streak = _failure_streak(results)
        delay = 15 if streak == 1 else 45
        due_at = last_result.date + datetime.timedelta(minutes=delay)
    return now >= due_at


# Синонимы тегов для автотеггинга. Значения — regex с word-boundaries, чтобы
# избежать ложных срабатываний (например, «разработки» не должно матчиться
# алиасом тега «разработчик»). Ключи — имена тегов в нижнем регистре.
TAG_ALIASES: dict[str, list[str]] = {
    # формат работы
    "remote": [r"\bremote\b", r"\bудал[её]нн\w*", r"\bдистанцион\w*", r"\bудал[её]нк\w*"],
    "office": [r"\boffice\b", r"\bофис\w*"],
    "hybrid": [r"\bhybrid\b", r"\bгибрид\w*"],
    # график (точные формулировки с data-qa у hh.ru)
    "full-time": [
        r"\bfull[- ]?time\b",
        r"\bfulltime\b",
        r"\bполный день\b",
        r"\bполная занятост\w*",
        r"\bполная рабочая\w*",
    ],
    "part-time": [
        r"\bpart[- ]?time\b",
        r"\bparttime\b",
        r"\bчастичная занятост\w*",
        r"\bнеполн\w*",
    ],
    # роли (морфология русского через \w{0,5})
    "разработчик": [r"\bразработчик\w{0,5}\b", r"\bdeveloper\b", r"\bинженер-программист\w{0,5}\b"],
    "тестировщик": [r"\bтестировщ\w{0,5}\b", r"\bqa\b", r"\btest engineer\w{0,5}\b"],
    "аналитик": [r"\bаналитик\w{0,5}\b", r"\banalyst\b"],
    "devops": [r"\bdevops\b", r"\bsre\b", r"\bsite reliability\b"],
    "дизайнер": [r"\bдизайн[еs]?р\w{0,5}\b", r"\bdesigner\b"],
    "менеджер": [r"\bменеджер\w{0,5}\b", r"\bmanager\b", r"\bproduct owner\b"],
}


def _match_tags(tags: Iterable[Tag], title: str, description: str) -> set[Any]:
    """Находит теги, совпадающие с текстом.

    Роли (category=occupation) ищутся только в title — иначе «Технический
    писатель», упоминающий «наших разработчиков», ложно получит тег
    «разработчик». Всё остальное (технологии, формат, график) матчится в
    объединённом тексте title+description.
    """
    title_hay = title.casefold()
    full_hay = f"{title} {description}".casefold()
    result: set[Any] = set()
    for tag in tags:
        key = tag.name.casefold()
        haystack = title_hay if tag.category == TagCategory.occupation else full_hay
        patterns = TAG_ALIASES.get(key)
        if patterns is None:
            if re.search(rf"\b{re.escape(key)}\b", haystack):
                result.add(tag.id)
            continue
        for pattern in patterns:
            if re.search(pattern, haystack):
                result.add(tag.id)
                break
    return result


async def retag_publications(session: AsyncSession) -> int:
    """Пересчитать publication_tags для всех публикаций.

    Удаляет существующие теги и применяет актуальный `_match_tags` с учётом
    TAG_ALIASES. Возвращает количество публикаций, обработанных.
    """
    from sqlalchemy import delete as sa_delete

    tag_repo = TagRepository(session)
    tags = await tag_repo.get_all()

    res = await session.execute(select(Publication))
    publications = list(res.scalars())

    # Удаляем старые связи одним запросом — быстрее чем по одной
    await session.execute(sa_delete(Publication.__table__.metadata.tables["publication_tags"]))
    await session.flush()

    pub_repo = PublicationRepository(session)
    for pub in publications:
        tag_ids = _match_tags(tags, pub.title or "", pub.description or "")
        if tag_ids:
            await pub_repo.add_tags(pub.id, tag_ids)
    await session.commit()
    return len(publications)


async def _ingest_items(
    session: AsyncSession,
    parser: Parser,
    items: list[dict[str, Any]],
    tags: list[Tag],
    settings: Settings,
) -> int:
    pub_repo = PublicationRepository(session)
    saved = 0
    now = datetime.datetime.utcnow()
    max_age = datetime.timedelta(days=settings.publication_max_age_days)

    for raw in items:
        normalized = _normalize_item(raw, now)
        if not normalized:
            continue

        if normalized.vacancy_created_at is None:
            if not settings.publication_accept_missing_date:
                logger.info(
                    "skip publication without vacancy_created_at",
                    extra={"url": normalized.url, "parser_id": str(parser.id)},
                )
                continue
            logger.warning(
                "accepting publication without real publish date",
                extra={"url": normalized.url, "parser_id": str(parser.id)},
            )
        elif (now - normalized.vacancy_created_at) > max_age:
            logger.info(
                "skip stale publication",
                extra={
                    "url": normalized.url,
                    "age_days": (now - normalized.vacancy_created_at).days,
                    "parser_id": str(parser.id),
                },
            )
            continue

        duplicate = await pub_repo.exists_duplicate(
            url=normalized.url,
            title=normalized.title,
            company=normalized.company,
            vacancy_created_at=normalized.vacancy_created_at,
        )
        if duplicate:
            continue

        pub = Publication(
            title=normalized.title,
            description=normalized.description,
            type=normalized.type,
            company=normalized.company,
            url=normalized.url,
            source_id=parser.id,
            created_at=normalized.created_at,
            vacancy_created_at=normalized.vacancy_created_at,
            status="new",
            is_declined=False,
        )
        session.add(pub)
        await session.flush()

        tag_ids = _match_tags(tags, normalized.title, normalized.description)
        if tag_ids:
            await pub_repo.add_tags(pub.id, tag_ids)

        saved += 1
    return saved


async def run_due_parsers(
    session: AsyncSession, settings: Settings, now: datetime.datetime | None = None
) -> list[ParserRunStats]:
    """Run all parsers that are due, persist publications and parsing results."""

    repo = ParserRepository(session)
    tag_repo = TagRepository(session)
    tags = await tag_repo.get_all()
    parsers = await repo.list_active()
    stats: list[ParserRunStats] = []
    now = now or datetime.datetime.utcnow()

    for parser in parsers:
        recent = await _recent_results(session, parser.id)
        if not _is_due(parser, recent, now):
            continue

        success = False
        received = 0
        saved = 0
        try:
            items = await _execute_parser_command(
                parser.executable_file_path, cwd=settings.parsers_workdir
            )
            received = len(items)
            saved = await _ingest_items(session, parser, items, tags, settings)
            parser.last_parsed_at = now
            success = True
        except Exception as exc:  # pragma: no cover - network/cmd errors
            logger.exception("Parser execution failed", extra={"parser_id": str(parser.id)})
            sentry_sdk.capture_exception(exc)

        session.add(
            ParsingResult(
                date=now,
                parser_id=parser.id,
                success=success,
                received_amount=received,
            )
        )
        await session.commit()
        stats.append(
            ParserRunStats(
                parser_id=str(parser.id), success=success, received=received, saved=saved
            )
        )

    return stats


async def run_parsers_once(
    session_maker: async_sessionmaker[AsyncSession], settings: Settings
) -> list[ParserRunStats]:
    async with session_maker() as session:
        return await run_due_parsers(session, settings)
