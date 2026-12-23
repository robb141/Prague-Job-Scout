"""Text -> vector. A one-method protocol, like LLMClient, so tests use a fake.

Embeddings are cached implicitly: the vector store keeps a content hash per
chunk, and the indexer only embeds chunks whose hash changed.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Protocol

from findwork.location import strip_diacritics
from scout.observability import span

OPENAI_EMBEDDING_PRICES = {"text-embedding-3-small": 0.02, "text-embedding-3-large": 0.13}  # USD / 1M tokens


class Embedder(Protocol):
    model: str
    dimensions: int
    tokens_used: int  # running total, for cost reporting

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenAIEmbedder:
    """text-embedding-3-large, shortened to 1536 dimensions.

    $0.13 / 1M tokens, so indexing everything costs cents. It matches Czech and English
    text with each other clearly better than 3-small (docs/LEARNINGS.md, Phase 3).

    The API key comes from OPENAI_API_KEY, read by the SDK, never by our code.
    """

    def __init__(
        self,
        model: str = "text-embedding-3-large",
        dimensions: int = 1536,
        batch_size: int = 128,
        client: Any = None,
    ) -> None:
        if client is None:
            import openai  # optional dependency, imported only when used

            # The SDK waits 10 minutes by default; one hung request would freeze a question that long.
            client = openai.OpenAI(timeout=30.0, max_retries=3)
        self._client = client
        self.model = model
        self.dimensions = dimensions
        self.batch_size = batch_size
        self.tokens_used = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            with span(
                f"embeddings {self.model}",
                **{"gen_ai.operation.name": "embeddings", "gen_ai.provider.name": "openai", "scout.inputs": len(batch)},
            ) as current:
                response = self._client.embeddings.create(model=self.model, input=batch, dimensions=self.dimensions)
                tokens = response.usage.total_tokens
                price = OPENAI_EMBEDDING_PRICES.get(self.model)
                current.set(
                    **{
                        "gen_ai.usage.input_tokens": tokens,
                        "scout.cost_usd": None if price is None else tokens * price / 1_000_000,
                    }
                )
            self.tokens_used += tokens
            vectors.extend(item.embedding for item in sorted(response.data, key=lambda item: item.index))
        return vectors

    def cost_usd(self) -> float | None:
        price = OPENAI_EMBEDDING_PRICES.get(self.model)
        return None if price is None else self.tokens_used * price / 1_000_000


class HashingEmbedder:
    """Deterministic bag-of-words embedder for tests: no network, shared words -> similar vectors."""

    def __init__(self, dimensions: int = 64) -> None:
        self.model = f"hashing-{dimensions}"
        self.dimensions = dimensions
        self.tokens_used = 0
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        words = re.findall(r"[a-z0-9]+", strip_diacritics(text.lower()))
        self.tokens_used += len(words)
        for word in words:
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dimensions] += 1.0
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]
