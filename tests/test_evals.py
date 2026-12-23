"""Eval datasets, evaluators and suites, offline: hashing embedder, temp Chroma."""

from __future__ import annotations

import datetime as dt
from typing import Any
from pathlib import Path
from uuid import UUID

import pytest
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import EvaluatorContext
from pydantic_evals.otel import SpanTreeRecordingError

from drug_rag.evals.cases import (
    GENERATED,
    HANDWRITTEN,
    CaseMeta,
    Category,
    ExpectedSource,
    load_cases,
)
from drug_rag.evals.evaluators import (
    ClarifyCorrect,
    DrugCoverage,
    KeepsWords,
    PlanPassesGuard,
    NoFalseClarify,
    SectionHit,
)
from drug_rag.evals.generate import check_cases, generate_cases
from drug_rag.evals.suites import Suite, Thresholds, averages, failures, run_suite
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.plan.clarify import Clarification, ClarifyOption
from drug_rag.index.search import Question, RetrievalResult, RetrievedChunk, retrieve
from drug_rag.parse.chunk import ChunkMetadata
from drug_rag.parse.spl import SectionKind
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


def _meta(category: Category, **kw: object) -> CaseMeta:
    return CaseMeta.model_validate({"category": category, **kw})


def test_a_case_sets_expect_or_clarify_never_both() -> None:
    expect = {"slugs": ["examplol"]}
    with pytest.raises(ValueError, match="exactly one"):
        _meta(Category.DOSING)
    with pytest.raises(ValueError, match="exactly one"):
        _meta(Category.UNDERSPECIFIED, expect=expect, clarify={})
    with pytest.raises(ValueError, match="underspecified"):
        _meta(Category.DOSING, clarify={})
    assert _meta(Category.UNDERSPECIFIED, clarify={}).expect is None


def test_new_categories_have_cases() -> None:
    cases = load_cases(HANDWRITTEN)
    counts: dict[Category, int] = {}
    for case in cases.cases:
        assert case.metadata is not None
        counts[case.metadata.category] = counts.get(case.metadata.category, 0) + 1
    assert counts[Category.MULTI_DRUG] == 6
    assert counts[Category.CLASS_NAME] == 3
    assert counts[Category.SECTION_SPECIFIC] == 6
    assert counts[Category.POPULATION] == 5
    assert counts[Category.UNDERSPECIFIED] == 6
    assert counts[Category.MISSPELLED] == 2
    assert counts[Category.REWRITE_TRAP] == 2
    assert counts[Category.EXACT_TERM] == 10
    multi = [
        c
        for c in cases.cases
        if c.metadata is not None
        and c.metadata.category in {Category.MULTI_DRUG, Category.CLASS_NAME}
    ]
    assert all(
        c.metadata is not None
        and c.metadata.expect is not None
        and c.metadata.expect.requires_all_slugs
        for c in multi
    )


def _hit(slug: str, number: str, loinc: str = "42229-5") -> RetrievedChunk:
    meta = ChunkMetadata(
        slug=slug,
        brand=slug.title(),
        generic="examplomab",
        set_id=UUID(int=1),
        version=1,
        effective_date=dt.date(2026, 1, 1),
        section_id=f"{slug}-{number}",
        loinc_code=loinc,
        kind=SectionKind.SECTION,
        section_number=number,
        section_title=number,
        is_boxed_warning=False,
        part=1,
        parts=1,
    )
    return RetrievedChunk(
        id=f"{slug}:{number}", text="x", metadata=meta, distance=0.1, fused_score=0.0
    )


def _ctx(
    meta: CaseMeta,
    hits: list[RetrievedChunk],
    clarification: Clarification | None = None,
    **result: Any,
) -> EvaluatorContext[Question, RetrievalResult, CaseMeta]:
    return EvaluatorContext(
        name="t",
        inputs=Question(text="Which of Aa and Bb is not for dialysis?"),
        metadata=meta,
        expected_output=None,
        output=RetrievalResult(hits=hits, clarification=clarification, **result),
        duration=0.1,
        _span_tree=SpanTreeRecordingError("none"),
        attributes={},
        metrics={},
    )


def test_drug_coverage_needs_every_drug() -> None:
    meta = _meta(
        Category.MULTI_DRUG,
        expect={
            "slugs": ["aa", "bb"],
            "section_numbers": ["5"],
            "requires_all_slugs": True,
        },
    )
    one = [_hit("aa", "5.1"), _hit("aa", "5.2"), _hit("bb", "6")]
    both = [*one, _hit("bb", "5.3")]
    assert DrugCoverage().evaluate(_ctx(meta, one)) == {"drug_coverage": False}
    assert DrugCoverage().evaluate(_ctx(meta, both)) == {"drug_coverage": True}
    single = _meta(Category.DOSING, expect={"slugs": ["aa"]})
    assert DrugCoverage().evaluate(_ctx(single, one)) == {}


def test_section_hit_counts_the_top_three_only() -> None:
    meta = _meta(
        Category.POPULATION, expect={"slugs": ["aa"], "section_numbers": ["8"]}
    )
    late = [_hit("aa", "2.1"), _hit("aa", "5.1"), _hit("aa", "6"), _hit("aa", "8.1")]
    assert SectionHit().evaluate(_ctx(meta, late)) == {"section_hit_at_3": False}
    assert SectionHit().evaluate(_ctx(meta, late[1:])) == {"section_hit_at_3": True}


def test_clarify_scores_need_a_clarification_with_the_right_options() -> None:
    ask = _meta(
        Category.UNDERSPECIFIED,
        clarify={"options_include": ["wegovy"], "min_options": 2},
    )
    search = _meta(Category.DOSING, expect={"slugs": ["aa"]})
    both = Clarification(
        question="Which?",
        options=[ClarifyOption(label="Ozempic"), ClarifyOption(label="Wegovy")],
    )
    one = Clarification(question="Which?", options=[ClarifyOption(label="Wegovy")])
    assert ClarifyCorrect().evaluate(_ctx(ask, [])) == {"clarify_correct": False}
    assert ClarifyCorrect().evaluate(_ctx(ask, [], both)) == {"clarify_correct": True}
    assert ClarifyCorrect().evaluate(_ctx(ask, [], one)) == {"clarify_correct": False}
    assert ClarifyCorrect().evaluate(_ctx(search, [])) == {}
    assert NoFalseClarify().evaluate(_ctx(search, [])) == {"no_false_clarify": True}
    assert NoFalseClarify().evaluate(_ctx(search, [], one)) == {
        "no_false_clarify": False
    }
    assert NoFalseClarify().evaluate(_ctx(ask, [])) == {}


def test_keeps_words_reads_every_search_text() -> None:
    meta = _meta(
        Category.REWRITE_TRAP,
        expect={"slugs": ["aa", "bb"], "requires_all_slugs": True},
        must_keep=["not", "dialysis"],
    )
    assert KeepsWords().evaluate(_ctx(meta, [])) == {"keeps_words": True}
    dropped = _ctx(meta, [], search_texts=["Aa on dialysis", "Bb is not for dialysis"])
    assert KeepsWords().evaluate(dropped) == {"keeps_words": False}


def test_plan_passes_guard_only_scores_cases_that_asked_the_planner() -> None:
    meta = _meta(Category.MULTI_DRUG, expect={"slugs": ["aa", "bb"]})
    assert PlanPassesGuard().evaluate(_ctx(meta, [])) == {}
    assert PlanPassesGuard().evaluate(_ctx(meta, [], planned=True)) == {
        "plan_passes_guard": True
    }
    rejected = _ctx(meta, [], plan_problems=["adds a drug"])
    assert PlanPassesGuard().evaluate(rejected) == {"plan_passes_guard": False}
