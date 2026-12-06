"""Vector stores: pgvector for real use, in-memory for tests.

Both store, per chunk: id, job id, the embedded text, a content hash (for
incremental re-indexing) and the vector. Similarity is cosine.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .chunking import Chunk


@dataclass(frozen=True)
class SearchHit:
    chunk_id: str
    job_id: str
    text: str
    score: float  # cosine similarity, higher is closer


MAX_RESULTS = 200  # covers the largest request: 10 jobs x the retriever's over-fetch


class VectorStore(Protocol):
    def index_state(self) -> dict[str, str]:
        """chunk_id -> content_hash for everything stored."""
        ...

    def upsert(self, chunks: Sequence[Chunk], hashes: Sequence[str], vectors: Sequence[list[float]]) -> None: ...

    def delete(self, chunk_ids: Sequence[str]) -> None: ...

    def search(self, vector: list[float], limit: int) -> list[SearchHit]: ...


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


class InMemoryVectorStore:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[Chunk, str, list[float]]] = {}

    def index_state(self) -> dict[str, str]:
        return {chunk_id: content_hash for chunk_id, (_, content_hash, _) in self.rows.items()}

    def upsert(self, chunks: Sequence[Chunk], hashes: Sequence[str], vectors: Sequence[list[float]]) -> None:
        for chunk, content_hash, vector in zip(chunks, hashes, vectors, strict=True):
            self.rows[chunk.chunk_id] = (chunk, content_hash, vector)

    def delete(self, chunk_ids: Sequence[str]) -> None:
        for chunk_id in chunk_ids:
            self.rows.pop(chunk_id, None)

    def search(self, vector: list[float], limit: int) -> list[SearchHit]:
        hits = [
            SearchHit(chunk.chunk_id, chunk.job_id, chunk.text, cosine(vector, stored))
            for chunk, _, stored in self.rows.values()
        ]
        return sorted(hits, key=lambda hit: hit.score, reverse=True)[:limit]


class PgVectorStore:
    """Postgres + pgvector. One table; an HNSW index makes search sub-linear.

    At a few thousand chunks a sequential scan would be fast too; the index is
    here because it's what a production setup needs and costs nothing now.
    """

    def __init__(self, dsn: str, dimensions: int, table: str = "job_chunks") -> None:
        import psycopg  # optional dependency
        from pgvector.psycopg import register_vector

        if not table.isidentifier():
            raise ValueError(f"invalid table name {table!r}")
        self.table = table
        self.dimensions = dimensions
        self._conn: Any = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
        self._conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        register_vector(self._conn)
        # An HNSW scan returns at most ef_search rows (default 40), whatever LIMIT says.
        self._conn.execute(f"SET hnsw.ef_search = {MAX_RESULTS}")
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        self._conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self.table} (
                chunk_id     text PRIMARY KEY,
                job_id       text NOT NULL,
                content_hash text NOT NULL,
                text         text NOT NULL,
                embedding    vector({self.dimensions}) NOT NULL,
                indexed_at   timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        self._conn.execute(
            f"CREATE INDEX IF NOT EXISTS {self.table}_embedding_idx "
            f"ON {self.table} USING hnsw (embedding vector_cosine_ops)"
        )

    def index_state(self) -> dict[str, str]:
        rows = self._conn.execute(f"SELECT chunk_id, content_hash FROM {self.table}").fetchall()
        return dict(rows)

    def upsert(self, chunks: Sequence[Chunk], hashes: Sequence[str], vectors: Sequence[list[float]]) -> None:
        import numpy as np

        with self._conn.cursor() as cursor:
            cursor.executemany(
                f"""
                INSERT INTO {self.table} (chunk_id, job_id, content_hash, text, embedding)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (chunk_id) DO UPDATE SET
                    job_id = EXCLUDED.job_id, content_hash = EXCLUDED.content_hash,
                    text = EXCLUDED.text, embedding = EXCLUDED.embedding, indexed_at = now()
                """,
                [
                    (chunk.chunk_id, chunk.job_id, content_hash, chunk.text, np.asarray(vector, dtype=np.float32))
                    for chunk, content_hash, vector in zip(chunks, hashes, vectors, strict=True)
                ],
            )

    def delete(self, chunk_ids: Sequence[str]) -> None:
        if chunk_ids:
            self._conn.execute(f"DELETE FROM {self.table} WHERE chunk_id = ANY(%s)", (list(chunk_ids),))

    def search(self, vector: list[float], limit: int) -> list[SearchHit]:
        import numpy as np

        query = np.asarray(vector, dtype=np.float32)
        rows = self._conn.execute(
            f"""
            SELECT chunk_id, job_id, text, 1 - (embedding <=> %s) AS score
            FROM {self.table} ORDER BY embedding <=> %s LIMIT %s
            """,
            (query, query, limit),
        ).fetchall()
        return [SearchHit(chunk_id, job_id, text, float(score)) for chunk_id, job_id, text, score in rows]

    def close(self) -> None:
        self._conn.close()
