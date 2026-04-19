import datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from itstart_core_api import models
from itstart_core_api.auth import _create_access_token
from itstart_core_api.config import Settings, get_settings
from itstart_core_api.dependencies import get_db_session
from itstart_core_api.main import create_app
from itstart_core_api.security import hash_password


@pytest.mark.asyncio
async def test_parsers_crud(monkeypatch):
    monkeypatch.setenv("POSTGRES_DSN", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("SECRET_KEY", "secret")
    settings = Settings(access_token_ttl_sec=3600)
    app = create_app(settings)
    engine = create_async_engine(settings.database_url, future=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)

    async def override_get_db_session():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_get_db_session
    app.dependency_overrides[get_settings] = lambda: settings

    async with Session() as session:
        admin = models.AdminUser(
            id=uuid4(),
            username="root",
            password_hash=hash_password("root"),
            role=models.AdminRole.admin,
            is_active=True,
            created_at=datetime.datetime.utcnow(),
        )
        session.add(admin)
        await session.commit()

    token = _create_access_token(settings, str(admin.id))
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    start_time = datetime.datetime.utcnow()
    resp = client.post(
        "/admin/parsers",
        headers=headers,
        params={
            "source_name": "parser1",
            "executable_file_path": "/bin/parser",
            "type": "api_client",
            "parsing_interval": 10,
            "parsing_start_time": start_time.isoformat(),
            "is_active": True,
        },
    )
    assert resp.status_code == 201, resp.text
    parser_id = resp.json()["id"]

    resp = client.get("/admin/parsers", headers=headers)
    assert resp.status_code == 200
    assert len(resp.json()) == 1

    resp = client.patch(
        f"/admin/parsers/{parser_id}",
        headers=headers,
        params={"parsing_interval": 20, "is_active": False},
    )
    assert resp.status_code == 200
    assert resp.json()["parsing_interval"] == 20
    assert resp.json()["is_active"] is False

    resp = client.post(f"/admin/parsers/{parser_id}/enable", headers=headers)
    assert resp.status_code == 204

    resp = client.get("/admin/parsers", headers=headers)
    assert resp.json()[0]["is_active"] is True

    resp = client.post(f"/admin/parsers/{parser_id}/disable", headers=headers)
    assert resp.status_code == 204


def _load_podlodka_module():
    import importlib
    import sys
    from pathlib import Path

    parsers_dir = Path(__file__).resolve().parent.parent / "parsers"
    sys.path.insert(0, str(parsers_dir))
    try:
        return importlib.import_module("podlodka_parser")
    finally:
        # keep sys.path modification; modules already imported from here
        pass


def _podlodka_html(date_text: str) -> str:
    # _parse_conference_rows ищет текст "Расписание конференций" и поднимается
    # ровно на 5 уровней вверх, чтобы достать контейнер с .t513__row.
    return f"""
    <html><body>
      <section>
        <div class="outer">
          <div class="mid">
            <div class="inner">
              <h2><span>Расписание конференций</span></h2>
            </div>
            <div class="t513__row">
              <div class="t513__time">{date_text}</div>
              <div class="t513__title">Some Crew</div>
              <div class="t513__text">descr</div>
              <a href="/crew/something">link</a>
            </div>
          </div>
        </div>
      </section>
    </body></html>
    """


def test_podlodka_heuristic_shifts_past_dates_to_next_year(monkeypatch):
    """Если день-месяц уже прошли — год должен быть следующий."""
    from bs4 import BeautifulSoup

    pp = _load_podlodka_module()

    class _FakeDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 15, tzinfo=tz)

    monkeypatch.setattr(pp, "datetime", _FakeDatetime)

    # 20 апреля уже прошло к 15 июня 2026 → должно стать 2027
    soup = BeautifulSoup(_podlodka_html("20 апреля"), "html.parser")
    rows = pp._parse_conference_rows(soup)
    assert len(rows) == 1
    assert rows[0]["vacancy_created_at"] == "2027-04-20T00:00:00+00:00"

    # 1 июля ещё впереди 15 июня → 2026
    soup2 = BeautifulSoup(_podlodka_html("1 июля"), "html.parser")
    rows2 = pp._parse_conference_rows(soup2)
    assert rows2[0]["vacancy_created_at"] == "2026-07-01T00:00:00+00:00"


def test_podlodka_heuristic_unknown_month_returns_none(monkeypatch):
    from bs4 import BeautifulSoup

    pp = _load_podlodka_module()

    class _FakeDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 15, tzinfo=tz)

    monkeypatch.setattr(pp, "datetime", _FakeDatetime)

    soup = BeautifulSoup(_podlodka_html("some garbage"), "html.parser")
    rows = pp._parse_conference_rows(soup)
    assert len(rows) == 1
    assert rows[0]["vacancy_created_at"] is None


def _load_hh_module():
    import importlib
    import sys
    from pathlib import Path

    parsers_dir = Path(__file__).resolve().parent.parent / "parsers"
    if str(parsers_dir) not in sys.path:
        sys.path.insert(0, str(parsers_dir))
    return importlib.import_module("hh_parser")


def _hh_detail_html(date_posted: str, valid_through: str | None) -> str:
    import json

    ld = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": "Стажёр в Т-Банке",
        "description": "<p>Мы ищем стажёра.</p><p>Требования: Python, SQL.</p>",
        "hiringOrganization": {"@type": "Organization", "name": "Т-Банк"},
        "datePosted": date_posted,
    }
    if valid_through:
        ld["validThrough"] = valid_through
    return f"""
    <html><body>
      <h1 data-qa="vacancy-title">Стажёр в Т-Банке</h1>
      <a data-qa="vacancy-company-name">Т-Банк</a>
      <div data-qa="vacancy-description">Описание</div>
      <script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>
    </body></html>
    """


def _hh_search_html() -> str:
    return """
    <html><body>
      <div data-qa="vacancy-serp__vacancy">
        <a data-qa="serp-item__title" href="https://hh.ru/vacancy/111222?hhtmFrom=x">
          Стажёр
        </a>
      </div>
      <div data-qa="vacancy-serp__vacancy">
        <a data-qa="serp-item__title" href="https://hh.ru/vacancy/333444?hhtmFrom=x">
          Разработчик
        </a>
      </div>
    </body></html>
    """


def test_hh_parser_extracts_dates_from_jsonld(monkeypatch):
    pp = _load_hh_module()

    search_html = _hh_search_html()
    detail_111 = _hh_detail_html(
        "2026-04-15T16:06:57.229+03:00", "2026-05-15T16:06:57.229+03:00"
    )
    detail_333 = _hh_detail_html("2026-03-01T09:00:00+03:00", None)

    call_log: list[str] = []

    def fake_get_html(self, url, params=None):
        call_log.append(url)
        if "/search/vacancy" in url:
            return search_html
        if "111222" in url:
            return detail_111
        if "333444" in url:
            return detail_333
        return ""

    monkeypatch.setattr(pp.HHParser, "_get_html", fake_get_html)

    parser = pp.HHParser()
    items = parser.scrape_employer("78638", max_pages=1)

    assert len(items) == 2

    by_url = {item["url"]: item for item in items}
    first = by_url["https://hh.ru/vacancy/111222"]
    assert first["title"] == "Стажёр в Т-Банке"
    assert first["company"] == "Т-Банк"
    assert first["vacancy_created_at"] == "2026-04-15T16:06:57.229+03:00"
    assert first["deadline_at"] == "2026-05-15T16:06:57.229+03:00"
    assert first["type"] == "job"

    second = by_url["https://hh.ru/vacancy/333444"]
    assert second["deadline_at"] is None  # validThrough отсутствует


def test_hh_parser_fallback_when_no_jsonld(monkeypatch):
    pp = _load_hh_module()

    search_html = """
    <html><body>
      <div data-qa="vacancy-serp__vacancy">
        <a data-qa="serp-item__title" href="https://hh.ru/vacancy/999">X</a>
      </div>
    </body></html>
    """
    detail_html = """
    <html><body>
      <h1 data-qa="vacancy-title">Без ld+json</h1>
      <a data-qa="vacancy-company-name">NoCo</a>
      <div data-qa="vacancy-description">fallback desc</div>
    </body></html>
    """

    def fake_get_html(self, url, params=None):
        return search_html if "/search/vacancy" in url else detail_html

    monkeypatch.setattr(pp.HHParser, "_get_html", fake_get_html)

    items = pp.HHParser().scrape_employer("0", max_pages=1)
    assert len(items) == 1
    assert items[0]["vacancy_created_at"] is None
    assert items[0]["title"] == "Без ld+json"
