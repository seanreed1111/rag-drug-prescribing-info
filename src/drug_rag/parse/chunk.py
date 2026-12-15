"""Turn parsed label sections into chunks ready to embed.

One chunk per section, with a contextual header prepended so the embedding knows
which drug and section the words belong to::

    Eliquis (apixaban) > 5 WARNINGS AND PRECAUTIONS > 5.1 Bleeding Risk

Only sections over ``max_tokens`` are split, on block boundaries (paragraphs, list
items, whole tables). A table is never split, even when it alone is over the limit.
"""

from __future__ import annotations

import datetime as dt
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from drug_rag.parse.spl import LabelSection, ParsedLabel, SectionKind

DEFAULT_MAX_TOKENS = 1500
_CHARS_PER_TOKEN = 4  # rough English average; good enough to decide when to split


class ChunkMetadata(BaseModel):
    """Flat, scalar metadata: what a vector store can filter on and a citation needs."""

    model_config = ConfigDict(frozen=True)

    slug: str
    brand: str
    generic: str
    set_id: UUID
    version: int
    effective_date: dt.date
    section_id: str
    loinc_code: str
    kind: SectionKind
    section_number: str | None = None
    section_title: str
    is_boxed_warning: bool
    part: int
    parts: int


class Chunk(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    text: str
    metadata: ChunkMetadata


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // _CHARS_PER_TOKEN)


def context_header(brand: str, generic: str, section: LabelSection) -> str:
    return " > ".join((f"{brand} ({generic})", *section.path))


def _split_blocks(text: str, max_tokens: int) -> list[str]:
    if estimate_tokens(text) <= max_tokens:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    for block in text.split("\n\n"):
        candidate = "\n\n".join((*current, block))
        if current and estimate_tokens(candidate) > max_tokens:
            parts.append("\n\n".join(current))
            current = [block]
        else:
            current.append(block)
    if current:
        parts.append("\n\n".join(current))
    return parts


def chunk_label(
    label: ParsedLabel,
    *,
    slug: str,
    brand: str,
    generic: str,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for section in label.sections:
        header = context_header(brand, generic, section)
        bodies = _split_blocks(section.text, max_tokens)
        for index, body in enumerate(bodies, start=1):
            meta = ChunkMetadata(
                slug=slug,
                brand=brand,
                generic=generic,
                set_id=label.set_id,
                version=label.version,
                effective_date=label.effective_date,
                section_id=section.section_id,
                loinc_code=section.loinc_code,
                kind=section.kind,
                section_number=section.number,
                section_title=section.title,
                is_boxed_warning=section.is_boxed_warning,
                part=index,
                parts=len(bodies),
            )
            chunks.append(
                Chunk(
                    id=f"{label.set_id}:{label.version}:{section.section_id}:{index}",
                    text=f"{header}\n\n{body}",
                    metadata=meta,
                )
            )
    return chunks
