"""The response for a question that can't be answered until the user picks a reading.

A dose question about semaglutide has three answers, one per label, and a guessed
dose is the worst mistake this app can make. So instead of an answer, ``/ask``
returns a short question and options; the client sends the question again with the
option's ``drug`` or ``indication`` set, and that request takes the normal path.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ClarifyOption(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str = Field(description="What to show the user, e.g. Wegovy.")
    drug: str | None = Field(
        default=None, description="Send this as `drug` when the user picks it."
    )
    indication: str | None = Field(
        default=None, description="Send this as `indication` when the user picks it."
    )


class Clarification(BaseModel):
    """A question back to the user, asked instead of searching. No model call."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["clarification"] = "clarification"
    question: str
    options: list[ClarifyOption] = Field(
        default_factory=list,
        description="Readings to pick from; empty when the user has to name the drug.",
    )
