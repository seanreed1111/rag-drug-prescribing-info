"""Rerank vector-search candidates with Cohere, so the best passage comes first.

Vector search finds roughly the right chunks; a reranker reads the question and each
chunk together and orders them far better, especially for short safety questions.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

import cohere
from cohere.errors import (
    GatewayTimeoutError,
    ServiceUnavailableError,
    TooManyRequestsError,
)
from pydantic import BaseModel, ConfigDict
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)


class Ranked(BaseModel):
    model_config = ConfigDict(frozen=True)

    index: int
    score: float


class Reranker(Protocol):
    @property
    def model(self) -> str: ...

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]: ...


class CohereReranker:
    def __init__(
        self,
        client: cohere.AsyncClientV2,
        *,
        model: str,
        max_attempts: int = 6,
        max_wait_seconds: float = 60,
    ) -> None:
        self._client = client
        self._model = model
        self._retrying = AsyncRetrying(
            retry=retry_if_exception_type(
                (TooManyRequestsError, ServiceUnavailableError, GatewayTimeoutError)
            ),
            wait=wait_exponential_jitter(multiplier=2, max=max_wait_seconds),
            stop=stop_after_attempt(max_attempts),
            reraise=True,
        )

    @property
    def model(self) -> str:
        return self._model

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]:
        if not documents:
            return []
        response = await self._retrying(
            self._client.rerank,
            model=self._model,
            query=query,
            documents=list(documents),
            top_n=min(top_n, len(documents)),
        )
        return [
            Ranked(index=r.index, score=r.relevance_score) for r in response.results
        ]
