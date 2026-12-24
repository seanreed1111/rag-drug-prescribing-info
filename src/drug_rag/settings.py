"""Application settings, read from the environment and an optional .env file.

Every variable uses the ``DRUG_RAG_`` prefix. Paths default to folders under the
repository root, so commands behave the same from any working directory.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime configuration for drug-rag."""

    model_config = SettingsConfigDict(
        env_prefix="DRUG_RAG_",
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,  # `DRUG_RAG_COHERE_API_KEY=` in .env means unset
    )

    data_dir: Path = Field(
        default=REPO_ROOT / "data",
        description="Folder for downloaded labels (spl/) and manifest.json.",
    )
    dailymed_base_url: str = Field(
        default="https://dailymed.nlm.nih.gov/dailymed/services/v2",
        description="DailyMed web services root.",
    )
    uses_openfda_source: bool = Field(
        default=False,
        description="Ask openFDA, not DailyMed, which label version is current in `drug-rag refresh`.",
    )
    openfda_base_url: str = Field(
        default="https://api.fda.gov", description="openFDA API root."
    )
    download_concurrency: int = Field(
        default=4,
        ge=1,
        le=8,
        description="Labels downloaded at once; DailyMed is a shared public service.",
    )
    http_timeout_seconds: float = Field(default=60.0, gt=0)
    cohere_api_key: SecretStr | None = Field(
        default=None,
        description="Cohere key for embeddings. Locally in .env; in CI only the evals workflow gets it, per step, from the evals environment.",
    )
    embed_model: str = Field(
        default="embed-v5.0-pro", description="Cohere embedding model."
    )
    embed_batch_size: int = Field(
        default=96, ge=1, le=96, description="Texts per embed call (Cohere max 96)."
    )
    chroma_dir: Path = Field(
        default=REPO_ROOT / "chroma_db",
        description="Folder for the Chroma index; the BM25 keyword index lives in its bm25/ folder.",
    )
    collection_name: str = Field(default="prescribing_info")
    rerank_model: str = Field(
        default="rerank-v5.0-fast", description="Cohere model that reranks candidates."
    )
    rerank_candidates: int = Field(
        default=30,
        ge=1,
        le=200,
        description="Chunks each search hands the reranker, fused from this many vector and this many BM25 candidates.",
    )
    skips_rerank: bool = Field(
        default=False,
        description="Keep the fused search order and skip the paid rerank call.",
    )
    skips_bm25: bool = Field(
        default=False,
        description="Search by vector alone, without the BM25 keyword index. For baseline evals.",
    )
    min_rerank_score: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="A search whose best rerank score is below this is weak: retried once, then dropped. When every search is dropped the question is refused without asking the answer model. 0 never refuses; `drug-rag evals floor` suggests a value.",
    )
    skips_retrieval_retry: bool = Field(
        default=False,
        description="Drop weak searches straight away instead of retrying each once with a wider search.",
    )
    retry_candidates: int = Field(
        default=100,
        ge=1,
        le=500,
        description="Chunks a retried search hands the reranker, fused the same way, with its section filter dropped.",
    )
    skips_query_planning: bool = Field(
        default=False,
        description="Search the question as it is: no section filter, class names, spelling fixes or clarifications. For baseline evals.",
    )
    planner_model: str = Field(
        default="claude-haiku-5-5",
        description="Anthropic model that plans searches for questions about several drugs, a drug class or no indexed drug. Needs the Anthropic key; without it those questions get one search per drug.",
    )
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        description="Anthropic key for answers. Locally in .env; in CI only from the evals environment.",
    )
    answer_model: str = Field(
        default="claude-sonnet-5-5", description="Anthropic model that writes answers."
    )
    answer_passages: int = Field(
        default=6, ge=1, le=20, description="Label passages given to the answer model."
    )
    skips_answer_checks: bool = Field(
        default=False,
        description="Return answers that fail the citation checks instead of retrying once and refusing. For debugging only.",
    )
    request_deadline_seconds: float = Field(
        default=60.0,
        gt=0,
        description="Refuse a question that isn't answered within this many seconds, retries included.",
    )
    judge_model: str = Field(
        default="claude-haiku-5-5",
        description="Anthropic model that judges answer faithfulness in evals.",
    )
    logs_prompts: bool = Field(
        default=False,
        description="Put question text and model prompts in logs and traces. They can hold health details.",
    )
    logfire_token: SecretStr | None = Field(
        default=None,
        description="Logfire write token. Without it, traces stay on this machine.",
    )
    logs_are_json: bool = Field(
        default=False,
        description="Write logs as JSON lines instead of console output.",
    )

    @model_validator(mode="after")
    def _floor_needs_rerank(self) -> Settings:
        if self.min_rerank_score > 0 and self.skips_rerank:
            raise ValueError(
                "DRUG_RAG_MIN_RERANK_SCORE needs rerank scores; "
                "it can't be above 0 while DRUG_RAG_SKIPS_RERANK=true"
            )
        return self

    @property
    def spl_dir(self) -> Path:
        return self.data_dir / "spl"

    @property
    def manifest_path(self) -> Path:
        return self.data_dir / "manifest.json"

    @property
    def bm25_dir(self) -> Path:
        """The BM25 keyword index, inside the Chroma folder so the two travel together."""
        return self.chroma_dir / "bm25"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
