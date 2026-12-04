"""match_with_cv: give the model the job and the CV side by side.

Phase 1 does no scoring in code. The tool gathers context and the model does
the comparison, following the rubric in the system prompt. Phase 2 adds an
embedding similarity score as a cheap, deterministic signal.

Privacy: the CV text is sent to the LLM provider when this tool runs. The
file is gitignored and its content is never logged.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from scout.data.repository import JobRepository

from .jobs import JobDetail, detail
from .registry import Tool, ToolError


class MatchWithCvArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(description="Job id exactly as returned by another tool.")


class CvMatchContext(BaseModel):
    job: JobDetail
    cv_markdown: str


def make_cv_tool(repo: JobRepository, cv_path: Path) -> Tool:
    def match_with_cv(args: MatchWithCvArgs) -> CvMatchContext:
        job = repo.get(args.job_id)
        if job is None:
            raise ToolError(f"No job with id {args.job_id!r}. Use search_jobs to find valid ids.")
        if not cv_path.exists():
            raise ToolError(
                "The user's CV is not available (data/cv.md is missing). "
                "Tell the user to add their CV there as Markdown."
            )
        return CvMatchContext(job=detail(job), cv_markdown=cv_path.read_text(encoding="utf-8"))

    return Tool(
        name="match_with_cv",
        description=(
            "Fetch one job posting together with the user's CV so you can assess the fit. "
            "Call this when the user asks how well a job matches them, what they are missing, "
            "or which jobs suit their profile (call it for a few top candidates, not all jobs)."
        ),
        args_model=MatchWithCvArgs,
        fn=match_with_cv,
    )
