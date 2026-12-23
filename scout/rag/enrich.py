"""Fetch each job's detail page once and keep its full description.

Why: listing snippets are ~30 characters, and retrieval can't be better than
the documents it searches. This step turns "DevOps Engineer" into the actual
requirements, tech stack and conditions.

Extraction order:
1. schema.org JobPosting JSON-LD (structured, published for search engines,
   the cleanest source when present).
2. Visible text of the page's <main>/<article> (fallback; noisier).

Politeness rules, which also keep runs fast:
- robots.txt is respected.
- A 403 or 429 from a host stops all further requests to that host for this
  run: the site is saying no (403) or "slow down" (429). We never retry with
  different headers to get around a block.
- A delay between requests; results (including failures) are cached, so
  each page is fetched at most once (failures retried after a week).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from findwork.sources.base import USER_AGENT
from scout.data.details import DetailCache, DetailRecord, utcnow
from scout.data.repository import Job

logger = logging.getLogger(__name__)

MIN_TEXT_CHARS = 200  # shorter "descriptions" are usually cookie banners or error pages
MAX_TEXT_CHARS = 20_000


@dataclass
class EnrichReport:
    fetched: int = 0
    cached: int = 0
    failed: dict[str, int] = field(default_factory=dict)  # status -> count
    skipped_hosts: set[str] = field(default_factory=set)

    def summary(self) -> str:
        failed = ", ".join(f"{count} {status}" for status, count in sorted(self.failed.items())) or "none"
        hosts = f"; stopped asking {', '.join(sorted(self.skipped_hosts))}" if self.skipped_hosts else ""
        return f"fetched {self.fetched}, already cached {self.cached}, failed: {failed}{hosts}"


def html_to_text(html: str) -> str:
    """HTML fragment -> plain text that keeps paragraph and list structure (the chunker relies on it)."""
    soup = BeautifulSoup(html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        # One line per item, even when the item wraps its text in <p> (common in rich-text editors).
        li.replace_with(f"\n- {li.get_text(' ', strip=True)}")
    for block in soup.find_all(["p", "div", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "section"]):
        block.insert_before("\n\n")
        block.insert_after("\n\n")
    text = soup.get_text()
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _jsonld_items(soup: BeautifulSoup) -> Iterable[dict]:
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        yield from (item for item in items if isinstance(item, dict))


def extract_description(html: str) -> tuple[str, str]:
    """Return (text, method) with method "jsonld" or "html"; ("", "") when nothing usable."""
    soup = BeautifulSoup(html, "html.parser")
    for item in _jsonld_items(soup):
        types = item.get("@type")
        if "JobPosting" in (types if isinstance(types, list) else [types]) and item.get("description"):
            text = html_to_text(str(item["description"]))
            if len(text) >= MIN_TEXT_CHARS:
                return text[:MAX_TEXT_CHARS], "jsonld"

    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "form", "aside", "svg"]):
        tag.decompose()
    container = soup.find("main") or soup.find("article") or soup.body
    if container is not None:
        text = html_to_text(str(container))
        if len(text) >= MIN_TEXT_CHARS:
            return text[:MAX_TEXT_CHARS], "html"
    return "", ""


class Robots:
    """robots.txt checker with one cached parser per host."""

    def __init__(self, session: requests.Session) -> None:
        self._session = session
        self._parsers: dict[str, RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        host = f"{parts.scheme}://{parts.netloc}"
        if host not in self._parsers:
            parser = RobotFileParser()
            try:
                response = self._session.get(f"{host}/robots.txt", timeout=15)
                # No robots.txt (404) means everything is allowed; other errors: be conservative.
                parser.parse(response.text.splitlines() if response.ok else [])
                self._parsers[host] = parser if response.ok or response.status_code == 404 else None
            except requests.RequestException:
                self._parsers[host] = None
        parser = self._parsers[host]
        return parser is not None and parser.can_fetch(USER_AGENT, url)


def _site(url: str) -> str:
    """'https://o2.jobs.cz/pd/1' -> 'jobs.cz': a block applies to the whole site, not one subdomain."""
    return ".".join(urlsplit(url).netloc.lower().split(".")[-2:])


def make_session() -> requests.Session:
    # Same identity the collector already uses for these sites.
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "cs,en;q=0.8"})
    return session


def enrich(
    jobs: Iterable[Job],
    cache: DetailCache,
    *,
    session: requests.Session | None = None,
    delay_seconds: float = 1.0,
    limit: int | None = None,
    now: Callable[[], datetime] = utcnow,
    sleep: Callable[[float], None] = time.sleep,
) -> EnrichReport:
    """Fetch missing detail pages into `cache`. Never raises for network problems."""
    session = session or make_session()
    robots = Robots(session)
    report = EnrichReport()

    def record(job: Job, status: str, http_status: int | None = None, text: str = "", method: str = "") -> None:
        cache.put(DetailRecord(job.id, job.url, status, now().isoformat(), text, method, http_status))  # type: ignore[arg-type]
        if status == "ok":
            report.fetched += 1
        else:
            report.failed[status] = report.failed.get(status, 0) + 1

    job_list = list(jobs)
    # A site that blocked us recently (a fresh "blocked" record) isn't asked again at all.
    for job in job_list:
        cached = cache.get(job.id)
        if cached and cached.status == "blocked" and cached.is_fresh(now()):
            report.skipped_hosts.add(_site(job.url))

    for job in job_list:
        if limit is not None and report.fetched + sum(report.failed.values()) >= limit:
            break
        existing = cache.get(job.id)
        if existing and existing.is_fresh(now()):
            report.cached += 1
            continue
        site = _site(job.url)
        if not job.url or site in report.skipped_hosts:
            continue
        if not robots.allowed(job.url):
            record(job, "robots")
            continue

        try:
            response = session.get(job.url, timeout=20)
        except requests.RequestException as exc:
            logger.warning("enrich: %s failed: %s", job.id, exc)
            record(job, "error")
            continue
        finally:
            sleep(delay_seconds)

        if response.status_code in (403, 429):
            # The site said no (or "slow down"): stop asking it for this run.
            report.skipped_hosts.update({site, _site(response.url or job.url)})
            logger.warning("enrich: %s answered %s; skipping it for this run", site, response.status_code)
            record(job, "blocked", response.status_code)
            continue
        if not response.ok:
            record(job, "error", response.status_code)
            continue

        text, method = extract_description(response.text)
        if text:
            record(job, "ok", response.status_code, text, method)
        else:
            record(job, "empty", response.status_code)

    return report
