"""``data/manifest.json``: which version of each label is on disk.

Every chunk and citation later carries ``set_id`` and ``version`` from here, so an
answer can always say which label version it came from.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    slug: str
    brand: str
    generic: str
    rank: int
    set_id: UUID
    version: int
    effective_date: dt.date
    title: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    path: str = Field(description="Path relative to the data folder.")
    downloaded_at: dt.datetime


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: dict[str, ManifestEntry] = Field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Manifest:
        if not path.exists():
            return cls()
        return cls.model_validate_json(path.read_text(encoding="utf-8"))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        ordered = Manifest(entries=dict(sorted(self.entries.items())))
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(ordered.model_dump_json(indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
