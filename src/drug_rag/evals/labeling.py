"""Sampling answers for hand labels, and labeling them at the keyboard.

``sample_labels`` answers eval questions in an order that takes one question of
each kind in turn (boxed warning, indications, dosing, cautions, two drugs), so the
labels aren't all indications questions just because those come first in the
files. Refused answers are skipped: the judge never sees a refusal, so a label on
one calibrates nothing.

``label_answers`` walks the answers still unlabeled, shows the cited passages
first and then the answer one sentence per line, flags numbers and drugs in the
answer that no passage has, and saves after every answer, so quitting at any point
loses nothing and the next run carries on where this one stopped.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import chain, zip_longest
from pathlib import Path

from pydantic_evals import Case

from drug_rag.answer.answer import Answer, Answered
from drug_rag.evals.answers import AnswerCaseMeta
from drug_rag.evals.faithfulness import (
    MIN_EACH_VERDICT,
    MIN_LABELS,
    Kind,
    LabeledAnswer,
    kind_of,
    load_labels,
    save_labels,
    to_label,
)
from drug_rag.index.drugs import DrugMatcher
from drug_rag.index.search import Question

type AnswerCase = Case[Question, Answer, AnswerCaseMeta]
type AnswerFn = Callable[[Question], Awaitable[Answered]]
type Ask = Callable[[str], str]
type Say = Callable[[str], None]


def _kind(case: AnswerCase) -> Kind:
    return kind_of(case.metadata.expect if case.metadata is not None else None)


def balanced_order(cases: list[AnswerCase], *, seed: int) -> list[AnswerCase]:
    """Every case once: one of each kind in turn, shuffled within a kind by ``seed``."""
    rng = random.Random(seed)
    by_kind: dict[Kind, list[AnswerCase]] = {}
    for case in cases:
        by_kind.setdefault(_kind(case), []).append(case)
    groups = [by_kind[kind] for kind in Kind if kind in by_kind]
    for group in groups:
        rng.shuffle(group)
    return [c for c in chain.from_iterable(zip_longest(*groups)) if c is not None]


@dataclass
class Sample:
    labels: list[LabeledAnswer] = field(default_factory=list)
    refused: Counter[Kind] = field(default_factory=Counter)


async def sample_labels(
    cases: list[AnswerCase], answer: AnswerFn, *, n: int, seed: int
) -> Sample:
    """Answer cases in balanced order until ``n`` answers aren't refusals."""
    sample = Sample()
    for case in balanced_order(cases, seed=seed):
        answered = await answer(case.inputs)
        if answered.answer.refused:
            sample.refused[_kind(case)] += 1
            continue
        sample.labels.append(to_label(answered, case))
        if len(sample.labels) == n:
            break
    return sample


_CITATION_MARK = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'])")


def sentences(text: str) -> list[str]:
    """The answer one sentence or list item per entry."""
    lines = (line.strip() for line in text.splitlines())
    return [s for line in lines if line for s in _SENTENCE_END.split(line)]


def _numbers(text: str) -> list[str]:
    found = (m.replace(",", "") for m in _NUMBER.findall(_CITATION_MARK.sub("", text)))
    return list(dict.fromkeys(n.rstrip(".") for n in found))


def unsupported_numbers(answer: str, passages: dict[str, str]) -> list[str]:
    """Numbers in the answer, in order, that appear in none of the passages."""
    have = set(_numbers("\n".join(passages.values())))
    return [n for n in _numbers(answer) if n not in have]


def unsupported_drugs(
    answer: str, passages: dict[str, str], matcher: DrugMatcher
) -> list[str]:
    """Drugs the answer names that none of the passages name."""
    have = matcher.mentioned("\n".join(passages.values()))
    return sorted(matcher.mentioned(answer) - have)


@dataclass(frozen=True)
class Tally:
    faithful: int
    unfaithful: int
    unlabeled: int
    unfaithful_by_kind: dict[Kind, tuple[int, int]]

    @classmethod
    def of(cls, labels: list[LabeledAnswer]) -> Tally:
        by_kind: dict[Kind, tuple[int, int]] = {}
        for item in labels:
            total, bad = by_kind.get(item.kind, (0, 0))
            by_kind[item.kind] = (total + 1, bad + (item.faithful is False))
        return cls(
            faithful=sum(item.faithful is True for item in labels),
            unfaithful=sum(item.faithful is False for item in labels),
            unlabeled=sum(item.faithful is None for item in labels),
            unfaithful_by_kind=by_kind,
        )

    @property
    def labeled(self) -> int:
        return self.faithful + self.unfaithful

    def warnings(self) -> list[str]:
        """What still keeps these labels from calibrating a gate."""
        out = []
        if self.labeled < MIN_LABELS:
            out.append(f"{self.labeled} labeled; calibrate needs {MIN_LABELS}.")
        for count, verdict in (
            (self.faithful, "faithful"),
            (self.unfaithful, "unfaithful"),
        ):
            if count < MIN_EACH_VERDICT:
                out.append(
                    f"{count} {verdict}; the gate needs at least {MIN_EACH_VERDICT}, "
                    "or a judge that always says the same thing would pass."
                )
        return out

    def summary(self) -> str:
        kinds = ", ".join(
            f"{kind} {total} ({bad} unfaithful)"
            for kind, (total, bad) in sorted(self.unfaithful_by_kind.items())
        )
        lines = [
            f"{self.faithful} faithful, {self.unfaithful} unfaithful, "
            f"{self.unlabeled} still to label.",
            f"By kind: {kinds}." if kinds else "No answers.",
            *self.warnings(),
        ]
        return "\n".join(lines)


def render(
    item: LabeledAnswer, position: int, total: int, matcher: DrugMatcher | None
) -> str:
    """One answer for a person to label: passages first, then the answer by sentence."""
    lines = [f"\n=== {position} of {total} | {item.kind} | {item.case} ==="]
    lines.append(f"Question: {item.question}\n\nPassages:")
    for n, (chunk_id, text) in enumerate(item.passages.items(), start=1):
        lines.append(f"[{n}] {chunk_id}\n{text}\n")
    lines.append("Answer:")
    lines += [f"{n:>3}. {s}" for n, s in enumerate(sentences(item.answer), start=1)]
    numbers = unsupported_numbers(item.answer, item.passages)
    if numbers:
        lines.append(f"\n!! Numbers in no passage: {', '.join(numbers)}")
    drugs = unsupported_drugs(item.answer, item.passages, matcher) if matcher else []
    if drugs:
        lines.append(f"!! Drugs no passage names: {', '.join(drugs)}")
    if item.faithful is not None or item.note is not None:
        lines.append(f"\nNow: faithful={item.faithful}, note={item.note!r}")
    return "\n".join(lines)


class Key(StrEnum):
    FAITHFUL = "t"
    UNFAITHFUL = "f"
    NOTE = "n"
    SKIP = "s"
    DROP = "d"
    QUIT = "q"


KEYS = "t faithful | f unfaithful | n note | s skip | d drop from the file | q quit"
PROMPT = "[t/f/n/s/d/q] > "


def _with_note(item: LabeledAnswer, ask: Ask, prompt: str) -> LabeledAnswer:
    return item.model_copy(update={"note": ask(prompt).strip() or item.note})


def _decide(item: LabeledAnswer, ask: Ask, say: Say) -> tuple[Key, LabeledAnswer]:
    """Ask for keys until one moves on; ``n`` sets the note and asks again."""
    while True:
        try:
            key = Key(ask(PROMPT).strip().lower())
        except ValueError:
            say(KEYS)
            continue
        if key is Key.NOTE:
            item = _with_note(item, ask, "note: ")
            continue
        if key is Key.FAITHFUL:
            return key, item.model_copy(update={"faithful": True})
        if key is Key.UNFAITHFUL:
            if item.note is None:
                item = _with_note(item, ask, "which claim isn't supported? ")
            return key, item.model_copy(update={"faithful": False})
        return key, item


def label_answers(
    path: Path,
    ask: Ask,
    say: Say,
    *,
    matcher: DrugMatcher | None = None,
    revisits_labeled: bool = False,
) -> Tally:
    """Label the answers in ``path`` one by one, saving after each. Returns the tally."""
    labels = load_labels(path)
    say(Tally.of(labels).summary())
    say(KEYS)
    i = 0
    while i < len(labels):
        item = labels[i]
        if item.faithful is not None and not revisits_labeled:
            i += 1
            continue
        say(render(item, i + 1, len(labels), matcher))
        try:
            key, item = _decide(item, ask, say)
        except (EOFError, KeyboardInterrupt):
            key = Key.QUIT
        if key is Key.DROP:
            del labels[i]
        else:
            labels[i] = item
            i += 1
        save_labels(labels, path)
        if key is Key.QUIT:
            break
    tally = Tally.of(labels)
    say(tally.summary())
    return tally
