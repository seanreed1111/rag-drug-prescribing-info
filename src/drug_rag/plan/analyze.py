"""Reads a question before it is searched: which drugs, which sections, or ask first.

Everything here is deterministic and costs no API call:

- Drugs: brands, generics and ingredients (``DrugMatcher``), drug classes from
  ``aliases.toml``, and strict spelling fixes. A family name like semaglutide is
  narrowed to the brands the question also names.
- Sections: words like "pregnancy" or "storage" limit the search to the sections
  that hold those answers (see ``lexicon``).
- Clarification: a dose question that fits more than one label or indication, and
  a question that names no drug at all, get a question back instead of an answer,
  because a guessed dose is the worst mistake this app can make.

A rewrite may resolve what the user said, never add to it: the search text only
ever gains a corrected drug name or the indication the user picked.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace

from drug_rag.index.drugs import DrugMatcher, sorted_slugs
from drug_rag.index.store import OutlineEntry, SectionFilter
from drug_rag.plan.aliases import Aliases
from drug_rag.plan.clarify import Clarification, ClarifyOption
from drug_rag.plan.lexicon import (
    DOSE,
    POPULATIONS,
    REFERENCE,
    Population,
    hints,
    is_first_person,
)
from drug_rag.plan.spelling import Speller
from drug_rag.sources.catalog import Catalog

type Outline = Callable[[str], list[OutlineEntry]]

_WORD = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*")

# Words a drug question can be made of without naming a drug. A question built
# only from these and lexicon words names no drug, so it is asked back; any other
# word may be a drug that isn't indexed, which the search and the answer refuse.
_QUESTION_WORDS = frozenset(
    """
    a about after an and any are as at be been before being by can could day days
    did do does during each for from get given go had has have how if in into is
    it its just less like long more most much never no not now of off often on
    once one or other per should so some take taken takes taking than that the
    their them then there these they this those time times to twice up use used
    uses using usual usually was way week weekly were what when where which while
    who whom why will with without would daily maximum max minimum min recommended
    recommend starting start initial highest lowest normal standard typical safe
    safely safety okay ok common serious drug drugs medicine medicines medication
    medications label labels say says said patients patient people person adults
    adult someone anyone give giving combine combined together food alcohol
    """.split()
)

# Words in indication titles too general to tell one indication from another.
_TITLE_FILLER = frozenset(
    """
    treatment reduction risk patients adults adult pediatric prophylaxis following
    systemic other chronic disease diseases therapy adjunct adjunctive important
    severe moderate years older associated recurrent recurrence usage indications
    combination monotherapy improve improvement control setting first second line
    """.split()
)

_ABBREVIATIONS = {
    "afib": "atrial fibrillation",
    "a-fib": "atrial fibrillation",
    "af": "atrial fibrillation",
    "nvaf": "nonvalvular atrial fibrillation",
    "dvt": "deep vein thrombosis",
    "vte": "venous thromboembolism",
    "pe": "pulmonary embolism",
    "hf": "heart failure",
    "ckd": "chronic kidney disease",
    "t2d": "type 2 diabetes",
    "t2dm": "type 2 diabetes",
    "ra": "rheumatoid arthritis",
    "uc": "ulcerative colitis",
}

_MAX_OPTIONS = 6


@dataclass(frozen=True)
class Analysis:
    """What the analyzer made of one question."""

    slugs: tuple[str, ...]
    """Labels to search; empty searches every label."""
    search_text: str
    """What to embed and rerank against: the question, with any corrected drug name
    and the indication the user picked."""
    searched_for: tuple[str, ...] = ()
    """Drug names the question was corrected to, shown in the response."""
    classes: tuple[str, ...] = ()
    """Drug classes the question names, from aliases.toml."""
    sections: SectionFilter | None = None
    populations: tuple[Population, ...] = ()
    asks_dose: bool = False
    clarification: Clarification | None = None


def _words(text: str) -> list[str]:
    return [str(w) for w in _WORD.findall(text.lower())]


def _expanded(text: str) -> set[str]:
    words = _words(text)
    out = set(words)
    for word in words:
        out.update(_ABBREVIATIONS.get(word, "").split())
    return out


def _names_one(text: str, titles: list[str]) -> bool:
    """The question uses a distinctive word of one of the indication titles."""
    words = _expanded(text)
    for title in titles:
        distinctive = {
            w for w in _words(title) if len(w) >= 4 and w not in _TITLE_FILLER
        }
        if distinctive & words:
            return True
    return False


def _only_question_words(text: str) -> bool:
    for word in _words(text):
        if word in _QUESTION_WORDS or REFERENCE.fullmatch(word):
            continue
        if DOSE.fullmatch(word) or any(p.fullmatch(word) for p in POPULATIONS.values()):
            continue
        if word.isdigit():
            continue
        return False
    return True


class Analyzer:
    """Turns a question into an ``Analysis``. ``skips_planning`` keeps only the drug filter."""

    def __init__(
        self,
        catalog: Catalog,
        aliases: Aliases,
        *,
        outline: Outline | None = None,
        skips_planning: bool = False,
    ) -> None:
        self._catalog = catalog
        self._drugs = DrugMatcher(catalog)
        self._aliases = aliases
        self._speller = Speller(catalog)
        self._outline = outline
        self._skips_planning = skips_planning
        self._brand = {label.slug: label.brand for label in catalog.labels}
        self._generic = {label.slug: label.generic for label in catalog.labels}

    @property
    def drugs(self) -> DrugMatcher:
        return self._drugs

    @property
    def catalog(self) -> Catalog:
        return self._catalog

    def brand(self, slug: str) -> str:
        return self._brand[slug]

    def needs_plan(self, analysis: Analysis) -> bool:
        """Whether the planner may help: several labels (named or from a class) or none.

        A question about one label never needs it, so it costs what it did before.
        """
        if self._skips_planning or analysis.clarification is not None:
            return False
        return len(analysis.slugs) != 1

    def analyze(
        self, text: str, *, drug: str | None, indication: str | None
    ) -> Analysis:
        if self._skips_planning:
            search_text = f"{text} ({indication})" if indication is not None else text
            slugs = (
                self._drugs.named(drug)
                if drug is not None
                else self._drugs.mentioned(text)
            )
            return Analysis(slugs=tuple(sorted_slugs(slugs)), search_text=search_text)

        fixes = {} if drug is not None else self._fixes(text)
        corrected = text
        for wrong, right in fixes.items():
            corrected = re.sub(
                rf"(?<![\w-]){re.escape(wrong)}(?![\w-])", right, corrected
            )
        classes = [] if drug is not None else self._aliases.named(text)
        if drug is not None:
            families = [self._drugs.named(drug)]
        else:
            families = self._drugs.matches(corrected)
        slugs, unresolved = self._resolve(families)
        for drug_class in classes:
            slugs |= set(drug_class.slugs)
        found = hints(text)
        sections = (
            SectionFilter(found.sections)
            if slugs and found.sections is not None
            else None
        )
        analysis = Analysis(
            slugs=tuple(sorted_slugs(slugs)),
            search_text=(
                f"{corrected} ({indication})" if indication is not None else corrected
            ),
            searched_for=tuple(dict.fromkeys(fixes.values())),
            classes=tuple(c.name for c in classes),
            sections=sections,
            populations=found.populations,
            asks_dose=found.asks_dose,
        )
        clarification = (
            None
            if is_first_person(text)
            else self._clarification(analysis, unresolved, text, indication)
        )
        return replace(analysis, clarification=clarification)

    def _fixes(self, text: str) -> dict[str, str]:
        known = self._drugs.mentioned
        return {
            wrong: right
            for wrong, right in self._speller.corrections(text).items()
            if not known(wrong)
        }

    @staticmethod
    def _resolve(
        families: list[frozenset[str]],
    ) -> tuple[set[str], list[frozenset[str]]]:
        """Labels named, narrowing each family name to brands the text also names.

        Returns the labels and the family names left with more than one label.
        """
        single = {next(iter(f)) for f in families if len(f) == 1}
        slugs: set[str] = set(single)
        unresolved = []
        for family in families:
            if len(family) == 1:
                continue
            named = family & single
            if named:
                slugs |= named
            else:
                slugs |= family
                unresolved.append(family)
        return slugs, unresolved

    def _clarification(
        self,
        analysis: Analysis,
        unresolved: list[frozenset[str]],
        text: str,
        indication: str | None,
    ) -> Clarification | None:
        if not analysis.slugs and not analysis.classes:
            if _only_question_words(text):
                return Clarification(question="Which drug is your question about?")
            return None
        if not analysis.asks_dose:
            return None
        if len(unresolved) == 1 and len(analysis.slugs) == len(unresolved[0]):
            family = sorted(unresolved[0], key=lambda s: self._brand[s])
            generic = self._generic[family[0]]
            return Clarification(
                question=(
                    f"Which {generic} product do you mean? "
                    "Each label gives its own dose."
                ),
                options=[
                    ClarifyOption(label=self._brand[s], drug=self._brand[s])
                    for s in family
                ],
            )
        if len(analysis.slugs) != 1 or indication is not None or self._outline is None:
            return None
        slug = analysis.slugs[0]
        titles = [
            e.section_title
            for e in self._outline(slug)
            if e.section_number.startswith("1.")
            and e.section_number.count(".") == 1
            and "limitation" not in e.section_title.lower()
        ]
        if len(titles) < 2 or _names_one(text, titles):
            return None
        brand = self._brand[slug]
        return Clarification(
            question=(
                f"Which use of {brand} do you mean? The dose depends on what it's for."
            ),
            options=[
                ClarifyOption(label=t, drug=brand, indication=t)
                for t in titles[:_MAX_OPTIONS]
            ],
        )
