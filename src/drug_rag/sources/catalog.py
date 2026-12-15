"""The reviewed list of labels to index, loaded from ``labels.toml``."""

from __future__ import annotations

import re
import tomllib
from importlib import resources
from pathlib import Path
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

LABELS_FILE = Path(str(resources.files("drug_rag.sources").joinpath("labels.toml")))

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(_[a-z0-9]+)*$")]


class LabelSpec(BaseModel):
    """One drug label: what to search for and, once reviewed, which SPL to fetch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slug: Slug
    brand: str = Field(min_length=1)
    generic: str = Field(min_length=1)
    rank: int = Field(ge=1)
    set_id: UUID | None = None

    @property
    def is_pinned(self) -> bool:
        return self.set_id is not None


class Catalog(BaseModel):
    """All labels, with uniqueness checks across entries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    labels: tuple[LabelSpec, ...] = Field(alias="label")

    @model_validator(mode="after")
    def _unique(self) -> Catalog:
        for field in ("slug", "brand", "rank"):
            values = [getattr(label, field) for label in self.labels]
            dupes = {v for v in values if values.count(v) > 1}
            if dupes:
                raise ValueError(f"duplicate {field} in labels.toml: {sorted(dupes)}")
        set_ids = [label.set_id for label in self.labels if label.set_id is not None]
        if len(set_ids) != len(set(set_ids)):
            raise ValueError("two labels are pinned to the same set_id")
        return self

    @property
    def pinned(self) -> tuple[LabelSpec, ...]:
        return tuple(label for label in self.labels if label.is_pinned)

    @property
    def unpinned(self) -> tuple[LabelSpec, ...]:
        return tuple(label for label in self.labels if not label.is_pinned)

    def by_slug(self, slug: str) -> LabelSpec:
        for label in self.labels:
            if label.slug == slug:
                return label
        raise KeyError(slug)


def load_catalog(path: Path = LABELS_FILE) -> Catalog:
    with path.open("rb") as fh:
        return Catalog.model_validate(tomllib.load(fh))


_SET_ID_LINE = re.compile(r'^set_id = ".*"\n', re.MULTILINE)


def pin_set_ids(path: Path, chosen: dict[str, UUID]) -> None:
    """Write ``set_id`` lines for the given slugs, keeping comments and order.

    Entries already pinned are left alone; ``chosen`` only fills gaps.
    """
    blocks = path.read_text(encoding="utf-8").split("[[label]]\n")
    out = [blocks[0]]
    for block in blocks[1:]:
        match = re.search(r'^slug = "([^"]+)"$', block, re.MULTILINE)
        slug = match.group(1) if match else None
        if slug in chosen and not _SET_ID_LINE.search(block):
            lines = block.split("\n")
            insert_at = (
                next(i for i, line in enumerate(lines) if line.startswith("rank = "))
                + 1
            )
            lines.insert(insert_at, f'set_id = "{chosen[slug]}"')
            block = "\n".join(lines)
        out.append(block)
    path.write_text("[[label]]\n".join(out), encoding="utf-8")
