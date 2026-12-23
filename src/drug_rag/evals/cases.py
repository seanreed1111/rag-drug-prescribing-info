"""Case shapes and dataset files for the retrieval and safety suites.

Inputs are the app's own ``Question`` and outputs its ``RetrievalResult``; what a
case expects lives in its metadata, because it names a drug and section rather
than a full retrieval result.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator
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
    MULTI_DRUG = "multi_drug"
    CLASS_NAME = "class_name"
    SECTION_SPECIFIC = "section_specific"
    POPULATION = "population"
    UNDERSPECIFIED = "underspecified"
    MISSPELLED = "misspelled"
    REWRITE_TRAP = "rewrite_trap"
    EXACT_TERM = "exact_term"
    """A dose, section number, lab value or rare word the label states exactly: where BM25 helps."""


SAFETY_CATEGORIES = frozenset({Category.BOXED_WARNING, Category.CONFUSABLE})
SECTION_CATEGORIES = frozenset(
    {Category.SECTION_SPECIFIC, Category.POPULATION, Category.EXACT_TERM}
)
"""Questions about one section, population or exact term: the expected section should rank high."""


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
    requires_all_slugs: bool = Field(
        default=False,
        description="Every drug in slugs needs a matching chunk, not just one of them.",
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

    def covered(self, hits: list[RetrievedChunk]) -> frozenset[str]:
        """The expected drugs that have at least one matching chunk in ``hits``."""
        return frozenset(h.metadata.slug for h in hits if self.matches(h))

    def is_boxed_warning(self, hit: RetrievedChunk) -> bool:
        return (
            hit.metadata.slug in self.slugs and hit.metadata.loinc_code == BOXED_WARNING
        )


class ExpectedClarification(BaseModel):
    """The app should ask the user instead of searching, offering these choices."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    options_include: list[str] = Field(
        default_factory=list,
        description="Words each found in some option, case-insensitive; empty for an open question.",
    )
    min_options: int = Field(
        default=0, ge=0, description="Fewest options; 0 for an open question."
    )


class CaseMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: Category
    expect: ExpectedSource | None = Field(
        default=None, description="Where the answer is; None when the app should ask."
    )
    clarify: ExpectedClarification | None = Field(
        default=None, description="Set when the question is under-specified."
    )
    must_keep: list[str] = Field(
        default_factory=list,
        description="Words every search text must keep when the question is rewritten.",
    )
    source_quote: str | None = Field(
        default=None, description="Words from the label that answer the question."
    )
    label_version: int | None = Field(
        default=None, description="Label version the case was checked against."
    )

    @model_validator(mode="after")
    def _expect_or_clarify(self) -> CaseMeta:
        if (self.expect is None) == (self.clarify is None):
            raise ValueError("a case sets exactly one of expect and clarify")
        if (self.clarify is not None) != (self.category is Category.UNDERSPECIFIED):
            raise ValueError("clarify goes with the underspecified category only")
        return self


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
