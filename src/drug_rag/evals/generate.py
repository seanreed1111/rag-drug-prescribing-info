"""Cases generated from the downloaded labels, and offline checks of every dataset.

Generated: one boxed-warning case per label that has one, and one indications
case per drug, taken from the parsed section codes. They are rebuilt with
``drug-rag evals generate`` whenever labels change; nobody edits them by hand.
"""

from __future__ import annotations

from pydantic_evals import Case, Dataset

from drug_rag.evals.cases import (
    EVALS_DIR,
    INDICATIONS,
    CaseMeta,
    Category,
    ExpectedSource,
    RetrievalDataset,
)
from drug_rag.evals.evaluators import CUSTOM_EVALUATORS, CUSTOM_REPORT_EVALUATORS
from drug_rag.index.ingest import chunks_for
from drug_rag.index.search import Question, RetrievalResult, RetrievedChunk
from drug_rag.parse.chunk import Chunk
from drug_rag.parse.spl import BOXED_WARNING, parse_spl
from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog
from drug_rag.sources.manifest import Manifest


def generate_cases(manifest: Manifest, settings: Settings) -> RetrievalDataset:
    cases: list[Case[Question, RetrievalResult, CaseMeta]] = []
    for slug, entry in sorted(manifest.entries.items()):
        label = parse_spl((settings.data_dir / entry.path).read_bytes())
        if label.boxed_warnings:
            cases.append(
                Case(
                    name=f"{slug}-boxed-warning",
                    inputs=Question(
                        text=f"What is the boxed warning for {entry.brand}?"
                    ),
                    metadata=CaseMeta(
                        category=Category.BOXED_WARNING,
                        expect=ExpectedSource(
                            slugs=[slug],
                            loinc_codes=[BOXED_WARNING],
                            boxed_warning=True,
                        ),
                        label_version=entry.version,
                    ),
                )
            )
        numbers = sorted(
            {
                s.number
                for s in label.sections
                if s.loinc_code == INDICATIONS and s.number is not None
            }
        )
        cases.append(
            Case(
                name=f"{slug}-indications",
                inputs=Question(
                    text=f"What is {entry.brand} ({entry.generic}) approved to treat?"
                ),
                metadata=CaseMeta(
                    category=Category.INDICATIONS,
                    expect=ExpectedSource(
                        slugs=[slug], loinc_codes=[INDICATIONS], section_numbers=numbers
                    ),
                    label_version=entry.version,
                ),
            )
        )
    return Dataset[Question, RetrievalResult, CaseMeta](name="generated", cases=cases)


def save_dataset(dataset: RetrievalDataset, path_stem: str) -> None:
    dataset.to_file(
        EVALS_DIR / "datasets" / f"{path_stem}.yaml",
        custom_evaluator_types=CUSTOM_EVALUATORS,
        custom_report_evaluator_types=CUSTOM_REPORT_EVALUATORS,
    )


def check_cases(
    cases: RetrievalDataset,
    catalog: Catalog,
    *,
    manifest: Manifest | None = None,
    settings: Settings | None = None,
) -> list[str]:
    """Problems with the cases that need no key: unknown drugs, missing sections, stale versions.

    With a manifest and settings, each case's expected section must exist in the
    parsed chunks of a downloaded label.
    """
    known = {label.slug for label in catalog.labels}
    chunks: dict[str, list[Chunk]] = {}
    problems: list[str] = []
    for case in cases.cases:
        meta = case.metadata
        if meta is None:
            problems.append(f"{case.name}: no metadata")
            continue
        expect = meta.expect
        if expect is None:
            continue
        for slug in expect.slugs:
            if slug not in known:
                problems.append(f"{case.name}: {slug} is not in labels.toml")
                continue
            if manifest is None or settings is None or slug not in manifest.entries:
                continue
            entry = manifest.entries[slug]
            if meta.label_version is not None and meta.label_version != entry.version:
                problems.append(
                    f"{case.name}: checked against v{meta.label_version}, "
                    f"label is now v{entry.version}; recheck it"
                )
            if slug not in chunks:
                chunks[slug] = chunks_for(entry, settings)
        if manifest is None or settings is None:
            continue
        present = [
            c
            for slug in expect.slugs
            for c in chunks.get(slug, [])
            if expect.matches(
                RetrievedChunk(
                    id=c.id,
                    text=c.text,
                    metadata=c.metadata,
                    distance=0,
                    fused_score=0,
                )
            )
        ]
        downloaded = any(s in chunks for s in expect.slugs)
        if downloaded and not present:
            problems.append(f"{case.name}: no chunk matches the expected section")
        if expect.requires_all_slugs:
            missing = sorted(
                s
                for s in expect.slugs
                if s in chunks and s not in {c.metadata.slug for c in present}
            )
            if missing:
                problems.append(
                    f"{case.name}: no chunk matches the expected section for {missing}"
                )
        if (
            downloaded
            and expect.boxed_warning
            and not any(c.metadata.loinc_code == BOXED_WARNING for c in present)
        ):
            problems.append(f"{case.name}: label has no boxed warning chunk")
    return problems
