"""Read-only access to data/jobs.json, with plain (non-semantic) filtering."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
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

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Job:
        return cls(
            id=record["id"],
            source=record.get("source", ""),
            title=record.get("title", ""),
            company=record.get("company", ""),
            url=record.get("url", ""),
            location=record.get("location", ""),
            district=record.get("district_match", ""),
            posted_date=record.get("posted_date", ""),
            # Same fallback the HTML report uses.
            description=(record.get("company_description") or record.get("summary") or "").strip(),
            matched_query=record.get("matched_query", ""),
            first_seen_at=_parse_time(record.get("first_seen_at")),
            last_seen_at=_parse_time(record.get("last_seen_at")),
        )

    def searchable_text(self) -> str:
        return normalize(
            " ".join([self.title, self.company, self.description, self.location, self.district])
        )


class JobRepository:
    def __init__(self, jobs: Iterable[Job]) -> None:
        self._jobs = {job.id: job for job in jobs}
        self._text = {job_id: job.searchable_text() for job_id, job in self._jobs.items()}
        # Jobs seen in the most recent run are "active"; older ones have
        # probably been filled or taken down.
        self.latest_run_at = max((job.last_seen_at for job in self._jobs.values()), default=None)

    @classmethod
    def load(cls, path: Path) -> JobRepository:
        with path.open("r", encoding="utf-8") as jobs_file:
            data = json.load(jobs_file)
        return cls(Job.from_record(record) for record in data.get("jobs", []))

    def __len__(self) -> int:
        return len(self._jobs)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id.strip())

    def active(self) -> list[Job]:
        return [job for job in self._jobs.values() if job.last_seen_at == self.latest_run_at]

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
