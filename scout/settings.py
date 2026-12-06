"""Runtime configuration, read from environment variables only.

API keys are NOT read here: the provider SDK picks them up from its own
environment variables (e.g. ANTHROPIC_API_KEY), so secrets never pass through
our code or config files. The same goes for the database URL, which contains
a password: it comes only from SCOUT_DATABASE_URL (see .env.example).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    model: str = "claude-haiku-5-5"
    effort: str = "medium"  # low | medium | high; trades answer quality for tokens
    max_iterations: int = 8
    max_tokens: int = 16000
    jobs_path: Path = ROOT / "data" / "jobs.json"
    cv_path: Path = ROOT / "data" / "cv.md"
    details_path: Path = ROOT / "data" / "details"
    database_url: str | None = None  # None -> semantic search disabled
    embedding_model: str = "text-embedding-3-large"
    embedding_dimensions: int = 1536  # shortened from 3072: pgvector indexes at most 2000
    # Cosine similarity below this is dropped. Only a noise filter: on the labelled queries no
    # value separates relevant from irrelevant (Czech queries score high against any Czech text),
    # and 0.25 is below where good matches start to disappear. The LLM judges relevance.
    min_score: float = 0.25

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        defaults = cls()
        return cls(
            model=env.get("SCOUT_MODEL", defaults.model),
            effort=env.get("SCOUT_EFFORT", defaults.effort),
            max_iterations=int(env.get("SCOUT_MAX_ITERATIONS", defaults.max_iterations)),
            max_tokens=int(env.get("SCOUT_MAX_TOKENS", defaults.max_tokens)),
            jobs_path=Path(env.get("SCOUT_JOBS_PATH", defaults.jobs_path)),
            cv_path=Path(env.get("SCOUT_CV_PATH", defaults.cv_path)),
            details_path=Path(env.get("SCOUT_DETAILS_PATH", defaults.details_path)),
            database_url=env.get("SCOUT_DATABASE_URL") or None,
            embedding_model=env.get("SCOUT_EMBEDDING_MODEL", defaults.embedding_model),
            embedding_dimensions=int(env.get("SCOUT_EMBEDDING_DIMENSIONS", defaults.embedding_dimensions)),
            min_score=float(env.get("SCOUT_MIN_SCORE", defaults.min_score)),
        )
