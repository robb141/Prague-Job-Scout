from datetime import datetime, timedelta, timezone

from findwork.models import JobPosting
from findwork.state import RETENTION_DAYS
from findwork.store import load_jobs, merge_jobs, save_jobs

NOW = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def job(source_id: str, title: str = "t") -> JobPosting:
    return JobPosting(source="test", source_id=source_id, title=title, company="c", url="u")


def test_new_job_gets_first_and_last_seen_now():
    records = merge_jobs({}, [job("a")], NOW)

    record = records["test:a"]
    assert record["id"] == "test:a"
    assert record["first_seen_at"] == record["last_seen_at"] == NOW.isoformat()
    assert "is_new" not in record


def test_existing_job_keeps_first_seen_and_gets_fresh_data():
    earlier = NOW - timedelta(days=5)
    previous = merge_jobs({}, [job("a", title="old")], earlier)

    records = merge_jobs(previous, [job("a", title="new")], NOW)

    assert records["test:a"]["first_seen_at"] == earlier.isoformat()
    assert records["test:a"]["last_seen_at"] == NOW.isoformat()
    assert records["test:a"]["title"] == "new"


def test_unseen_job_is_kept_until_retention_expires():
    recent = merge_jobs({}, [job("recent")], NOW - timedelta(days=3))
    expired = merge_jobs({}, [job("expired")], NOW - timedelta(days=RETENTION_DAYS + 1))

    records = merge_jobs({**recent, **expired}, [], NOW)

    assert set(records) == {"test:recent"}


def test_roundtrip(tmp_path):
    path = tmp_path / "jobs.json"
    assert load_jobs(path) == {}

    records = merge_jobs({}, [job("b"), job("a")], NOW)
    save_jobs(path, records, NOW)

    assert load_jobs(path) == records
