"""Eval datasets, evaluators and suites, offline: hashing embedder, temp Chroma."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_evals import Case, Dataset

from drug_rag.evals.cases import (
    GENERATED,
    HANDWRITTEN,
    CaseMeta,
    Category,
    ExpectedSource,
    load_cases,
)
from drug_rag.evals.generate import check_cases, generate_cases
from drug_rag.evals.suites import Suite, Thresholds, averages, failures, run_suite
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.index.search import Question, RetrievalResult, retrieve
from drug_rag.settings import Settings
from drug_rag.sources.catalog import load_catalog
from tests.test_index import _catalog, _store, _write_label

EVALS = Path(__file__).parents[1] / "evals"


def test_every_dataset_loads_and_names_known_drugs() -> None:
    cases = load_cases(HANDWRITTEN, GENERATED)
    assert len(cases.cases) >= 16
    assert check_cases(cases, load_catalog()) == []


def test_thresholds_file_loads_and_gates_boxed_warnings_at_100_percent() -> None:
    thresholds = Thresholds.load(EVALS / "thresholds.toml")
    assert thresholds.safety["boxed_warning_first"] == 1.0


def _case(
    name: str, slug: str, **expect: object
) -> Case[Question, RetrievalResult, CaseMeta]:
    category = (
        Category.BOXED_WARNING if expect.get("boxed_warning") else Category.DOSING
    )
    return Case(
        name=name,
        inputs=Question(text=name),
        metadata=CaseMeta(
            category=category,
            expect=ExpectedSource.model_validate({"slugs": [slug], **expect}),
        ),
    )


async def test_suites_score_the_examplol_label(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    generated = generate_cases(manifest, settings)
    assert [c.name for c in generated.cases] == [
        "examplol-boxed-warning",
        "examplol-indications",
    ]
    assert (
        check_cases(
            generated, _catalog("examplol"), manifest=manifest, settings=settings
        )
        == []
    )

    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)

    async def task(question: Question) -> RetrievalResult:
        return await retrieve(question, embedder, store)

    safety = await run_suite(generated, Suite.SAFETY, task)
    assert averages(safety) == {"boxed_warning_first": 1.0}
    assert failures(safety, {"boxed_warning_first": 1.0}) == []

    cases = Dataset[Question, RetrievalResult, CaseMeta](
        name="t",
        cases=[
            *generated.cases,
            _case("examplol-dose", "examplol", section_numbers=["2"]),
            _case("not-in-label", "examplol", loinc_codes=["00000-0"]),
        ],
    )
    retrieval = await run_suite(cases, Suite.RETRIEVAL, task)
    means = averages(retrieval)
    assert means["hit_at_k"] == pytest.approx(0.75)
    assert failures(retrieval, {"hit_at_k": 0.9, "drug_precision": 0.5}) == [
        "drug_precision: no case produced it",
        "hit_at_k: 0.750 is below 0.900",
    ]
    by_category = {a.title: a for a in retrieval.analyses}
    assert set(by_category) == {"hit@k by category", "MRR"}


def test_check_cases_flags_bad_cases(settings: Settings, examplol_xml: bytes) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    stale = _case("stale", "examplol", loinc_codes=["34066-1"], boxed_warning=True)
    stale = Case(
        name="stale",
        inputs=stale.inputs,
        metadata=stale.metadata.model_copy(update={"label_version": 26})
        if stale.metadata
        else None,
    )
    cases = Dataset[Question, RetrievalResult, CaseMeta](
        name="t",
        cases=[
            _case("unknown-drug", "nonexistol"),
            _case("missing-section", "examplol", loinc_codes=["00000-0"]),
            stale,
        ],
    )
    assert check_cases(
        cases, _catalog("examplol"), manifest=manifest, settings=settings
    ) == [
        "unknown-drug: nonexistol is not in labels.toml",
        "missing-section: no chunk matches the expected section",
        "stale: checked against v26, label is now v27; recheck it",
    ]


@pytest.mark.labels
def test_every_case_matches_a_section_in_the_downloaded_labels() -> None:
    from drug_rag.settings import get_settings
    from drug_rag.sources.manifest import Manifest

    real = get_settings()
    manifest = Manifest.load(real.manifest_path)
    if not manifest.entries:
        pytest.skip("no labels downloaded")
    cases = load_cases(HANDWRITTEN, GENERATED)
    assert check_cases(cases, load_catalog(), manifest=manifest, settings=real) == []
