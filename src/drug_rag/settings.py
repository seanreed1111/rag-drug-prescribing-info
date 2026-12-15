"""Application settings, read from the environment and an optional .env file.

Every variable uses the ``DRUG_RAG_`` prefix. Paths default to folders under the
repository root, so commands behave the same from any working directory.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime configuration for drug-rag."""

    model_config = SettingsConfigDict(
        env_prefix="DRUG_RAG_",
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    data_dir: Path = Field(
        default=REPO_ROOT / "data",
        description="Folder for downloaded labels (spl/) and manifest.json.",
    )
    dailymed_base_url: str = Field(
        default="https://dailymed.nlm.nih.gov/dailymed/services/v2",
        description="DailyMed web services root.",
    )
    download_concurrency: int = Field(
        default=4,
        ge=1,
        le=8,
        description="Labels downloaded at once; DailyMed is a shared public service.",
    )
    http_timeout_seconds: float = Field(default=60.0, gt=0)
    logs_are_json: bool = Field(
        default=False,
        description="Write logs as JSON lines instead of console output.",
    )

    @property
    def spl_dir(self) -> Path:
        return self.data_dir / "spl"

    @property
    def manifest_path(self) -> Path:
        return self.data_dir / "manifest.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
