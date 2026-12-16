"""Drug classes from ``aliases.toml``: "SGLT2 inhibitors" means Jardiance and Farxiga."""

from __future__ import annotations

import re
import tomllib
from importlib import resources
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

ALIASES_FILE = Path(str(resources.files("drug_rag.plan").joinpath("aliases.toml")))


class DrugClass(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    terms: tuple[str, ...] = Field(min_length=1)
    slugs: tuple[str, ...] = Field(min_length=1)

    def pattern(self) -> re.Pattern[str]:
        terms = "|".join(
            re.escape(t) for t in sorted(self.terms, key=len, reverse=True)
        )
        return re.compile(rf"(?<![\w-])(?:{terms})s?(?![\w-])", re.IGNORECASE)


class Aliases(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    classes: tuple[DrugClass, ...] = Field(default=(), alias="class")

    def named(self, text: str) -> list[DrugClass]:
        """The classes the text names, in file order."""
        return [c for c in self.classes if c.pattern().search(text)]


def load_aliases(path: Path = ALIASES_FILE) -> Aliases:
    with path.open("rb") as fh:
        return Aliases.model_validate(tomllib.load(fh))
