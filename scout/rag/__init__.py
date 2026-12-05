"""Retrieval-augmented generation: enrich -> chunk -> embed -> pgvector -> semantic_search."""

from __future__ import annotations

import os

from scout.data.repository import JobRepository
from scout.settings import Settings

from .embeddings import OpenAIEmbedder
from .retriever import Retriever
from .store import PgVectorStore


def open_retriever(settings: Settings, repo: JobRepository) -> tuple[Retriever | None, str | None]:
    """Return (retriever, None), or (None, reason) when semantic search can't be enabled.

    The assistant still works without it (keyword tools only), so a missing
    database or key is a warning, not a crash.
    """
    if not settings.database_url:
        return None, "SCOUT_DATABASE_URL is not set"
    if not os.environ.get("OPENAI_API_KEY"):
        return None, "OPENAI_API_KEY is not set (needed to embed queries)"
    try:
        store = PgVectorStore(settings.database_url, settings.embedding_dimensions)
    except Exception as exc:  # psycopg.OperationalError and friends; keep the import optional
        return None, f"cannot connect to the vector database ({type(exc).__name__}); is `docker compose up -d` running?"
    embedder = OpenAIEmbedder(settings.embedding_model, settings.embedding_dimensions)
    return Retriever(embedder, store, repo, settings.min_score), None
