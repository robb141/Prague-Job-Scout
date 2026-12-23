"""On-disk cache of full job descriptions fetched from detail pages.

One small JSON file per job in data/details/ (gitignored). Failed fetches are
cached too, so a blocked site is not asked again on every run; they are
retried after RETRY_AFTER.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

DetailStatus = Literal["ok", "blocked", "robots", "empty", "error"]
RETRY_AFTER = timedelta(days=7)
RETRY_AFTER_RATE_LIMIT = timedelta(days=1)  # 429 means "later", not "no"


@dataclass(frozen=True)
class DetailRecord:
    job_id: str
    url: str
    status: DetailStatus
    fetched_at: str  # ISO 8601, UTC
    text: str = ""
    method: str = ""  # "jsonld" | "html" when status == "ok"
    http_status: int | None = None

    def is_fresh(self, now: datetime) -> bool:
        """Worth keeping without refetching: successes always, failures for RETRY_AFTER."""
        if self.status == "ok":
            return True
        wait = RETRY_AFTER_RATE_LIMIT if self.http_status == 429 else RETRY_AFTER
        return now - datetime.fromisoformat(self.fetched_at) < wait


class DetailCache:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, job_id: str) -> Path:
        return self.directory / f"{re.sub(r'[^A-Za-z0-9._-]', '_', job_id)}.json"

    def get(self, job_id: str) -> DetailRecord | None:
        path = self._path(job_id)
        if not path.exists():
            return None
        return DetailRecord(**json.loads(path.read_text(encoding="utf-8")))

    def put(self, record: DetailRecord) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        self._path(record.job_id).write_text(
            json.dumps(asdict(record), ensure_ascii=False, indent=1), encoding="utf-8"
        )

    def texts(self) -> dict[str, str]:
        """job_id -> full description, for successful fetches only."""
        if not self.directory.exists():
            return {}
        result = {}
        for path in self.directory.glob("*.json"):
            record = DetailRecord(**json.loads(path.read_text(encoding="utf-8")))
            if record.status == "ok" and record.text:
                result[record.job_id] = record.text
        return result


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
