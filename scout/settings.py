"""Runtime configuration, read from environment variables only.

API keys are NOT read here: the provider SDK picks them up from its own
environment variables (e.g. ANTHROPIC_API_KEY), so secrets never pass through
our code or config files.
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
        )
