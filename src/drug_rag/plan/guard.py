"""Checks a planner's plan before it runs. A plan may narrow a search, never add to it.

A plan passes only when:

- every label it searches is one the analyzer found (named, pinned, or a member of a
  class the question names), and every one of those labels has a sub-query;
- every word of a facet is in the question, or is the searched drug's own name, or
  is a small connecting word, so no number, dose, drug or condition can come from
  the model;
- every patient group the question mentions stays in every facet, and none is added;
- a question with a negation ("not", "without", "avoid", "contraindicated") keeps one
  in every facet;
- drugs it calls unindexed are named in the question and really aren't indexed.

A plan that fails is not repaired: the search falls back to one search per labeled
drug with the question's own words. Problems name a rule and a slug or patient
group, never the question's words, so they are safe to log.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from drug_rag.index.drugs import DrugMatcher
from drug_rag.plan.analyze import Analysis
from drug_rag.plan.lexicon import POPULATIONS
from drug_rag.plan.planner import MAX_SUB_QUERIES, QueryPlan
from drug_rag.sources.catalog import LabelSpec

MAX_FACET_WORDS = 15

_WORD = re.compile(r"[a-z0-9]+(?:[-'/][a-z0-9]+)*")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_SECTION = re.compile(r"\d{1,2}(?:\.\d{1,2})?")
NEGATION = re.compile(
    r"(?<![\w-])(?:not|no|never|without|avoid\w*|contraindicat\w*|cannot|can't|"
    r"don't|doesn't|shouldn't|isn't|aren't|unsafe)(?![\w-])",
    re.IGNORECASE,
)

# Words a facet may add to the question's own: they connect, they don't inform.
_CONNECTING = frozenset(
    "a an the of for in on and or to with by about from as at its label labels "
    "section sections use".split()
)


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _words(text: str) -> list[str]:
    return [str(w) for w in _WORD.findall(text.lower())]


def check_plan(
    plan: QueryPlan,
    *,
    question: str,
    analysis: Analysis,
    labels: Mapping[str, LabelSpec],
    drugs: DrugMatcher,
) -> list[str]:
    """What the plan breaks; empty when it may run."""
    asked = question + "\n" + analysis.search_text
    asked_words = {_stem(w) for w in _words(asked)}
    asked_numbers = set(_NUMBER.findall(asked))
    asked_populations = {
        p for p, pattern in POPULATIONS.items() if pattern.search(asked)
    }
    negated = NEGATION.search(asked) is not None
    problems: list[str] = []

    for name in plan.unindexed_drugs:
        if not {_stem(w) for w in _words(name)} <= asked_words:
            problems.append("calls a drug unindexed that the question doesn't name")
        elif drugs.mentioned(name):
            problems.append("calls an indexed drug unindexed")

    allowed = set(analysis.slugs)
    planned = {s.drug for s in plan.sub_queries if s.drug is not None}
    for sub in plan.sub_queries:
        if allowed and sub.drug is None:
            problems.append("searches every label though the question names some")
        elif sub.drug is not None and sub.drug not in allowed:
            problems.append(
                f"adds a drug: {sub.drug}" if sub.drug in labels else "adds a drug"
            )
    if len(allowed) <= MAX_SUB_QUERIES:
        problems.extend(f"leaves out {slug}" for slug in sorted(allowed - planned))

    for sub in plan.sub_queries:
        if any(not _SECTION.fullmatch(s) for s in sub.sections):
            problems.append("names a section that isn't a section number")
        words = _words(sub.facet)
        if not words:
            problems.append("has an empty facet")
            continue
        if len(words) > MAX_FACET_WORDS:
            problems.append(f"has a facet over {MAX_FACET_WORDS} words")
        own_name: set[str] = set()
        if sub.drug is not None and sub.drug in labels:
            label = labels[sub.drug]
            own_name = {_stem(w) for w in _words(f"{label.brand} {label.generic}")}
        if set(_NUMBER.findall(sub.facet)) - asked_numbers:
            problems.append("adds a number")
        extra = {
            w
            for w in words
            if _stem(w) not in asked_words
            and _stem(w) not in own_name
            and w not in _CONNECTING
        }
        if extra:
            problems.append("adds words the question doesn't have")
        for population, pattern in POPULATIONS.items():
            found = pattern.search(sub.facet) is not None
            if found and population not in asked_populations:
                problems.append(f"adds patient group: {population}")
            elif not found and population in asked_populations:
                problems.append(f"drops patient group: {population}")
        if negated and NEGATION.search(sub.facet) is None:
            problems.append("drops a negation")

    return list(dict.fromkeys(problems))
