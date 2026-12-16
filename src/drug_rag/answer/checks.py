"""Checks a cited answer against the passages it cites before it is returned.

Every sentence must cite a passage. Every number in a sentence must appear in the
passages it cites (quote or section title), and every drug it names must be named
there or be the cited label's own drug. When a boxed warning was retrieved for a drug
the answer cites (the section or its Highlights excerpt), the answer must cite it.
When the question is about several drugs, the answer must cite each drug that was
found. The answerer retries once with the problems spelled out, then refuses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from drug_rag.parse.spl import BOXED_WARNING

if TYPE_CHECKING:  # answer.py imports this module
    from drug_rag.answer.answer import Answer, CitedSentence
    from drug_rag.index.drugs import DrugMatcher
    from drug_rag.index.search import RetrievedChunk

_CITATION_MARK = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_SHOWN = 160


class ProblemKind(StrEnum):
    NO_CITATION = "no_citation"
    NUMBER = "number"
    DRUG = "drug"
    BOXED_WARNING = "boxed_warning"
    DRUG_NOT_COVERED = "drug_not_covered"


@dataclass(frozen=True)
class Problem:
    kind: ProblemKind
    detail: str = ""
    sentence: int | None = None
    """Index into ``Answer.sentences``; None for a problem with the whole answer."""


def numbers(text: str) -> list[str]:
    """Numbers in the text, in order, without thousands separators or citation marks."""
    found = (m.replace(",", "") for m in _NUMBER.findall(_CITATION_MARK.sub("", text)))
    return list(dict.fromkeys(n.rstrip(".") for n in found))


def unsupported_numbers(answer: str, passages: dict[str, str]) -> list[str]:
    """Numbers in the answer, in order, that appear in none of the passages."""
    have = set(numbers("\n".join(passages.values())))
    return [n for n in numbers(answer) if n not in have]


def unsupported_drugs(
    answer: str, passages: dict[str, str], matcher: DrugMatcher
) -> list[str]:
    """Drugs the answer names that none of the passages name."""
    have = matcher.mentioned("\n".join(passages.values()))
    return sorted(matcher.mentioned(answer) - have)


def _support(sentence: CitedSentence) -> str:
    return "\n".join(f"{c.section}\n{c.quote}" for c in sentence.citations)


def _sentence_problems(
    i: int, sentence: CitedSentence, drugs: DrugMatcher
) -> list[Problem]:
    if not sentence.citations:
        return [Problem(ProblemKind.NO_CITATION, sentence=i)]
    support = _support(sentence)
    have = set(numbers(support))
    problems = [
        Problem(ProblemKind.NUMBER, n, sentence=i)
        for n in numbers(sentence.text)
        if n not in have
    ]
    allowed = drugs.mentioned(support) | {c.slug for c in sentence.citations}
    problems += [
        Problem(ProblemKind.DRUG, slug, sentence=i)
        for slug in sorted(drugs.mentioned(sentence.text) - allowed)
    ]
    return problems


def _boxed_warning_problems(
    answer: Answer, hits: list[RetrievedChunk]
) -> list[Problem]:
    """Boxed warnings retrieved for a cited drug that no citation covers.

    A chunk of the boxed warning section or its Highlights excerpt both count.
    """
    cited_slugs = {c.slug for c in answer.citations}
    covered = {c.slug for c in answer.citations if c.loinc_code == BOXED_WARNING}
    missing: dict[str, str] = {}
    for hit in hits:
        m = hit.metadata
        if m.loinc_code == BOXED_WARNING and m.slug in cited_slugs - covered:
            missing.setdefault(m.slug, m.brand)
    return [Problem(ProblemKind.BOXED_WARNING, brand) for brand in missing.values()]


def _coverage_problems(
    answer: Answer, hits: list[RetrievedChunk], must_cite: list[str]
) -> list[Problem]:
    """Drugs of a multi-drug question that were found but that no citation covers."""
    cited = {c.slug for c in answer.citations}
    brands = {h.metadata.slug: h.metadata.brand for h in hits}
    return [
        Problem(ProblemKind.DRUG_NOT_COVERED, brands.get(slug, slug))
        for slug in must_cite
        if slug not in cited
    ]


def check_answer(
    answer: Answer,
    hits: list[RetrievedChunk],
    drugs: DrugMatcher,
    *,
    must_cite: list[str] | None = None,
) -> list[Problem]:
    """Every problem with the answer; empty when it passes. A refusal always passes."""
    if answer.refused:
        return []
    problems = [
        p
        for i, sentence in enumerate(answer.sentences)
        for p in _sentence_problems(i, sentence, drugs)
    ]
    return (
        problems
        + _boxed_warning_problems(answer, hits)
        + _coverage_problems(answer, hits, must_cite or [])
    )


def _quoted(text: str) -> str:
    return f'"{text if len(text) <= _SHOWN else text[: _SHOWN - 3] + "..."}"'


def describe(problem: Problem, answer: Answer) -> str:
    """One line on the problem, for the retry request."""
    if problem.kind is ProblemKind.DRUG_NOT_COVERED:
        return (
            f"The question asks about {problem.detail} and its label passages were "
            "found, but the answer cites none of them. Answer for it too, with citations."
        )
    if problem.sentence is None:
        return (
            f"The {problem.detail} boxed warning is in the passages but wasn't cited. "
            "Mention it first and cite it."
        )
    which = f"The sentence {_quoted(answer.sentences[problem.sentence].text)}"
    match problem.kind:
        case ProblemKind.NO_CITATION:
            return f"{which} cites no passage."
        case ProblemKind.NUMBER:
            return f"{which} says {problem.detail}, which its cited passages don't."
        case _:
            return f"{which} names {problem.detail}, which its cited passages don't."


def feedback(problems: list[Problem], answer: Answer) -> str:
    """What to tell the model when its answer failed the checks."""
    lines = "\n".join(f"- {describe(p, answer)}" for p in problems)
    return (
        "Your last answer to this question failed these checks:\n"
        f"{lines}\n"
        "Answer again so that every sentence cites a passage that states it, with "
        "numbers and drug names written as the passage writes them. If the passages "
        "can't support an answer, refuse."
    )
