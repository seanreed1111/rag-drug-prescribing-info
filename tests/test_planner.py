"""The planner, its guard and the per-drug searches. Scripted planner, no paid calls."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import override
from uuid import UUID

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from drug_rag.answer.answer import UNINDEXED, Answer, Answerer
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.rerank import Ranked
from drug_rag.index.search import (
    Question,
    RetrievalResult,
    RetrievedChunk,
    merge_with_quota,
    retrieve,
)
from drug_rag.index.store import ChromaStore
from drug_rag.parse.chunk import Chunk, ChunkMetadata
from drug_rag.parse.spl import SectionKind
from drug_rag.evals.cases import HANDWRITTEN, Category, load_cases
from drug_rag.plan.aliases import Aliases, load_aliases
from drug_rag.plan.analyze import Analyzer
from drug_rag.plan.guard import check_plan
from drug_rag.plan.planner import (
    HaikuPlanner,
    QueryPlan,
    SubQuery,
    planner_prompt,
)
from drug_rag.plan.searches import Search, fan_out
from drug_rag.settings import Settings
from drug_rag.sources.catalog import Catalog, load_catalog
from tests.fakes import ScriptedModel, ScriptedPlanner, refuse, scripted_agent
from tests.test_index import _store

CATALOG = load_catalog()
LABELS = {label.slug: label for label in CATALOG.labels}
REAL = Analyzer(CATALOG, load_aliases())

DIALYSIS = "Which of Jardiance and Farxiga is not recommended for patients on dialysis?"


def _plan(*subs: tuple[str | None, str], unindexed: Sequence[str] = ()) -> QueryPlan:
    return QueryPlan(
        sub_queries=[SubQuery(drug=d, facet=f) for d, f in subs],
        unindexed_drugs=list(unindexed),
    )


def _check(plan: QueryPlan, question: str = DIALYSIS) -> list[str]:
    analysis = REAL.analyze(question, drug=None, indication=None)
    return check_plan(
        plan, question=question, analysis=analysis, labels=LABELS, drugs=REAL.drugs
    )


def test_a_plan_built_from_the_questions_words_passes() -> None:
    plan = _plan(
        ("jardiance", "not recommended for patients on dialysis"),
        ("farxiga", "not recommended dialysis"),
    )
    assert _check(plan) == []


@pytest.mark.parametrize(
    ("facet", "problem"),
    [
        ("recommended for patients on dialysis", "drops a negation"),
        ("not recommended for patients", "drops patient group: renal impairment"),
        ("not recommended dialysis 10", "adds a number"),
        ("not recommended dialysis in pregnancy", "adds patient group: pregnancy"),
        (
            "not recommended dialysis heart failure",
            "adds words the question doesn't have",
        ),
        (" ".join(["not dialysis"] * 8), "has a facet over 15 words"),
    ],
)
def test_the_guard_rejects_a_facet_that_adds_or_drops(facet: str, problem: str) -> None:
    plan = _plan(("jardiance", facet), ("farxiga", "not recommended dialysis"))
    assert problem in _check(plan)


def test_the_guard_rejects_added_and_missing_drugs() -> None:
    added = _plan(
        ("jardiance", "not recommended dialysis"),
        ("farxiga", "not recommended dialysis"),
        ("xarelto", "not recommended dialysis"),
    )
    assert _check(added) == ["adds a drug: xarelto"]
    missing = _plan(("jardiance", "not recommended dialysis"))
    assert _check(missing) == ["leaves out farxiga"]
    everything = _plan((None, "not recommended dialysis"))
    assert "searches every label though the question names some" in _check(everything)


def test_the_guard_rejects_bad_sections() -> None:
    plan = QueryPlan(
        sub_queries=[
            SubQuery(drug="jardiance", sections=["8a"], facet="not dialysis"),
            SubQuery(drug="farxiga", sections=["8.6"], facet="not dialysis"),
        ]
    )
    assert _check(plan) == ["names a section that isn't a section number"]


def test_the_guard_checks_unindexed_drugs() -> None:
    question = "What is the boxed warning for warfarin?"
    ok = _plan((None, "boxed warning for warfarin"), unindexed=["warfarin"])
    assert _check(ok, question) == []
    invented = _plan((None, "boxed warning"), unindexed=["heparin"])
    assert _check(invented, question) == [
        "calls a drug unindexed that the question doesn't name"
    ]
    added = _plan(("eliquis", "boxed warning"))
    assert _check(added, question) == ["adds a drug: eliquis"]
    indexed = "What is the boxed warning for Eliquis and warfarin?"
    wrong = _plan(("eliquis", "boxed warning"), unindexed=["Eliquis"])
    assert _check(wrong, indexed) == ["calls an indexed drug unindexed"]


def test_a_drug_may_use_its_own_name_in_its_facet() -> None:
    question = "Which SGLT2 inhibitors in the labels are approved for heart failure?"
    plan = _plan(
        ("jardiance", "empagliflozin approved for heart failure"),
        ("farxiga", "Farxiga heart failure"),
    )
    assert _check(plan, question) == []


def test_fan_out_is_one_search_per_drug_with_the_questions_words() -> None:
    two = REAL.analyze(DIALYSIS, drug=None, indication=None)
    assert fan_out(two, REAL.brand) == [
        Search(("farxiga",), f"Farxiga: {DIALYSIS}", two.sections),
        Search(("jardiance",), f"Jardiance: {DIALYSIS}", two.sections),
    ]
    one = REAL.analyze(
        "What is the boxed warning for Eliquis?", drug=None, indication=None
    )
    assert fan_out(one, REAL.brand) == [
        Search(("eliquis",), "What is the boxed warning for Eliquis?", one.sections)
    ]


def _hit(id: str, score: float) -> RetrievedChunk:
    return RetrievedChunk(
        id=id,
        text=id,
        metadata=_meta("alphamab", "6"),
        distance=0.5,
        fused_score=0.0,
        rerank_score=score,
    )


def test_merge_gives_every_drug_a_share_then_the_best_of_the_rest() -> None:
    a = [_hit("a1", 0.9), _hit("a2", 0.8), _hit("a3", 0.7)]
    b = [_hit("b1", 0.2), _hit("b2", 0.1), _hit("a1", 0.05)]
    assert [h.id for h in merge_with_quota([a, b], 4)] == ["a1", "b1", "a2", "b2"]
    assert [h.id for h in merge_with_quota([a, b], 5)] == ["a1", "b1", "a2", "b2", "a3"]
    assert [h.id for h in merge_with_quota([a, b, a], 2)] == ["a1", "b1"]


# A two-label index, built by hand: Alphamab and Betanib.

SET_IDS = {
    "alphamab": UUID("00000000-0000-4000-8000-00000000000a"),
    "betanib": UUID("00000000-0000-4000-8000-00000000000b"),
}
GENERIC = {"alphamab": "alphazumab", "betanib": "betatinib"}
TWO = Catalog.model_validate(
    {
        "label": [
            {"slug": s, "brand": s.title(), "generic": GENERIC[s], "rank": i}
            for i, s in enumerate(SET_IDS, start=1)
        ]
    }
)
SECTIONS = {
    None: "Boxed Warning: serious infections and malignancy",
    "5.1": "Serious infections: tuberculosis and fungal infections were reported",
    "6": "Adverse reactions: nausea, headache and rash",
    "8.1": "Pregnancy: no adequate data in pregnant women",
}


def _meta(slug: str, number: str | None) -> ChunkMetadata:
    return ChunkMetadata(
        slug=slug,
        brand=slug.title(),
        generic=GENERIC[slug],
        set_id=SET_IDS[slug],
        version=1,
        effective_date=dt.date(2026, 1, 1),
        section_id=f"{slug}-{number}",
        loinc_code="42229-5",
        kind=SectionKind.BOXED_WARNING if number is None else SectionKind.SECTION,
        section_number=number,
        section_title=SECTIONS[number].split(":")[0],
        is_boxed_warning=number is None,
        part=1,
        parts=1,
    )


class CountingEmbedder(HashingEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.batches: list[int] = []

    @override
    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        self.batches.append(len(texts))
        return await super().embed_queries(texts)


class CountingReranker:
    """Keeps vector order, scoring by position, and records each query."""

    model = "counting"

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int
    ) -> list[Ranked]:
        self.queries.append(query)
        n = min(top_n, len(documents))
        return [Ranked(index=i, score=1.0 - i / 10) for i in range(n)]


async def _two_label_store(settings: Settings) -> ChromaStore:
    store = _store(settings)
    chunks = [
        Chunk(
            id=f"{slug}:{number}",
            text=f"{slug.title()} ({GENERIC[slug]}) > {text}",
            metadata=_meta(slug, number),
        )
        for slug in SET_IDS
        for number, text in SECTIONS.items()
    ]
    vectors = await HashingEmbedder().embed_documents([c.text for c in chunks])
    store.upsert(chunks, vectors)
    return store


async def _retrieve(
    settings: Settings,
    text: str,
    planner: ScriptedPlanner | None = None,
    *,
    embedder: CountingEmbedder | None = None,
    reranker: CountingReranker | None = None,
) -> RetrievalResult:
    return await retrieve(
        Question(text=text),
        embedder or CountingEmbedder(),
        await _two_label_store(settings),
        k=4,
        analyzer=Analyzer(TWO, Aliases()),
        planner=planner,
        reranker=reranker,
    )


async def test_one_drug_takes_the_fast_path(settings: Settings) -> None:
    embedder, reranker = CountingEmbedder(), CountingReranker()
    planner = ScriptedPlanner(_plan(("alphamab", "infections")))
    got = await _retrieve(
        settings,
        "What does Alphamab say about serious infections?",
        planner,
        embedder=embedder,
        reranker=reranker,
    )
    assert planner.questions == []
    assert embedder.batches == [1]
    assert reranker.queries == ["What does Alphamab say about serious infections?"]
    assert {h.metadata.slug for h in got.hits} == {"alphamab"}
    assert not got.planned


async def test_two_drugs_each_get_their_own_search(settings: Settings) -> None:
    embedder, reranker = CountingEmbedder(), CountingReranker()
    question = "Compare the serious infections warnings of Alphamab and Betanib."
    got = await _retrieve(settings, question, embedder=embedder, reranker=reranker)
    assert got.search_texts == [f"Alphamab: {question}", f"Betanib: {question}"]
    assert embedder.batches == [2]  # one embed call for both
    assert reranker.queries == [
        *got.search_texts,
        question,
    ]  # final order: the question
    assert [h.metadata.slug for h in got.hits].count("alphamab") == 2
    assert [h.metadata.slug for h in got.hits].count("betanib") == 2


async def test_a_plan_that_passes_the_guard_runs(settings: Settings) -> None:
    question = "What do the Alphamab and Betanib labels say about pregnancy?"
    plan = QueryPlan(
        sub_queries=[
            SubQuery(drug="alphamab", sections=["8"], facet="pregnancy"),
            SubQuery(
                drug="betanib", sections=["8"], facet="labels say about pregnancy"
            ),
        ]
    )
    planner = ScriptedPlanner(plan)
    got = await _retrieve(settings, question, planner)
    assert planner.questions == [question]
    assert got.planned and got.plan_problems == []
    assert got.search_texts == [
        "Alphamab: pregnancy",
        "Betanib: labels say about pregnancy",
    ]
    assert got.section_filter == ["8"]
    assert {(h.metadata.slug, h.metadata.section_number) for h in got.hits} == {
        ("alphamab", "8.1"),
        ("alphamab", None),
        ("betanib", "8.1"),
        ("betanib", None),
    }


async def test_a_rejected_plan_falls_back_to_one_search_per_drug(
    settings: Settings,
) -> None:
    question = "Compare the boxed warnings of Alphamab and Betanib."
    planner = ScriptedPlanner(
        _plan(
            ("alphamab", "boxed warnings in pregnancy"), ("betanib", "boxed warnings")
        )
    )
    got = await _retrieve(settings, question, planner)
    assert not got.planned
    assert "adds patient group: pregnancy" in got.plan_problems
    assert got.search_texts == [f"Alphamab: {question}", f"Betanib: {question}"]
    assert {h.metadata.slug for h in got.hits} == {"alphamab", "betanib"}


async def test_a_planner_error_falls_back_too(settings: Settings) -> None:
    question = "Compare the boxed warnings of Alphamab and Betanib."
    planner = ScriptedPlanner(ModelHTTPError(status_code=529, model_name="haiku"))
    got = await _retrieve(settings, question, planner)
    assert got.plan_problems == ["planner failed: ModelHTTPError"]
    assert len(got.search_texts) == 2


async def test_only_unindexed_drugs_searches_nothing(settings: Settings) -> None:
    embedder = CountingEmbedder()
    planner = ScriptedPlanner(
        _plan((None, "boxed warning for warfarin"), unindexed=["warfarin"])
    )
    got = await _retrieve(
        settings, "What is the boxed warning for warfarin?", planner, embedder=embedder
    )
    assert got.hits == [] and got.unindexed == ["warfarin"]
    assert embedder.batches == []


async def test_the_answerer_refuses_unindexed_drugs_without_the_model(
    settings: Settings,
) -> None:
    store = await _two_label_store(settings)
    planner = ScriptedPlanner(
        _plan((None, "boxed warning for warfarin"), unindexed=["warfarin"])
    )

    async def retriever(question: Question) -> RetrievalResult:
        return await retrieve(
            question,
            HashingEmbedder(),
            store,
            k=4,
            analyzer=Analyzer(TWO, Aliases()),
            planner=planner,
        )

    model = ScriptedModel(lambda sources, question: refuse("not asked"))
    answerer = Answerer(retriever, model, drugs=DrugMatcher(TWO))
    got = await answerer(Question(text="What is the boxed warning for warfarin?"))
    assert isinstance(got, Answer) and got.refused
    assert got.text.startswith(UNINDEXED)
    assert model.calls == []


async def test_the_haiku_planner_returns_its_structured_plan() -> None:
    plan = _plan(("alphamab", "boxed warning"), ("betanib", "boxed warning"))
    prompts: list[str] = []

    def output(prompt: str) -> QueryPlan:
        prompts.append(prompt)
        return plan

    planner = HaikuPlanner(scripted_agent(output))
    got = await planner.plan("Compare Alphamab and Betanib.", TWO.labels)
    assert got == plan
    assert prompts == [planner_prompt("Compare Alphamab and Betanib.", TWO.labels)]
    assert "alphamab: Alphamab (alphazumab)" in prompts[0]


PLANNING_CATEGORIES = {
    Category.MULTI_DRUG,
    Category.CLASS_NAME,
    Category.SECTION_SPECIFIC,
    Category.POPULATION,
    Category.UNDERSPECIFIED,
    Category.MISSPELLED,
    Category.REWRITE_TRAP,
    Category.EXACT_TERM,
}


def test_the_original_cases_never_reach_the_planner() -> None:
    """Questions about one label cost what they did before: one search, no planner."""
    original = [
        c
        for c in load_cases(HANDWRITTEN).cases
        if c.metadata is not None and c.metadata.category not in PLANNING_CATEGORIES
    ]
    assert len(original) == 16
    for case in original:
        q = case.inputs
        analysis = REAL.analyze(q.text, drug=q.drug, indication=q.indication)
        assert not REAL.needs_plan(analysis), case.name
        assert len(fan_out(analysis, REAL.brand)) == 1, case.name


def test_exact_term_cases_are_one_search_on_their_label() -> None:
    """Keyword cases test BM25 inside one label, so nothing may ask back or plan.

    Indication clarifications need the index's section 1 titles, so they're checked
    when the evals run against the real index, not here.
    """
    cases = [
        c
        for c in load_cases(HANDWRITTEN).cases
        if c.metadata is not None and c.metadata.category is Category.EXACT_TERM
    ]
    assert len(cases) == 10
    for case in cases:
        assert case.metadata is not None and case.metadata.expect is not None
        q = case.inputs
        analysis = REAL.analyze(q.text, drug=q.drug, indication=q.indication)
        assert analysis.clarification is None, case.name
        assert not REAL.needs_plan(analysis), case.name
        assert list(analysis.slugs) == case.metadata.expect.slugs, case.name


def test_multi_drug_and_class_cases_search_each_drug() -> None:
    for case in load_cases(HANDWRITTEN).cases:
        meta = case.metadata
        if meta is None or meta.category not in {
            Category.MULTI_DRUG,
            Category.CLASS_NAME,
            Category.REWRITE_TRAP,
        }:
            continue
        assert meta.expect is not None
        q = case.inputs
        analysis = REAL.analyze(q.text, drug=q.drug, indication=q.indication)
        assert REAL.needs_plan(analysis), case.name
        searched = {s for search in fan_out(analysis, REAL.brand) for s in search.slugs}
        assert set(meta.expect.slugs) <= searched, case.name
