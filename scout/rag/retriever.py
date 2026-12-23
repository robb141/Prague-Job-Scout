"""Query -> the most relevant active jobs, with the chunk that matched as evidence."""

from __future__ import annotations

from dataclasses import dataclass

from scout.data.repository import Job, JobRepository
from scout.observability import span

from .embeddings import Embedder
from .store import VectorStore


# Chunks fetched per requested job. One ad has 10-20 small chunks and several often
# match, so a low factor returns fewer jobs than asked for.
OVERFETCH = 20


@dataclass(frozen=True)
class JobHit:
    job: Job
    score: float
    evidence: str  # the best-matching chunk, without its header


@dataclass(frozen=True)
class Retrieval:
    hits: list[JobHit]
    best_score: float | None  # best score before the threshold, to explain empty results


class Retriever:
    def __init__(self, embedder: Embedder, store: VectorStore, repo: JobRepository, min_score: float) -> None:
        self.embedder = embedder
        self.store = store
        self.repo = repo
        self.min_score = min_score

    def search(self, query: str, limit: int = 5) -> Retrieval:
        vector = self.embedder.embed([query])[0]
        # Over-fetch chunks: several may belong to the same job, and some may be stale.
        with span("vector_search", **{"scout.store": type(self.store).__name__}) as current:
            chunk_hits = self.store.search(vector, limit * OVERFETCH)
            current.set(**{"scout.chunks_returned": len(chunk_hits)})
        active = {job.id: job for job in self.repo.active()}

        best_per_job: dict[str, JobHit] = {}
        for hit in chunk_hits:
            job = active.get(hit.job_id)
            if job is None or hit.job_id in best_per_job:
                continue  # inactive job, or a weaker chunk of a job we already have
            evidence = hit.text.split("\n\n", 1)[1] if "\n\n" in hit.text else ""
            best_per_job[hit.job_id] = JobHit(job, hit.score, evidence)

        ranked = sorted(best_per_job.values(), key=lambda hit: hit.score, reverse=True)
        best = ranked[0].score if ranked else None
        return Retrieval([hit for hit in ranked if hit.score >= self.min_score][:limit], best)
