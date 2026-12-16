"""Words that point at label sections and patient populations.

A hint narrows a search to the sections that usually hold the answer: a pregnancy
question to section 8, a storage question to section 16. Section numbers follow
the FDA's standard label layout, which every indexed label uses. A word that isn't
here gives no hint, and the search runs over the whole label as before. Boxed
warnings always stay in a filtered search.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


def _words(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-])(?:{pattern})(?![\w-])", re.IGNORECASE)


class Population(StrEnum):
    PREGNANCY = "pregnancy"
    LACTATION = "lactation"
    REPRODUCTIVE = "reproductive potential"
    PEDIATRIC = "pediatric"
    GERIATRIC = "geriatric"
    RENAL = "renal impairment"
    HEPATIC = "hepatic impairment"


POPULATIONS: dict[Population, re.Pattern[str]] = {
    Population.PREGNANCY: _words(r"pregnan\w*|expecting a baby"),
    Population.LACTATION: _words(r"breast-?feed\w*|breast ?milk|lactat\w*|nursing"),
    Population.REPRODUCTIVE: _words(
        r"females?|males?|contracepti\w*|fertility|infertility|reproductive"
    ),
    Population.PEDIATRIC: _words(
        r"pediatrics?|paediatric|child|children|kids?|adolescents?|teens?|teenagers?|infants?|neonates?"
    ),
    Population.GERIATRIC: _words(
        r"geriatrics?|elderly|older (?:adults|patients|people)|seniors?"
    ),
    Population.RENAL: _words(
        r"renal|kidneys?|dialysis|creatinine clearance|e?GFR|CrCl"
    ),
    Population.HEPATIC: _words(r"hepatic|liver|cirrhosis|Child-Pugh"),
}

_POPULATION_SECTIONS: dict[Population, tuple[str, ...]] = {
    Population.PREGNANCY: ("8",),
    Population.LACTATION: ("8",),
    Population.REPRODUCTIVE: ("8",),
    Population.PEDIATRIC: ("1", "2", "8"),
    Population.GERIATRIC: ("2", "8"),
    Population.RENAL: ("2", "8"),
    Population.HEPATIC: ("2", "8"),
}

DOSE = _words(
    r"doses?|dosage|dosing|dosed|how much|how many (?:mg|milligrams|units)|titrat\w*|mg"
)
BOXED = _words(r"boxed warnings?|black ?box(?: warnings?)?")

# Pattern, then the section-number prefixes it points at.
_SECTION_HINTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (_words(r"indicat\w*|approved (?:to|for)|used (?:to|for)|uses"), ("1",)),
    (DOSE, ("2",)),
    (_words(r"dosage forms?|strengths?|how (?:is it|it is) supplied"), ("3", "16")),
    (_words(r"contraindicat\w*"), ("4",)),
    (_words(r"warnings?(?: and precautions)?|precautions?"), ("5",)),
    (_words(r"side effects?"), ("5", "6")),
    (_words(r"adverse (?:reactions?|events?|effects?)"), ("6",)),
    (_words(r"interact\w*"), ("7",)),
    (_words(r"overdos\w*"), ("10",)),
    (_words(r"mechanism of action|how (?:does it|it) works?"), ("12",)),
    (_words(r"pharmacokinetics?|half-?life"), ("12",)),
    (_words(r"clinical (?:studies|trials?)"), ("14",)),
    (_words(r"stor(?:e|ed|ing|age)|refrigerat\w*|how supplied"), ("16",)),
)

FIRST_PERSON = _words(r"I|I'm|I've|I'd|me|my|myself|we|our|us")
REFERENCE = _words(r"it|its|this|that|they|them|these|those")


@dataclass(frozen=True)
class Hints:
    """What the question's own words say about where its answer is."""

    sections: tuple[str, ...] | None
    """Section-number prefixes to search; None searches the whole label. An empty
    tuple searches boxed warnings only."""
    populations: tuple[Population, ...]
    asks_dose: bool


def hints(text: str) -> Hints:
    prefixes: set[str] = set()
    boxed = bool(BOXED.search(text))
    rest = BOXED.sub(" ", text)  # "boxed warning" isn't a section 5 hint
    for pattern, sections in _SECTION_HINTS:
        if pattern.search(rest):
            prefixes.update(sections)
    populations = tuple(p for p, pattern in POPULATIONS.items() if pattern.search(text))
    for population in populations:
        prefixes.update(_POPULATION_SECTIONS[population])
    sections: tuple[str, ...] | None
    if prefixes:
        sections = tuple(sorted(prefixes, key=lambda p: [int(x) for x in p.split(".")]))
    elif boxed:
        sections = ()
    else:
        sections = None
    return Hints(
        sections=sections, populations=populations, asks_dose=bool(DOSE.search(text))
    )


def is_first_person(text: str) -> bool:
    return bool(FIRST_PERSON.search(text))
