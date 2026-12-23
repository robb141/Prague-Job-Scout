"""Incremental indexing: make the vector store match the current jobs.

jobs.json is the source of truth; the index is derived. Each run:
- chunks every active job,
- embeds only chunks whose content hash is new or changed (the expensive part),
- deletes chunks of jobs that disappeared or got shorter.
A second run with no data changes embeds nothing and costs nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from scout.data.repository import Job

from .chunking import Chunk, chunk_job
from .embeddings import Embedder
from .store import VectorStore


@dataclass(frozen=True)
class IndexReport:
    jobs: int
    chunks: int
    embedded: int
    unchanged: int
    deleted: int
    embedding_tokens: int

    def summary(self) -> str:
        return (
            f"{self.jobs} jobs -> {self.chunks} chunks: {self.embedded} embedded, "
            f"{self.unchanged} unchanged, {self.deleted} deleted ({self.embedding_tokens} embedding tokens)"
        )


def sync_index(
    jobs: Iterable[Job],
    embedder: Embedder,
    store: VectorStore,
    *,
    chunker: Callable[[Job], list[Chunk]] = chunk_job,
    batch_size: int = 128,
) -> IndexReport:
    job_list = list(jobs)
    chunks = [chunk for job in job_list for chunk in chunker(job)]
    hashes = {chunk.chunk_id: chunk.content_hash(embedder.model) for chunk in chunks}
    stored = store.index_state()

    to_embed = [chunk for chunk in chunks if stored.get(chunk.chunk_id) != hashes[chunk.chunk_id]]
    tokens_before = embedder.tokens_used
    for start in range(0, len(to_embed), batch_size):
        batch = to_embed[start : start + batch_size]
        vectors = embedder.embed([chunk.text for chunk in batch])
        store.upsert(batch, [hashes[chunk.chunk_id] for chunk in batch], vectors)

    stale = sorted(set(stored) - set(hashes))
    store.delete(stale)

    return IndexReport(
        jobs=len(job_list),
        chunks=len(chunks),
        embedded=len(to_embed),
        unchanged=len(chunks) - len(to_embed),
        deleted=len(stale),
        embedding_tokens=embedder.tokens_used - tokens_before,
    )
