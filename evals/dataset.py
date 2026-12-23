"""Load and validate the eval data. A typo in a label should fail loudly, not lower a score."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from scout.data.repository import Job, JobRepository

HERE = Path(__file__).resolve().parent
CV_PATH = HERE / "cv.md"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CorpusJob(_Model):
    id: str
    title: str
    company: str
    district: str
    description: str
    first_seen_days_ago: int
    last_seen_days_ago: int = 0
    source_text: Literal["page", "snippet"] = "snippet"


class RetrievalQuery(_Model):
    query: str
    relevant: list[str] = Field(default_factory=list)
    kind: Literal["on_topic", "off_topic", "near_topic"] = "on_topic"


class AgentCase(_Model):
    id: str
    question: str
    expect: str
    cite_all: list[str] = Field(default_factory=list)
    cite_any: list[str] = Field(default_factory=list)
    cite_any_min: int = 1
    cite_none: list[str] = Field(default_factory=list)
    cites_nothing: bool = False
    tools_any: list[str] = Field(default_factory=list)
    contains_any: list[str] = Field(default_factory=list)
    not_contains: list[str] = Field(default_factory=list)
    language: Literal["cs", "en"] | None = None


class JudgeCase(_Model):
    id: str
    question: str
    evidence: str
    expect: str
    answer: str
    good: bool
    why: str = ""


def _read(name: str) -> list[dict[str, Any]]:
    return yaml.safe_load((HERE / name).read_text(encoding="utf-8"))


def job_url(job_id: str) -> str:
    source, number = job_id.split(":", 1)
    return f"https://jobs.example.com/{source}/{number}"


def load_corpus(now: datetime | None = None) -> JobRepository:
    now = now or datetime.now(timezone.utc)
    entries = [CorpusJob.model_validate(entry) for entry in _read("corpus.yaml")]
    return JobRepository(
        Job(
            id=entry.id,
            source=entry.id.split(":", 1)[0],
            title=entry.title,
            company=entry.company,
            url=job_url(entry.id),
            location=entry.district,
            district=entry.district,
            posted_date="",
            description=entry.description.strip(),
            matched_query="",
            first_seen_at=now - timedelta(days=entry.first_seen_days_ago),
            last_seen_at=now - timedelta(days=entry.last_seen_days_ago),
            description_source=entry.source_text,
        )
        for entry in entries
    )


def load_retrieval_queries() -> list[RetrievalQuery]:
    return [RetrievalQuery.model_validate(entry) for entry in _read("retrieval_queries.yaml")]


def load_agent_cases() -> list[AgentCase]:
    return [AgentCase.model_validate(entry) for entry in _read("cases.yaml")]


def load_judge_cases() -> list[JudgeCase]:
    return [JudgeCase.model_validate(entry) for entry in _read("judge_cases.yaml")]
