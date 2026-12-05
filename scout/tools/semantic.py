"""semantic_search: find jobs by meaning, with the matching text as citable evidence."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from scout.rag.retriever import Retriever

from .registry import Tool

EVIDENCE_CHARS = 600


class SemanticSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        min_length=3,
        max_length=300,
        description=(
            "A natural-language description of what to find, e.g. 'CI/CD pipelines with GitLab or "
            "Azure DevOps' or 'práce z domova 2 dny v týdnu'. Describe the concept; synonyms and "
            "Czech/English variants are matched automatically."
        ),
    )
    limit: int = Field(5, ge=1, le=10, description="Maximum number of jobs to return.")


class SemanticHit(BaseModel):
    id: str
    title: str
    company: str
    district: str
    url: str
    score: float
    evidence: str
    description_source: Literal["page", "snippet"]
    also_at: list[str] | None = None


class SemanticResults(BaseModel):
    results: list[SemanticHit]
    note: str | None = None


def make_semantic_tool(retriever: Retriever) -> Tool:
    def semantic_search(args: SemanticSearchArgs) -> SemanticResults:
        retrieval = retriever.search(args.query, args.limit)
        results = [
            SemanticHit(
                id=hit.job.id,
                title=hit.job.title,
                company=hit.job.company,
                district=hit.job.district,
                url=hit.job.url,
                score=round(hit.score, 3),
                evidence=hit.evidence[:EVIDENCE_CHARS] or "(no description; matched on title only)",
                description_source=hit.job.description_source,
                also_at=list(hit.job.also_at) or None,
            )
            for hit in retrieval.hits
        ]
        note = None
        if not results:
            best = f"{retrieval.best_score:.2f}" if retrieval.best_score is not None else "n/a"
            note = (
                f"Nothing relevant: the closest posting scored {best}, below the relevance threshold "
                f"{retriever.min_score:.2f}. Tell the user no posting matches instead of stretching weak matches."
            )
        elif any(result.description_source == "snippet" for result in results):
            note = "Results with description_source 'snippet' were matched on title and a short snippet only."
        return SemanticResults(results=results, note=note)

    return Tool(
        name="semantic_search",
        description=(
            "Find open Prague jobs by meaning over their full descriptions: skills, tech stack, "
            "responsibilities, benefits, work arrangements. Prefer this over search_jobs for concepts "
            "with many phrasings (e.g. 'CI/CD' also finds GitLab CI, Jenkins, Azure Pipelines). "
            "Each result includes an evidence passage to quote. Empty results mean nothing relevant exists."
        ),
        args_model=SemanticSearchArgs,
        fn=semantic_search,
    )
