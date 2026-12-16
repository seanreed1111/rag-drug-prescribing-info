"""The searches one question turns into: one per labeled drug, or one for the question.

``fan_out`` is the plan without a model: one search per label when the question is
about two to six labels, each with the question's own words, so every drug gets its
own candidates. ``from_plan`` turns a guarded ``QueryPlan`` into searches. Either
way the original question still sets the final passage order and goes to the
answer model; a search text only steers which passages are found.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from drug_rag.index.store import SectionFilter
from drug_rag.plan.analyze import Analysis
from drug_rag.plan.planner import MAX_SUB_QUERIES, QueryPlan


@dataclass(frozen=True)
class Search:
    """One vector search and rerank: inside these labels and sections, for this text."""

    slugs: tuple[str, ...]
    """Labels to search; empty searches every label."""
    text: str
    sections: SectionFilter | None = None


def fan_out(analysis: Analysis, brand: Callable[[str], str]) -> list[Search]:
    if 1 < len(analysis.slugs) <= MAX_SUB_QUERIES:
        return [
            Search((slug,), f"{brand(slug)}: {analysis.search_text}", analysis.sections)
            for slug in analysis.slugs
        ]
    return [Search(analysis.slugs, analysis.search_text, analysis.sections)]


def from_plan(
    plan: QueryPlan, analysis: Analysis, brand: Callable[[str], str]
) -> list[Search]:
    searches: list[Search] = []
    for sub in plan.sub_queries:
        sections = (
            SectionFilter(tuple(sub.sections)) if sub.sections else analysis.sections
        )
        if sub.drug is None:
            searches.append(Search(analysis.slugs, sub.facet, sections))
        else:
            searches.append(
                Search((sub.drug,), f"{brand(sub.drug)}: {sub.facet}", sections)
            )
    return list(dict.fromkeys(searches))
