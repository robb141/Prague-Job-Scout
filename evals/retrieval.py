"""Retrieval eval: labelled queries -> hit rate, recall, MRR, and rejection of off-topic queries.

Uses the real chunker and embedding model with the in-memory store. With ~60
chunks, exact search and pgvector's HNSW return the same thing, so a database
would add setup and no information (pgvector itself has an integration test).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from scout.data.repository import JobRepository
from scout.rag.embeddings import Embedder
from scout.rag.indexer import sync_index
from scout.rag.retriever import Retriever
from scout.rag.store import InMemoryVectorStore, VectorStore

from .dataset import RetrievalQuery

K = 5


@dataclass(frozen=True)
class QueryResult:
    """Everything ranked, before the threshold, so a sweep needs no new embeddings."""

    query: RetrievalQuery
    ranked: list[tuple[str, float]]  # (job_id, score), best first, at most K

    def kept(self, min_score: float) -> list[str]:
        return [job_id for job_id, score in self.ranked if score >= min_score]


@dataclass(frozen=True)
class RetrievalMetrics:
    min_score: float
    hit_rate: float  # on-topic queries with at least one relevant job in the top K
    recall: float  # relevant jobs found / relevant jobs that fit in K, averaged
    mrr: float  # mean of 1 / rank of the first relevant job
    off_topic_rejected: float  # off-topic queries that returned nothing
    near_topic_rejected: float  # informative only, see retrieval_queries.yaml


def build_index(repo: JobRepository, embedder: Embedder) -> InMemoryVectorStore:
    store = InMemoryVectorStore()
    sync_index(repo.active(), embedder, store)
    return store


def run_queries(
    queries: Iterable[RetrievalQuery], repo: JobRepository, embedder: Embedder, store: VectorStore
) -> list[QueryResult]:
    retriever = Retriever(embedder, store, repo, min_score=-1.0)  # keep everything; the threshold is applied later
    return [
        QueryResult(query, [(hit.job.id, hit.score) for hit in retriever.search(query.query, K).hits])
        for query in queries
    ]


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def first_relevant_rank(result: QueryResult, min_score: float) -> int | None:
    for rank, job_id in enumerate(result.kept(min_score), start=1):
        if job_id in result.query.relevant:
            return rank
    return None


def score(results: Sequence[QueryResult], min_score: float) -> RetrievalMetrics:
    on_topic = [result for result in results if result.query.kind == "on_topic"]
    ranks = [first_relevant_rank(result, min_score) for result in on_topic]

    def rejected(kind: str) -> float:
        return _mean([float(not r.kept(min_score)) for r in results if r.query.kind == kind])

    return RetrievalMetrics(
        min_score=min_score,
        hit_rate=_mean([float(rank is not None) for rank in ranks]),
        recall=_mean(
            [
                len(set(r.kept(min_score)) & set(r.query.relevant)) / min(K, len(r.query.relevant))
                for r in on_topic
            ]
        ),
        mrr=_mean([1 / rank if rank else 0.0 for rank in ranks]),
        off_topic_rejected=rejected("off_topic"),
        near_topic_rejected=rejected("near_topic"),
    )


def sweep(results: Sequence[QueryResult], start: float = 0.10, stop: float = 0.60, step: float = 0.05) -> list[RetrievalMetrics]:
    count = round((stop - start) / step) + 1
    return [score(results, round(start + i * step, 2)) for i in range(count)]
