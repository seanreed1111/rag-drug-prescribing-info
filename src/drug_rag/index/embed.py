"""Embedders: Cohere for real indexes, a free hashing embedder for tests and dry runs."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Literal, Protocol

import cohere
import structlog
from cohere.errors import (
    GatewayTimeoutError,
    ServiceUnavailableError,
    TooManyRequestsError,
)
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

log = structlog.get_logger(__name__)

InputType = Literal["search_document", "search_query"]
RETRYABLE = (TooManyRequestsError, ServiceUnavailableError, GatewayTimeoutError)


class Embedder(Protocol):
    """Turns text into vectors. ``model`` is stored on the collection."""

    @property
    def model(self) -> str: ...

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]: ...


class CohereEmbedder:
    """Cohere v2 embeddings, batched, retrying only on rate limits and outages."""

    def __init__(
        self,
        client: cohere.AsyncClientV2,
        *,
        model: str,
        batch_size: int = 96,
        max_attempts: int = 6,
        max_wait_seconds: float = 60.0,
    ) -> None:
        self._client = client
        self._model = model
        self._batch_size = batch_size
        self._max_attempts = max_attempts
        self._max_wait = max_wait_seconds

    @property
    def model(self) -> str:
        return self._model

    async def _embed(
        self, texts: Sequence[str], input_type: InputType
    ) -> list[list[float]]:
        retrying = AsyncRetrying(
            retry=retry_if_exception_type(RETRYABLE),
            wait=wait_exponential_jitter(multiplier=2, max=self._max_wait),
            stop=stop_after_attempt(self._max_attempts),
            reraise=True,
            before_sleep=lambda state: log.warning(
                "embed_retry",
                attempt=state.attempt_number,
                error=type(state.outcome.exception()).__name__
                if state.outcome is not None
                else None,
            ),
        )
        response = await retrying(
            self._client.embed,
            model=self._model,
            input_type=input_type,
            texts=list(texts),
            embedding_types=["float"],
        )
        vectors = response.embeddings.float_
        if vectors is None or len(vectors) != len(texts):
            raise RuntimeError("Cohere returned no float embeddings or the wrong count")
        return [list(v) for v in vectors]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            vectors.extend(await self._embed(batch, "search_document"))
        return vectors

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        """Search vectors for one question or its sub-questions, in one call."""
        return await self._embed(texts, "search_query")


_WORD = re.compile(r"[a-z0-9]+")


class HashingEmbedder:
    """Deterministic bag-of-words vectors. Free and offline; only for tests and dry runs."""

    def __init__(self, dimension: int = 256) -> None:
        self._dimension = dimension

    @property
    def model(self) -> str:
        return f"hashing-{self._dimension}"

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self._dimension
        for word in _WORD.findall(text.lower()):
            digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
            vector[int.from_bytes(digest) % self._dimension] += 1.0
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]
