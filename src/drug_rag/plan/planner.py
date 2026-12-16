"""Splits a question about several drugs, a drug class or no drug into sub-questions.

Only questions the analyzer can't settle alone reach the planner: two or more labels,
a drug class, or no indexed drug at all. A question about one label takes the fast
path and costs exactly what it did before. The planner sees the question and the
list of indexed labels, and returns a ``QueryPlan`` in a fixed shape: per label, the
sections to search and a few words to search for. ``guard.check_plan`` checks every
plan before it runs, so the planner can narrow a search but can't add to it.

``HaikuPlanner`` is a pydantic-ai agent on claude-haiku-5-5. Tests use
``ScriptedPlanner`` from ``tests/fakes.py``, never a real model.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent
from pydantic_ai.models import Model

from drug_rag.sources.catalog import LabelSpec

MAX_SUB_QUERIES = 6


class SubQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drug: str | None = Field(
        description="The slug of one label from the list, or null to search every label."
    )
    sections: list[str] = Field(
        default_factory=list,
        description='Section numbers to search, like "8" or "2.3"; empty searches the whole label.',
    )
    facet: str = Field(
        description="What to look for in this label: at most 15 words, all taken from the question."
    )


class QueryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sub_queries: list[SubQuery] = Field(min_length=1, max_length=MAX_SUB_QUERIES)
    unindexed_drugs: list[str] = Field(
        default_factory=list,
        description="Drug names in the question that aren't in the label list, spelled as the question spells them.",
    )


PLANNER_INSTRUCTIONS = """\
You plan searches over FDA prescribing labels. You don't answer the question.

You get a question and the list of labels that can be searched, as `slug: Brand
(generic)`. Return one sub-query per label the question is about, in the question's
order, at most 6:
- drug: that label's slug. Use null only when the question names no label in the
  list, to search every label.
- sections: the label section numbers that hold the answer, if the question points
  at some (1 indications, 2 dosage, 4 contraindications, 5 warnings and
  precautions, 6 adverse reactions, 7 drug interactions, 8 specific populations,
  12 clinical pharmacology, 16 storage). Leave it empty when unsure.
- facet: what to look for in that label, in at most 15 words copied from the
  question. Keep every "not", "without" or "avoid" and every patient group the
  question mentions (pregnancy, children, kidney or liver problems, older adults).
  Never add a drug, number, dose or patient group the question doesn't have.

A drug class in the question means each label in the list that belongs to it.
List in unindexed_drugs every drug the question names that isn't in the list.
"""


def planner_prompt(question: str, labels: Sequence[LabelSpec]) -> str:
    listed = "\n".join(
        f"{label.slug}: {label.brand} ({label.generic})" for label in labels
    )
    return f"Labels:\n{listed}\n\nQuestion:\n{question}"


class Planner(Protocol):
    async def plan(self, question: str, labels: Sequence[LabelSpec]) -> QueryPlan: ...


class HaikuPlanner:
    """Plans with a pydantic-ai agent; claude-haiku-5-5 unless settings say otherwise."""

    def __init__(self, model: Model | str) -> None:
        self._agent = Agent(
            model, output_type=QueryPlan, instructions=PLANNER_INSTRUCTIONS
        )

    async def plan(self, question: str, labels: Sequence[LabelSpec]) -> QueryPlan:
        run = await self._agent.run(planner_prompt(question, labels))
        return run.output
