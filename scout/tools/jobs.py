"""Job tools over the JSON store: plain filtering, no embeddings (Phase 1).

Descriptions are written for the model: say *when* to call the tool, not just
what it does. Results are deliberately compact, since every returned token is
paid for and fills the context window on each later iteration.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from scout.data.repository import Job, JobRepository

from .registry import Tool, ToolError, shorten

SNIPPET_CHARS = 200
DETAIL_CHARS = 6000  # full pages can be 20k chars; cap what one tool call returns


class _Args(BaseModel):
    # Unknown fields are a validation error, and the schema says
    # additionalProperties: false, so the model learns the exact contract.
    model_config = ConfigDict(extra="forbid")


class SearchJobsArgs(_Args):
    keywords: list[str] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "Words or phrases to look for in title, company, description and location. "
            "Case and Czech diacritics are ignored. Include Czech variants when useful, "
            "e.g. ['hybrid', 'home office', 'z domova']. Empty list = no keyword filter."
        ),
    )
    match: Literal["any", "all"] = Field(
        "any", description="'any': a job matches if it contains at least one keyword; 'all': every keyword."
    )
    company: str | None = Field(None, description="Only jobs whose company name contains this text.")
    district: str | None = Field(
        None, description="Only jobs in this Prague district, e.g. 'Praha 8'. Many jobs say 'district not specified'."
    )
    limit: int = Field(10, ge=1, le=25, description="Maximum number of jobs to return.")


class GetJobDetailArgs(_Args):
    job_id: str = Field(description="Job id exactly as returned by another tool, e.g. 'jobs.cz:2001234567'.")


class ListNewJobsArgs(_Args):
    days: int = Field(7, ge=1, le=90, description="Look back this many days.")
    keywords: list[str] = Field(
        default_factory=list, max_length=10, description="Optional keyword filter (any keyword matches)."
    )
    limit: int = Field(10, ge=1, le=25, description="Maximum number of jobs to return.")


class JobSummary(BaseModel):
    id: str
    title: str
    company: str
    district: str
    first_seen: str
    url: str
    snippet: str | None = None
    also_at: list[str] | None = None


class JobDetail(BaseModel):
    id: str
    title: str
    company: str
    url: str
    source: str
    location: str
    district: str
    posted_date: str
    first_seen_at: str
    last_seen_at: str
    description: str
    description_source: Literal["page", "snippet"]
    matched_query: str
    also_at: list[str] | None = None


class JobList(BaseModel):
    total_matches: int
    returned: int
    jobs: list[JobSummary]
    note: str | None = None


def summarize(job: Job) -> JobSummary:
    snippet = shorten(job.description, SNIPPET_CHARS) or None
    return JobSummary(
        id=job.id,
        title=job.title,
        company=job.company,
        district=job.district,
        first_seen=job.first_seen_at.date().isoformat(),
        url=job.url,
        snippet=snippet,
        also_at=list(job.also_at) or None,
    )


def detail(job: Job) -> JobDetail:
    return JobDetail(
        id=job.id,
        title=job.title,
        company=job.company,
        url=job.url,
        source=job.source,
        location=job.location,
        district=job.district,
        posted_date=job.posted_date,
        first_seen_at=job.first_seen_at.isoformat(),
        last_seen_at=job.last_seen_at.isoformat(),
        description=_capped(job.description) or "(no description collected; only the title is known)",
        description_source=job.description_source,
        matched_query=job.matched_query,
        also_at=list(job.also_at) or None,
    )


def _capped(text: str) -> str:
    if len(text) <= DETAIL_CHARS:
        return text
    return text[:DETAIL_CHARS] + f"\n[... truncated, {len(text) - DETAIL_CHARS} more characters]"


def _job_list(jobs: list[Job], limit: int) -> JobList:
    shown = jobs[:limit]
    note = None
    if not jobs:
        note = "No jobs matched. Try fewer, broader or Czech keywords."
    elif len(jobs) > limit:
        note = f"Showing {limit} of {len(jobs)}. Refine the filters or raise the limit to see more."
    return JobList(total_matches=len(jobs), returned=len(shown), jobs=[summarize(j) for j in shown], note=note)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_job_tools(repo: JobRepository, now: Callable[[], datetime] = _utcnow) -> list[Tool]:
    def search_jobs(args: SearchJobsArgs) -> JobList:
        jobs = repo.search(args.keywords, args.match, args.company, args.district)
        return _job_list(jobs, args.limit)

    def get_job_detail(args: GetJobDetailArgs) -> JobDetail:
        job = repo.get(args.job_id)
        if job is None:
            raise ToolError(f"No job with id {args.job_id!r}. Use search_jobs to find valid ids.")
        return detail(job)

    def list_new_jobs(args: ListNewJobsArgs) -> JobList:
        jobs = repo.new_since(now() - timedelta(days=args.days))
        if args.keywords:
            allowed = {job.id for job in repo.search(args.keywords, "any")}
            jobs = [job for job in jobs if job.id in allowed]
        return _job_list(jobs, args.limit)

    return [
        Tool(
            name="search_jobs",
            description=(
                "Search currently open Prague job postings by keywords, company or district. "
                "Call this whenever the user asks which jobs exist for a skill, role, technology, "
                "company or work arrangement. Returns short summaries with ids and URLs."
            ),
            args_model=SearchJobsArgs,
            fn=search_jobs,
        ),
        Tool(
            name="get_job_detail",
            description=(
                "Get all known fields of one posting, including the full collected description. "
                "Call this before making claims about a specific job's requirements or conditions."
            ),
            args_model=GetJobDetailArgs,
            fn=get_job_detail,
        ),
        Tool(
            name="list_new_jobs",
            description=(
                "List postings first seen within the last N days, newest first. "
                "Call this when the user asks what is new, recent, or since a point in time."
            ),
            args_model=ListNewJobsArgs,
            fn=list_new_jobs,
        ),
    ]
