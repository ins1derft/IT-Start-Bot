"""
Парсер вакансий hh.ru по employer_id.

Используется публичная страница `/search/vacancy?employer_id=X` и JSON-LD
микроразметка (`application/ld+json`, @type=JobPosting) на detail-странице
каждой вакансии. API `api.hh.ru` требует OAuth-приложение и регулярно
отдаёт 403 зарубежным IP, поэтому здесь идём через HTML.

Пример:
    python3 parsers/hh_parser.py --employer 78638 --output -

Можно передать несколько employer_id:
    python3 parsers/hh_parser.py --employer 78638,1740 --output -

При необходимости обхода геоблока клиент уважает переменные среды
`HTTPS_PROXY`/`HTTP_PROXY` (requests.Session по умолчанию `trust_env=True`).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from sentry_service import get_service_logger, init_sentry

BASE_URL = "https://hh.ru"
SEARCH_PATH = "/search/vacancy"
DEFAULT_PAGES = 3  # по 100 вакансий на страницу; >300 — вряд ли нужно

logger = get_service_logger("hh_parser")


class HHParser:
    def __init__(
        self,
        session: Optional[requests.Session] = None,
        timeout: float = 20.0,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ru,en;q=0.9",
            }
        )

    def _get_html(self, url: str, params: Optional[dict] = None) -> str:
        resp = self.session.get(url, params=params, timeout=self.timeout)
        if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
            resp.encoding = resp.apparent_encoding or "utf-8"
        resp.raise_for_status()
        return resp.text

    _VACANCY_URL_RE = re.compile(r"^https?://hh\.ru/vacancy/\d+/?$")

    def _extract_urls_from_search(self, html: str) -> List[str]:
        soup = BeautifulSoup(html, "html.parser")
        urls: List[str] = []
        seen = set()
        for a in soup.select('[data-qa="serp-item__title"]'):
            href = a.get("href") or ""
            if not href:
                continue
            # нормализуем — убираем query-параметры hhtmFrom и пр.
            clean = href.split("?", 1)[0]
            full = urljoin(BASE_URL, clean)
            # отсекаем рекламу (adsrv.hh.ru/click и т.п.)
            if not self._VACANCY_URL_RE.match(full):
                continue
            if full not in seen:
                urls.append(full)
                seen.add(full)
        return urls

    @staticmethod
    def _extract_ld_json(soup: BeautifulSoup) -> Optional[dict]:
        for script in soup.find_all("script", {"type": "application/ld+json"}):
            payload = script.string or script.get_text() or ""
            if not payload.strip():
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("@type") == "JobPosting":
                return data
        return None

    @staticmethod
    def _html_to_text(html: str) -> str:
        soup = BeautifulSoup(html or "", "html.parser")
        parts = []
        for p in soup.find_all(["p", "li"]):
            text = p.get_text(" ", strip=True)
            if text:
                parts.append(text)
        if parts:
            return "\n\n".join(parts)
        return soup.get_text(" ", strip=True)

    def fetch_detail(self, url: str) -> Optional[Dict]:
        html = self._get_html(url)
        soup = BeautifulSoup(html, "html.parser")
        ld = self._extract_ld_json(soup)

        if ld is None:
            logger.warning("hh: JobPosting JSON-LD not found", extra={"url": url})
            # fallback — title из data-qa
            title_el = soup.select_one('[data-qa="vacancy-title"]')
            company_el = soup.select_one('[data-qa="vacancy-company-name"]')
            desc_el = soup.select_one('[data-qa="vacancy-description"]')
            if not title_el or not desc_el:
                return None
            return {
                "title": title_el.get_text(" ", strip=True),
                "company": company_el.get_text(" ", strip=True) if company_el else "hh.ru",
                "description": desc_el.get_text(" ", strip=True),
                "url": url,
                "type": "job",
                "vacancy_created_at": None,
                "created_at": None,
            }

        title = str(ld.get("title") or "").strip()
        organization = ld.get("hiringOrganization") or {}
        company = str(organization.get("name") or "hh.ru").strip() or "hh.ru"
        description_html = str(ld.get("description") or "")
        description = self._html_to_text(description_html)
        published = ld.get("datePosted")
        valid_through = ld.get("validThrough")

        # HH не кладёт employmentType/jobLocationType в JSON-LD — информация
        # рендерится в DOM через data-qa атрибуты. Забираем их и подклеиваем
        # к description, чтобы автотеггер (_match_tags + TAG_ALIASES) находил
        # "полный день"/"гибрид"/"удалённо".
        dom_extra_selectors = [
            "common-employment-text",
            "work-schedule-by-days-text",
            "working-hours-text",
            "work-formats-text",
        ]
        extras: List[str] = []
        for qa in dom_extra_selectors:
            el = soup.select_one(f'[data-qa="{qa}"]')
            if el is not None:
                text = el.get_text(" ", strip=True)
                if text:
                    extras.append(text)

        if extras:
            description = description + "\n\n" + "\n".join(extras)

        if not title or not description:
            return None

        return {
            "title": title,
            "company": company,
            "description": description,
            "url": url,
            "type": "job",
            "vacancy_created_at": published,
            "created_at": published,
            "deadline_at": valid_through,
        }

    def scrape_search(
        self,
        employer_id: Optional[str] = None,
        text: Optional[str] = None,
        employment: Optional[str] = None,
        pub_type: str = "job",
        max_pages: int = DEFAULT_PAGES,
        items_on_page: int = 100,
    ) -> List[Dict]:
        """Обход hh.ru/search/vacancy по любому из параметров.

        - employer_id задан → вакансии этой компании.
        - text задан → текстовый поиск по всему hh (как на живом сайте).
        - employment задан → hh фильтр по занятости (probation для стажировок
          и т. п.).
        - pub_type — какое значение type проставить в output items (по умолчанию
          'job'; для стажировок — 'internship').
        """
        results: List[Dict] = []
        for page in range(max_pages):
            params: Dict[str, object] = {
                "items_on_page": items_on_page,
                "page": page,
            }
            if employer_id:
                params["employer_id"] = employer_id
            if text:
                params["text"] = text
            if employment:
                params["employment"] = employment
            try:
                html = self._get_html(urljoin(BASE_URL, SEARCH_PATH), params=params)
            except Exception:
                logger.exception(
                    "hh search fetch failed",
                    extra={
                        "employer_id": employer_id,
                        "text": text,
                        "employment": employment,
                        "page": page,
                    },
                )
                break

            urls = self._extract_urls_from_search(html)
            if not urls:
                break

            new_count = 0
            for url in urls:
                try:
                    item = self.fetch_detail(url)
                except Exception:
                    logger.exception("hh detail fetch failed", extra={"url": url})
                    continue
                if item:
                    item["type"] = pub_type
                    results.append(item)
                    new_count += 1

            if new_count == 0:
                break

        return results

    # Обратная совместимость для старых тестов/скриптов.
    def scrape_employer(
        self, employer_id: str, max_pages: int = DEFAULT_PAGES, items_on_page: int = 100
    ) -> List[Dict]:
        return self.scrape_search(
            employer_id=employer_id, max_pages=max_pages, items_on_page=items_on_page
        )

    def scrape_all(
        self,
        employer_ids: Iterable[str] = (),
        text_queries: Iterable[str] = (),
        employment: Optional[str] = None,
        pub_type: str = "job",
        max_pages: int = DEFAULT_PAGES,
    ) -> List[Dict]:
        out: List[Dict] = []
        seen = set()
        # Если задан employment без employer/text — делаем один глобальный обход
        if not employer_ids and not text_queries and employment:
            for item in self.scrape_search(
                employment=employment, pub_type=pub_type, max_pages=max_pages
            ):
                if item["url"] in seen:
                    continue
                seen.add(item["url"])
                out.append(item)
            return out
        for emp in employer_ids:
            for item in self.scrape_search(
                employer_id=emp,
                employment=employment,
                pub_type=pub_type,
                max_pages=max_pages,
            ):
                if item["url"] in seen:
                    continue
                seen.add(item["url"])
                out.append(item)
        for query in text_queries:
            for item in self.scrape_search(
                text=query,
                employment=employment,
                pub_type=pub_type,
                max_pages=max_pages,
            ):
                if item["url"] in seen:
                    continue
                seen.add(item["url"])
                out.append(item)
        return out


def save_to_file(items: List[Dict], output_path: str) -> str:
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    return str(out_path)


def main() -> None:
    init_sentry("hh_parser")

    argp = argparse.ArgumentParser(
        description="Scrape hh.ru vacancies by employer_id and/or text query"
    )
    argp.add_argument(
        "-e",
        "--employer",
        help="employer_id (или несколько через запятую: 78638,1740)",
    )
    argp.add_argument(
        "-t",
        "--text",
        help="Ключевое слово / фраза для поиска по всему hh (как text= на сайте). "
        "Несколько — через запятую",
    )
    argp.add_argument(
        "--employment",
        help="Фильтр hh employment: probation (стажировка), full, part и т. п.",
    )
    argp.add_argument(
        "--pub-type",
        default="job",
        choices=["job", "internship", "conference", "contest"],
        help="Значение поля type в итоговом JSON (по умолчанию job).",
    )
    argp.add_argument(
        "-o",
        "--output",
        default="-",
        help="Path to write JSON; '-' or /dev/stdout prints to stdout",
    )
    argp.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_PAGES,
        help="Страниц пагинации (по 100 вакансий)",
    )
    args = argp.parse_args()

    employer_ids = [e.strip() for e in (args.employer or "").split(",") if e.strip()]
    text_queries = [t.strip() for t in (args.text or "").split(",") if t.strip()]
    if not employer_ids and not text_queries and not args.employment:
        argp.error("задайте --employer, --text и/или --employment")

    parser = HHParser()
    items = parser.scrape_all(
        employer_ids=employer_ids,
        text_queries=text_queries,
        employment=args.employment,
        pub_type=args.pub_type,
        max_pages=args.max_pages,
    )

    if args.output in ("-", "/dev/stdout"):
        json.dump(items, sys.stdout, ensure_ascii=False)
    else:
        save_to_file(items, args.output)
        print(args.output)


if __name__ == "__main__":
    main()
