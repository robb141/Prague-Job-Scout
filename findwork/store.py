"""Machine-readable job store (data/jobs.json).

The HTML report is for people; this file is for programs such as the scout
assistant. Each record is a JobPosting plus first/last-seen timestamps, merged
across runs so the history survives even when a posting disappears for a
while. It follows the same retention rule as state.json.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import JobPosting
from .state import RETENTION_DAYS, _parse  # same timestamp parsing as state.json

FORMAT_VERSION = 1

JobRecord = dict[str, Any]


def load_jobs(path: Path) -> dict[str, JobRecord]:
    """Return previous records keyed by stable id, or {} when the file is missing."""
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as jobs_file:
        data = json.load(jobs_file)
    return {record["id"]: record for record in data.get("jobs", []) if "id" in record}


def merge_jobs(
    previous: dict[str, JobRecord],
    jobs: list[JobPosting],
    now: datetime,
) -> dict[str, JobRecord]:
    """Merge this run's postings into the previous records.

    - jobs seen now get fresh data and last_seen_at = now
    - first_seen_at is kept from the earliest record (now for new jobs)
    - jobs not seen for RETENTION_DAYS are dropped
    """
    now_iso = now.isoformat()
    merged = dict(previous)

    for job in jobs:
        record = asdict(job)
        record.pop("is_new", None)  # derived per run, not a property of the job
        old = previous.get(job.stable_id, {})
        record["id"] = job.stable_id
        record["first_seen_at"] = old.get("first_seen_at", now_iso)
        record["last_seen_at"] = now_iso
        merged[job.stable_id] = record

    cutoff = now - timedelta(days=RETENTION_DAYS)
    return {
        job_id: record
        for job_id, record in merged.items()
        if _parse(record.get("last_seen_at", now_iso)) >= cutoff
    }


def save_jobs(path: Path, records: dict[str, JobRecord], generated_at: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": FORMAT_VERSION,
        "generated_at": generated_at.isoformat(),
        # Sorted for stable diffs on the state branch.
        "jobs": [records[job_id] for job_id in sorted(records)],
    }
    with path.open("w", encoding="utf-8") as jobs_file:
        json.dump(payload, jobs_file, indent=2, ensure_ascii=False)
