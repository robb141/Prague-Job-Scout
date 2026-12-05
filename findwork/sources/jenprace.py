from __future__ import annotations

import re
import time
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup, Tag

from findwork.config import AppConfig
from findwork.location import district_match
from findwork.models import JobPosting
from findwork.roles import match_role
from findwork.sources.base import JobSource


class JenPraceSource(JobSource):
    """Browses the Prague IT category and filters cards by the configured roles.

    The site no longer supports free-text search in the URL: ``?search=``
    is ignored and returns the same generic Prague listing for every query
    (drivers, nurses...), so every card failed the role filter. The
    category page lists only IT jobs, and about four pages cover it all.
    """

    name = "jenprace"
    base_url = "https://www.jenprace.cz"
    listing_path = "/nabidky/praha/informatika"
    max_pages = 10  # safety cap; the site redirects past the last page

    def fetch(self, config: AppConfig) -> list[JobPosting]:
        jobs: dict[str, JobPosting] = {}
        seen_cards: set[str] = set()
        for page in range(1, self.max_pages + 1):
            url = f"{self.base_url}{self.listing_path}"
            if page > 1:
                url = f"{url}?{urlencode({'page': page})}"
            response = self._get(url)
            soup = BeautifulSoup(response.text, "html.parser")
            cards = soup.select("article[data-cy^='offer-slug-']")
            new_cards = [card for card in cards if str(card.get("data-cy")) not in seen_cards]
            if not new_cards:
                break  # past the last page (the site redirects to it) or empty

            for card in new_cards:
                seen_cards.add(str(card.get("data-cy")))
                job = self._parse_card(card, config)
                if job:
                    jobs.setdefault(job.stable_id, job)

            time.sleep(config.request_delay_seconds)

        return list(jobs.values())

    def _parse_card(self, card: Tag, config: AppConfig) -> JobPosting | None:
        link = card.select_one('[data-cy="offer-link-label"]')
        if not link:
            return None

        title = self._clean_title(self._text(link))
        href = str(link.get("href") or "")
        if not title or not href:
            return None

        company = self._dedupe_repeated(self._text(card.select_one('[data-cy="offer-ownership-company"]')))
        location = self._dedupe_repeated(self._text(card.select_one('[data-cy="offer-locality"]')))
        card_text = self._text(card)
        combined = f"{title} {company} {location} {card_text}"
        role = match_role(combined, config.roles)
        if not role:
            return None

        match = district_match(f"{location} {card_text}", config.include_unspecified_prague)
        if not match:
            return None

        labels = [self._dedupe_repeated(self._text(label)) for label in card.select('[data-cy^="offer-label"]')]
        labels = [label for label in labels if label]
        date = self._text(card.select_one('[data-cy="offer-date-created"]'))
        summary = " | ".join(dict.fromkeys(labels))[:300]
        url = urljoin(self.base_url, href)

        return JobPosting(
            source=self.name,
            source_id=str(card.get("id") or self._source_id(url)),
            title=title,
            company=company,
            url=url,
            location=location,
            district_match=match,
            posted_date=date,
            company_description=summary,
            summary=summary,
            matched_query=role,
        )

    def _clean_title(self, value: str) -> str:
        return re.sub(r"\s+(TIP|Nutně vás hledají)$", "", value).strip()

    def _dedupe_repeated(self, value: str) -> str:
        parts = [part.strip() for part in re.split(r"\s*\|\s*", value) if part.strip()]
        if parts:
            value = parts[0]
        words = value.split()
        half = len(words) // 2
        if half and words[:half] == words[half:]:
            return " ".join(words[:half])
        return value

    def _source_id(self, url: str) -> str:
        found = re.search(r"/nabidka/([^/]+)/", url)
        return found.group(1) if found else url
