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

    def scrape_employer(
        self, employer_id: str, max_pages: int = DEFAULT_PAGES, items_on_page: int = 100
    ) -> List[Dict]:
        results: List[Dict] = []
        for page in range(max_pages):
            params = {
                "employer_id": employer_id,
                "items_on_page": items_on_page,
                "page": page,
            }
            try:
                html = self._get_html(urljoin(BASE_URL, SEARCH_PATH), params=params)
            except Exception:
                logger.exception(
                    "hh search fetch failed",
                    extra={"employer_id": employer_id, "page": page},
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
                    results.append(item)
                    new_count += 1

            # Если страница не принесла новых объектов — пагинация исчерпана
            if new_count == 0:
                break

        return results

    def scrape_all(
        self, employer_ids: Iterable[str], max_pages: int = DEFAULT_PAGES
    ) -> List[Dict]:
        out: List[Dict] = []
        seen = set()
        for emp in employer_ids:
            for item in self.scrape_employer(emp, max_pages=max_pages):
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

    argp = argparse.ArgumentParser(description="Scrape hh.ru vacancies by employer_id")
    argp.add_argument(
        "-e",
        "--employer",
        required=True,
        help="employer_id (или несколько через запятую: 78638,1740)",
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
        help="Страниц пагинации на employer_id (по 100 вакансий)",
    )
    args = argp.parse_args()

    employer_ids = [e.strip() for e in args.employer.split(",") if e.strip()]
    parser = HHParser()
    items = parser.scrape_all(employer_ids, max_pages=args.max_pages)

    if args.output in ("-", "/dev/stdout"):
        json.dump(items, sys.stdout, ensure_ascii=False)
    else:
        save_to_file(items, args.output)
        print(args.output)


if __name__ == "__main__":
    main()
