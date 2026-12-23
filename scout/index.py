"""CLI: python -m scout.index  — fetch full postings, then sync the vector index.

Safe to run repeatedly: pages are fetched once (cached in data/details/), and
only new or changed chunks are embedded.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import openai

from scout.data.details import DetailCache
from scout.data.repository import JobRepository
from scout.observability import configure_logging, redact_url
from scout.rag.embeddings import OpenAIEmbedder
from scout.rag.enrich import enrich
from scout.rag.indexer import sync_index
from scout.rag.store import PgVectorStore
from scout.settings import Settings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch full job descriptions and update the vector index.")
    parser.add_argument("--skip-fetch", action="store_true", help="Don't fetch detail pages; index what's cached.")
    parser.add_argument("--fetch-only", action="store_true", help="Fetch detail pages; don't touch the index.")
    parser.add_argument("--fetch-limit", type=int, help="Fetch at most this many pages (for a quick try).")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds between page requests (default 1).")
    args = parser.parse_args(argv)
    configure_logging()

    settings = Settings.from_env()
    if not settings.jobs_path.exists():
        print(f"No job data at {settings.jobs_path}. Run `python -m findwork collect` first.", file=sys.stderr)
        return 2
    cache = DetailCache(settings.details_path)

    if not args.skip_fetch:
        jobs = JobRepository.load(settings.jobs_path).active()
        print(f"Fetching full descriptions for {len(jobs)} active jobs (cached pages are skipped)...")
        report = enrich(jobs, cache, delay_seconds=args.delay, limit=args.fetch_limit)
        print(f"Pages: {report.summary()}")
    if args.fetch_only:
        return 0

    if not settings.database_url:
        print("SCOUT_DATABASE_URL is not set. Start the database (docker compose up -d) and see .env.example.", file=sys.stderr)
        return 2
    if not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not set; it is needed to compute embeddings.", file=sys.stderr)
        return 2

    texts = cache.texts()
    repo = JobRepository.load(settings.jobs_path, texts)
    jobs = repo.active()
    with_page = sum(job.description_source == "page" for job in jobs)
    print(f"Database: {redact_url(settings.database_url)}")
    print(f"Indexing {len(jobs)} jobs ({with_page} with a full description, {len(jobs) - with_page} snippet only)...")

    embedder = OpenAIEmbedder(settings.embedding_model, settings.embedding_dimensions)
    store = PgVectorStore(settings.database_url, settings.embedding_dimensions)
    try:
        result = sync_index(jobs, embedder, store)
    except openai.APIError as exc:
        # Batches embedded before the failure are already stored; a rerun continues from there.
        message = getattr(exc, "message", str(exc))
        print(f"Embedding API error: {message}\nAlready-embedded chunks are saved; rerun to continue.", file=sys.stderr)
        return 5
    finally:
        store.close()
    cost = embedder.cost_usd()
    print(f"Index: {result.summary()}" + (f", ${cost:.4f}" if cost is not None else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
