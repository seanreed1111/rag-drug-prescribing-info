"""Strict spelling fixes for drug names: "Ozempik" means Ozempic, and nothing looser.

A word is fixed only when it is one edit (a letter added, dropped, changed, or two
neighbours swapped) from exactly one drug name of six letters or more. Anything
looser could turn an unindexed drug into an indexed one. The response shows what
was searched for, so the user sees the fix.
"""

from __future__ import annotations

import re

from drug_rag.sources.catalog import Catalog

_MIN_NAME = 6
_TOKEN = re.compile(r"[A-Za-z][A-Za-z-]{4,}")


def within_one_edit(a: str, b: str) -> bool:
    """True when ``a`` and ``b`` differ by at most one edit or one swap of neighbours."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diffs = [i for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y]
        if len(diffs) == 1:
            return True
        return (
            len(diffs) == 2
            and diffs[1] == diffs[0] + 1
            and a[diffs[0]] == b[diffs[1]]
            and a[diffs[1]] == b[diffs[0]]
        )
    short, long = sorted((a, b), key=len)
    i = next((i for i, (x, y) in enumerate(zip(short, long)) if x != y), len(short))
    return short[i:] == long[i + 1 :]


class Speller:
    """Maps a misspelled word to the one brand or generic it is one edit from."""

    def __init__(self, catalog: Catalog) -> None:
        names: dict[str, str] = {}
        for label in catalog.labels:
            for name in (label.brand, label.generic):
                if len(name) >= _MIN_NAME and name.isalpha():
                    names[name.lower()] = name
        self._names = names

    def corrections(self, text: str) -> dict[str, str]:
        """Each misspelled word in ``text`` and the name it stands for."""
        fixes: dict[str, str] = {}
        for match in _TOKEN.finditer(text):
            word = match.group()
            lower = word.lower()
            if lower in self._names:
                continue
            hits = [n for n in self._names if within_one_edit(lower, n)]
            if len(hits) == 1:
                fixes[word] = self._names[hits[0]]
        return fixes
