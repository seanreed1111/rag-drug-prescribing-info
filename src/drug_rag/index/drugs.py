"""Find which of the 50 drugs a question names, so retrieval can stay inside their labels.

A question about semaglutide should only see semaglutide labels, not tirzepatide's,
however close their text is. Brands, full generic names and each ingredient of a
combination ("sacubitril and valsartan") count, matched as whole words.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from drug_rag.sources.catalog import Catalog

_SPLIT = re.compile(r"\s*(?:,|/|\band\b|\+)\s*", re.IGNORECASE)
_MIN_INGREDIENT = 5


class UnknownDrugError(ValueError):
    """A question was limited to a drug that isn't one of the indexed labels."""


def _words(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE)


class DrugMatcher:
    def __init__(self, catalog: Catalog) -> None:
        names: dict[str, set[str]] = {}
        for label in catalog.labels:
            terms = {label.brand, label.generic}
            terms.update(
                part
                for part in _SPLIT.split(label.generic)
                if len(part) >= _MIN_INGREDIENT
            )
            for term in terms:
                names.setdefault(term.lower(), set()).add(label.slug)
        # Longest names first, so "insulin glargine" is tried before "insulin".
        self._patterns = [
            (_words(name), frozenset(slugs))
            for name, slugs in sorted(names.items(), key=lambda kv: -len(kv[0]))
        ]
        self._by_name = {name: frozenset(slugs) for name, slugs in names.items()}

    def matches(self, text: str) -> list[frozenset[str]]:
        """For each drug name the text uses, the labels that name covers."""
        return [slugs for pattern, slugs in self._patterns if pattern.search(text)]

    def mentioned(self, text: str) -> frozenset[str]:
        """Slugs of every indexed drug the text names, by brand, generic or ingredient."""
        found: set[str] = set()
        for slugs in self.matches(text):
            found |= slugs
        return frozenset(found)

    def named(self, drug: str) -> frozenset[str]:
        """Slugs for a brand or generic the user picked. Raises if none match."""
        slugs = self._by_name.get(drug.strip().lower())
        if slugs is None:
            raise UnknownDrugError(f"{drug!r} isn't one of the indexed drugs")
        return slugs


def sorted_slugs(slugs: Iterable[str]) -> list[str]:
    return sorted(set(slugs))
