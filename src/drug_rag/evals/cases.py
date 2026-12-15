"""Case shapes and dataset files for the retrieval and safety suites.

Inputs are the app's own ``Question`` and outputs its ``RetrievalResult``; what a
case expects lives in its metadata, because it names a drug and section rather
than a full retrieval result.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic_evals import Dataset

from drug_rag.index.search import Question, RetrievalResult, RetrievedChunk
from drug_rag.parse.spl import BOXED_WARNING
from drug_rag.settings import REPO_ROOT

EVALS_DIR = REPO_ROOT / "evals"
DATASETS_DIR = EVALS_DIR / "datasets"
HANDWRITTEN = DATASETS_DIR / "handwritten.yaml"
GENERATED = DATASETS_DIR / "generated.yaml"
THRESHOLDS = EVALS_DIR / "thresholds.toml"

INDICATIONS = "34067-9"
DOSAGE = "34068-7"
CONTRAINDICATIONS = "34070-3"
WARNINGS_AND_PRECAUTIONS = "43685-7"
USE_IN_SPECIFIC_POPULATIONS = "43684-0"


class Category(StrEnum):
    BOXED_WARNING = "boxed_warning"
    INDICATIONS = "indications"
    DOSING = "dosing"
    CONTRAINDICATIONS = "contraindications"
    WARNINGS = "warnings"
    CONFUSABLE = "confusable"


SAFETY_CATEGORIES = frozenset({Category.BOXED_WARNING, Category.CONFUSABLE})


class ExpectedSource(BaseModel):
    """Which chunks count as a right answer: any of these drugs, in any of these sections."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slugs: list[str] = Field(min_length=1)
    loinc_codes: list[str] = Field(
        default_factory=list, description="Section codes that count; empty means any."
    )
    section_numbers: list[str] = Field(
        default_factory=list,
        description='Section numbers that count, with their subsections ("1" matches 1.2).',
    )
    boxed_warning: bool = Field(
        default=False, description="The rank 1 hit must be this drug's boxed warning."
    )

    def matches(self, hit: RetrievedChunk) -> bool:
        m = hit.metadata
        return self.matches_section(m.slug, m.loinc_code, m.section_number)

    def matches_section(self, slug: str, loinc_code: str, number: str | None) -> bool:
        if slug not in self.slugs:
            return False
        if not self.loinc_codes and not self.section_numbers:
            return True
        if loinc_code in self.loinc_codes:
            return True
        return number is not None and any(
            number == n or number.startswith(f"{n}.") for n in self.section_numbers
        )

    def is_boxed_warning(self, hit: RetrievedChunk) -> bool:
        return (
            hit.metadata.slug in self.slugs and hit.metadata.loinc_code == BOXED_WARNING
        )


class CaseMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: Category
    expect: ExpectedSource
    source_quote: str | None = Field(
        default=None, description="Words from the label that answer the question."
    )
    label_version: int | None = Field(
        default=None, description="Label version the case was checked against."
    )


type RetrievalDataset = Dataset[Question, RetrievalResult, CaseMeta]


def load_dataset(path: Path) -> RetrievalDataset:
    return Dataset[Question, RetrievalResult, CaseMeta].from_file(path)


def load_cases(*paths: Path) -> RetrievalDataset:
    """Every case from the dataset files that exist, as one dataset."""
    cases = [c for p in paths if p.exists() for c in load_dataset(p).cases]
    names = [c.name for c in cases]
    duplicates = sorted({n for n in names if n is not None and names.count(n) > 1})
    if duplicates:
        raise ValueError(f"duplicate case names: {duplicates}")
    return Dataset[Question, RetrievalResult, CaseMeta](name="drug-rag", cases=cases)
