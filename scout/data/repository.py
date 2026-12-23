"""Read-only access to data/jobs.json, with plain (non-semantic) filtering.

Two things happen on load:
- Full descriptions fetched by `python -m scout.index` (data/details/) replace
  the short listing snippets where available.
- The same posting listed on several boards is grouped: one canonical job
  (the one with the best description) that carries the other URLs in also_at.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from findwork.location import normalize_text, strip_diacritics


def normalize(value: str) -> str:
    """Lowercase, collapse whitespace, strip Czech diacritics ("Vývojář" -> "vyvojar")."""
    return strip_diacritics(normalize_text(value))


def _parse_time(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Job:
    id: str
    source: str
    title: str
    company: str
    url: str
    location: str
    district: str
    posted_date: str
    description: str
    matched_query: str
    first_seen_at: datetime
    last_seen_at: datetime
    description_source: Literal["page", "snippet"] = "snippet"
    also_at: tuple[str, ...] = ()  # URLs of the same posting on other boards

    @classmethod
    def from_record(cls, record: dict[str, Any], full_description: str | None = None) -> Job:
        snippet = (record.get("company_description") or record.get("summary") or "").strip()
        return cls(
            id=record["id"],
            source=record.get("source", ""),
            title=record.get("title", ""),
            company=record.get("company", ""),
            url=record.get("url", ""),
            location=record.get("location", ""),
            district=record.get("district_match", ""),
            posted_date=record.get("posted_date", ""),
            # Snippet fallback is the same one the HTML report uses.
            description=full_description or snippet,
            matched_query=record.get("matched_query", ""),
            first_seen_at=_parse_time(record.get("first_seen_at")),
            last_seen_at=_parse_time(record.get("last_seen_at")),
            description_source="page" if full_description else "snippet",
        )

    def searchable_text(self) -> str:
        return normalize(
            " ".join([self.title, self.company, self.description, self.location, self.district])
        )


_LEGAL_SUFFIX = re.compile(r"\b(s ?r ?o|a ?s|spol|k ?s|v ?o ?s|se|gmbh|ltd|inc|llc|plc|bv|ag)\b")


def duplicate_key(job: Job) -> tuple[str, str]:
    """Same normalised title + company = same posting on different boards.

    Deliberately strict (exact after normalisation): a false merge hides a real
    job, while a missed merge only shows it twice.
    """
    title = re.sub(r"[^a-z0-9]+", " ", normalize(job.title)).strip()
    company = re.sub(r"[^a-z0-9]+", " ", normalize(job.company))
    company = re.sub(r"\s+", " ", _LEGAL_SUFFIX.sub(" ", company)).strip()
    if not title or not company:
        return (job.id, "")  # can't tell, never merge
    return (title, company)


def _canonical_rank(job: Job) -> tuple[bool, int, str]:
    # Prefer a fetched full description, then the longest text; id breaks ties deterministically.
    return (job.description_source == "page", len(job.description), job.id)


def group_duplicates(jobs: Iterable[Job]) -> list[Job]:
    groups: dict[tuple[str, str], list[Job]] = defaultdict(list)
    for job in jobs:
        groups[duplicate_key(job)].append(job)
    result = []
    for members in groups.values():
        best = max(members, key=_canonical_rank)
        others = tuple(sorted(member.url for member in members if member is not best))
        result.append(replace(best, also_at=others) if others else best)
    return result


class JobRepository:
    def __init__(self, jobs: Iterable[Job]) -> None:
        self._jobs = {job.id: job for job in jobs}
        self._text = {job_id: job.searchable_text() for job_id, job in self._jobs.items()}
        # Jobs seen in the most recent run are "active"; older ones have
        # probably been filled or taken down.
        self.latest_run_at = max((job.last_seen_at for job in self._jobs.values()), default=None)
        self._active = group_duplicates(
            job for job in self._jobs.values() if job.last_seen_at == self.latest_run_at
        )
        for job in self._active:
            self._jobs[job.id] = job  # canonical jobs carry also_at

    @classmethod
    def load(cls, path: Path, full_descriptions: Mapping[str, str] | None = None) -> JobRepository:
        """full_descriptions: job_id -> text from DetailCache.texts(); snippets are used otherwise."""
        with path.open("r", encoding="utf-8") as jobs_file:
            data = json.load(jobs_file)
        descriptions = full_descriptions or {}
        return cls(Job.from_record(record, descriptions.get(record["id"])) for record in data.get("jobs", []))

    def __len__(self) -> int:
        return len(self._jobs)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id.strip())

    def all(self) -> list[Job]:
        """Every known job, including expired ones and grouped duplicates."""
        return list(self._jobs.values())

    def active(self) -> list[Job]:
        """Jobs from the latest run, one per posting (cross-board duplicates grouped)."""
        return list(self._active)

    def search(
        self,
        keywords: Sequence[str] = (),
        match: Literal["any", "all"] = "any",
        company: str | None = None,
        district: str | None = None,
    ) -> list[Job]:
        """Active jobs matching the filters, newest first. Matching ignores case and diacritics."""
        needles = [normalize(keyword) for keyword in keywords if keyword.strip()]
        combine = all if match == "all" else any
        results = []
        for job in self.active():
            text = self._text[job.id]
            if needles and not combine(needle in text for needle in needles):
                continue
            if company and normalize(company) not in normalize(job.company):
                continue
            if district and normalize(district) not in normalize(job.district):
                continue
            results.append(job)
        return sorted(results, key=lambda job: (job.first_seen_at, job.title), reverse=True)

    def new_since(self, since: datetime) -> list[Job]:
        """Active jobs first seen at or after `since`, newest first."""
        jobs = [job for job in self.active() if job.first_seen_at >= since]
        return sorted(jobs, key=lambda job: (job.first_seen_at, job.title), reverse=True)
