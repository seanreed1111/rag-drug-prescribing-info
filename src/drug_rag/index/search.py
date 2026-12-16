"""Retrieval: read the question, plan its searches, embed, search, then rerank.

``retrieve`` is the function the app, ``drug-rag ask`` and the evals all call, so the
evals measure the real retrieval path:

1. Analyze (``drug_rag.plan.analyze``): which labels and sections to search, or a
   clarification to send back instead of searching. Without an analyzer every label
   is searched.
2. Plan the searches (``drug_rag.plan.searches``). A question about one label is one
   search, exactly as before. Two to six labels get one search each, so every drug
   gets its own candidates. With a planner, those questions and questions naming no
   indexed drug go to the planner first; a plan that fails ``plan.guard`` is dropped
   and the per-drug searches run instead, and a question naming only drugs that
   aren't indexed returns no hits without searching.
3. Embed every search text in one call, then vector search for ``candidates``
   chunks per search, inside its labels and sections. A section filter that finds
   nothing is dropped and the search runs again.
4. Rerank each search's candidates against its own text.
5. A search is weak when it found nothing or its best rerank score is under
   ``min_rerank_score``. Every weak search is retried once, in one retry pass per
   request, with a changed strategy: ``retry_candidates`` candidates instead of
   ``candidates``, and its section filter dropped if it had one. The query vector
   is reused, so a retry costs one rerank and no embed. A search still weak after
   that is dropped, and its drug is listed in ``not_found``. When every search is
   dropped, nothing is returned and ``abstained`` says why.
6. With one search left, keep its top ``k``. With several, take the best of each in
   turn up to ``k`` (so every drug keeps a share), then rerank those against the
   question itself for the final order. Without a reranker, the closest chunks are
   kept by distance.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Literal

import logfire
import structlog
from pydantic_ai.exceptions import AgentRunError
from pydantic import BaseModel, ConfigDict, Field

from drug_rag.index.embed import Embedder
from drug_rag.index.rerank import Reranker
from drug_rag.index.store import SectionFilter, VectorStore
from drug_rag.parse.chunk import ChunkMetadata
from drug_rag.plan.analyze import Analysis, Analyzer
from drug_rag.plan.clarify import Clarification
from drug_rag.plan.guard import check_plan
from drug_rag.plan.planner import Planner
from drug_rag.plan.searches import Search, fan_out, from_plan
from drug_rag.tracing import question_attrs

log = structlog.get_logger(__name__)


class Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    drug: str | None = Field(
        default=None,
        description="Limit the search to this brand or generic, if the user picked one.",
    )
    indication: str | None = Field(
        default=None,
        description="What the drug is for, when the user picked one from a clarification.",
    )


class RetrievedChunk(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    text: str
    metadata: ChunkMetadata
    distance: float
    rerank_score: float | None = None


type RetrieveFn = Callable[[Question], Awaitable[RetrievalResult]]


class RetrievalResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    hits: list[RetrievedChunk]
    drug_filter: list[str] = Field(
        default_factory=list, description="Slugs the search was limited to, if any."
    )
    section_filter: list[str] | None = Field(
        default=None,
        description="Section-number prefixes the search was limited to; boxed warnings always pass.",
    )
    searched_for: list[str] = Field(
        default_factory=list, description="Drug names a misspelling was corrected to."
    )
    clarification: Clarification | None = Field(
        default=None,
        description="Asked instead of searching; hits is empty when this is set.",
    )
    search_texts: list[str] = Field(
        default_factory=list,
        description="What each search embedded and reranked against.",
    )
    planned: bool = Field(
        default=False, description="A planner's plan passed the guard and ran."
    )
    plan_problems: list[str] = Field(
        default_factory=list,
        description="Why a plan was rejected; the per-drug searches ran instead.",
    )
    unindexed: list[str] = Field(
        default_factory=list,
        description="Drugs the question names that aren't indexed. With no indexed drug named, nothing is searched.",
    )
    search_scores: list[float | None] = Field(
        default_factory=list,
        description="Each search's best rerank score on the first pass, before any retry; what the floor is calibrated on.",
    )
    retries: list[RetryRecord] = Field(
        default_factory=list,
        description="The retry ledger: each search retried and how it went.",
    )
    abstained: bool = Field(
        default=False,
        description="Every search was weak even after its retry, so nothing is returned.",
    )
    not_found: list[str] = Field(
        default_factory=list,
        description="Brands whose search was weak even after its retry; the answer says so for each.",
    )
    must_cite: list[str] = Field(
        default_factory=list,
        description="Slugs that each need a citation in the answer: the drugs of a multi-drug question that were found.",
    )


class RetryRecord(BaseModel):
    """One weak search and its retry, for the trace and the evals."""

    model_config = ConfigDict(frozen=True)

    slugs: list[str]
    reason: Literal["weak", "no passages"]
    first_score: float | None
    retry_score: float | None
    candidates: int
    dropped_section_filter: bool
    rescued: bool


@dataclass(frozen=True)
class _Run:
    hits: list[RetrievedChunk]
    sections: SectionFilter | None
    candidates: int

    @property
    def best(self) -> float | None:
        return max(
            (h.rerank_score for h in self.hits if h.rerank_score is not None),
            default=None,
        )

    def weak(self, floor: float) -> bool:
        return not self.hits or (self.best is not None and self.best < floor)


@dataclass(frozen=True)
class _Plan:
    searches: list[Search]
    planned: bool = False
    problems: tuple[str, ...] = ()
    unindexed: tuple[str, ...] = ()


async def _plan(
    question: Question,
    analysis: Analysis,
    analyzer: Analyzer | None,
    planner: Planner | None,
) -> _Plan:
    if analyzer is None:
        return _Plan([Search((), analysis.search_text)])
    searches = fan_out(analysis, analyzer.brand)
    if planner is None or not analyzer.needs_plan(analysis):
        return _Plan(searches)
    labels = analyzer.catalog.labels
    try:
        plan = await planner.plan(analysis.search_text, labels)
    except AgentRunError as error:
        log.warning("planner_failed", error=type(error).__name__)
        return _Plan(searches, problems=(f"planner failed: {type(error).__name__}",))
    problems = check_plan(
        plan,
        question=question.text,
        analysis=analysis,
        labels={label.slug: label for label in labels},
        drugs=analyzer.drugs,
    )
    if problems:
        log.warning("plan_rejected", problems=problems)
        return _Plan(searches, problems=tuple(problems))
    return _Plan(
        from_plan(plan, analysis, analyzer.brand),
        planned=True,
        unindexed=tuple(plan.unindexed_drugs),
    )


async def _search(
    search: Search,
    vector: Sequence[float],
    store: VectorStore,
    reranker: Reranker | None,
    *,
    k: int,
    pool: int,
) -> _Run:
    slugs = list(search.slugs) or None
    sections = search.sections
    found = store.query(vector, k=pool, slugs=slugs, sections=sections)
    if not found and sections is not None:
        sections = None
        found = store.query(vector, k=pool, slugs=slugs)
    hits = [
        RetrievedChunk(id=h.id, text=h.text, metadata=h.metadata, distance=h.distance)
        for h in found
    ]
    if reranker is not None and hits:
        ranked = await reranker.rerank(search.text, [h.text for h in hits], top_n=k)
        hits = [
            hits[r.index].model_copy(update={"rerank_score": r.score}) for r in ranked
        ]
    return _Run(hits[:k], sections, len(found))


def _score(hit: RetrievedChunk) -> float:
    return hit.rerank_score if hit.rerank_score is not None else -hit.distance


def merge_with_quota(
    pools: Sequence[Sequence[RetrievedChunk]], k: int
) -> list[RetrievedChunk]:
    """Up to ``k`` hits: each pool's best in turn, then the best of what's left."""
    picked: list[RetrievedChunk] = []
    seen: set[str] = set()
    positions = [0] * len(pools)
    quota = max(1, k // max(1, len(pools)))
    for _ in range(quota):
        for i, pool in enumerate(pools):
            while positions[i] < len(pool) and pool[positions[i]].id in seen:
                positions[i] += 1
            if positions[i] < len(pool) and len(picked) < k:
                hit = pool[positions[i]]
                picked.append(hit)
                seen.add(hit.id)
                positions[i] += 1
    rest = sorted(
        (h for pool in pools for h in pool if h.id not in seen),
        key=_score,
        reverse=True,
    )
    for hit in rest:
        if len(picked) >= k:
            break
        if hit.id not in seen:
            picked.append(hit)
            seen.add(hit.id)
    return picked


async def _final_order(
    hits: list[RetrievedChunk], question: str, reranker: Reranker | None
) -> list[RetrievedChunk]:
    if reranker is None or len(hits) < 2:
        return sorted(hits, key=lambda h: h.distance)
    ranked = await reranker.rerank(question, [h.text for h in hits], top_n=len(hits))
    return [hits[r.index].model_copy(update={"rerank_score": r.score}) for r in ranked]


def _section_filter(runs: Sequence[_Run]) -> list[str] | None:
    if any(r.sections is None for r in runs):
        return None
    return sorted(
        {p for r in runs if r.sections is not None for p in r.sections.prefixes}
    )


async def retrieve(
    question: Question,
    embedder: Embedder,
    store: VectorStore,
    *,
    k: int = 5,
    analyzer: Analyzer | None = None,
    planner: Planner | None = None,
    reranker: Reranker | None = None,
    candidates: int = 30,
    min_rerank_score: float = 0.0,
    retry_candidates: int | None = None,
) -> RetrievalResult:
    """``retry_candidates=None`` turns the retry off; weak searches are still dropped."""
    with logfire.span("retrieve", k=k, **question_attrs(question.text)) as span:
        analysis = (
            analyzer.analyze(
                question.text, drug=question.drug, indication=question.indication
            )
            if analyzer is not None
            else Analysis(
                slugs=(),
                search_text=(
                    f"{question.text} ({question.indication})"
                    if question.indication is not None
                    else question.text
                ),
            )
        )
        slugs = list(analysis.slugs)
        if analysis.clarification is not None:
            span.set_attributes({"clarified": True, "drug_filter": slugs})
            return RetrievalResult(
                hits=[], drug_filter=slugs, clarification=analysis.clarification
            )
        plan = await _plan(question, analysis, analyzer, planner)
        texts = [s.text for s in plan.searches]
        common = {
            "drug_filter": slugs,
            "planned": plan.planned,
            "plan_problems": list(plan.problems),
            "unindexed_drugs": len(plan.unindexed),
            "searches": len(plan.searches),
        }
        if plan.unindexed and not slugs:
            span.set_attributes(common)
            return RetrievalResult(
                hits=[],
                drug_filter=slugs,
                planned=True,
                unindexed=list(plan.unindexed),
            )
        vectors = await embedder.embed_queries(texts)
        pool = max(k, candidates) if reranker is not None else k
        runs = await asyncio.gather(
            *(
                _search(search, vector, store, reranker, k=k, pool=pool)
                for search, vector in zip(plan.searches, vectors, strict=True)
            )
        )
        runs = list(runs)
        search_scores = [r.best for r in runs]
        retries: list[RetryRecord] = []
        weak = [i for i, r in enumerate(runs) if r.weak(min_rerank_score)]
        if weak and retry_candidates is not None:
            widened = max(k, retry_candidates)
            again = await asyncio.gather(
                *(
                    _search(
                        replace(plan.searches[i], sections=None),
                        vectors[i],
                        store,
                        reranker,
                        k=k,
                        pool=widened,
                    )
                    for i in weak
                )
            )
            for i, retried in zip(weak, again, strict=True):
                first = runs[i]
                retries.append(
                    RetryRecord(
                        slugs=list(plan.searches[i].slugs),
                        reason="weak" if first.hits else "no passages",
                        first_score=first.best,
                        retry_score=retried.best,
                        candidates=widened,
                        dropped_section_filter=first.sections is not None,
                        rescued=not retried.weak(min_rerank_score),
                    )
                )
                if retried.hits and (
                    first.best is None or (retried.best or 0.0) >= first.best
                ):
                    runs[i] = retried
        kept = [r for r in runs if not r.weak(min_rerank_score)]
        dropped = [i for i, r in enumerate(runs) if r.weak(min_rerank_score)]
        abstained = not kept and any(r.hits for r in runs)
        not_found = (
            [
                analyzer.brand(plan.searches[i].slugs[0])
                for i in dropped
                if len(plan.searches[i].slugs) == 1
            ]
            if kept and analyzer is not None
            else []
        )
        if not kept:
            hits = []
        elif len(kept) == 1:
            hits = kept[0].hits
        else:
            merged = merge_with_quota([r.hits for r in kept], k)
            hits = await _final_order(merged, analysis.search_text, reranker)
        must_cite = (
            sorted(
                {
                    plan.searches[i].slugs[0]
                    for i, r in enumerate(runs)
                    if not r.weak(min_rerank_score) and len(plan.searches[i].slugs) == 1
                }
            )
            if len(kept) > 1
            else []
        )
        section_filter = _section_filter(kept or runs)
        span.set_attributes(
            common
            | {
                "section_filter": section_filter or [],
                "section_filtered": section_filter is not None,
                "searched_for": list(analysis.searched_for),
                "drug_classes": list(analysis.classes),
                "candidates": sum(r.candidates for r in runs),
                "reranked": reranker is not None,
                "search_scores": [s for s in search_scores if s is not None],
                "retries": len(retries),
                "retry_reasons": [r.reason for r in retries],
                "retries_rescued": sum(r.rescued for r in retries),
                "abstained": abstained,
                "not_found": len(not_found),
                "chunk_ids": [h.id for h in hits],
            }
        )
    return RetrievalResult(
        hits=hits,
        drug_filter=slugs,
        section_filter=section_filter,
        searched_for=list(analysis.searched_for),
        search_texts=texts,
        planned=plan.planned,
        plan_problems=list(plan.problems),
        unindexed=list(plan.unindexed),
        search_scores=search_scores,
        retries=retries,
        abstained=abstained,
        not_found=not_found,
        must_cite=must_cite,
    )
