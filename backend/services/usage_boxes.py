"""The three "Show usage" boxes - Model, Tokens and Cost.

What an employee is shown of their answers' usage is three independent
switches, set per user (Admin > Users > Advanced settings) and per group.
``UsageBoxes`` is the value everything passes around: the stored columns
(``users.usage_show_*`` / ``groups.usage_show_*``), the effective value for a
request, and what the server gates each field of a usage payload on. It has no
imports, so the models, the access resolver and the usage view can all share it.
"""

from __future__ import annotations

from dataclasses import dataclass

# The three boxes, in the order they appear on the line: Model, Tokens, Cost.
USAGE_BOXES: tuple[str, ...] = ("model", "tokens", "cost")


@dataclass(frozen=True)
class UsageBoxes:
    model: bool = False
    tokens: bool = False
    cost: bool = False

    @property
    def any(self) -> bool:
        """At least one box is on - something of the usage may be shown."""
        return self.model or self.tokens or self.cost

    def __or__(self, other: UsageBoxes) -> UsageBoxes:
        """Per box, on if either side has it on (the most permissive)."""
        return UsageBoxes(
            self.model or other.model, self.tokens or other.tokens, self.cost or other.cost
        )

    def lost_by(self, after: UsageBoxes) -> bool:
        """Some box that is on here is off in *after*."""
        return (
            (self.model and not after.model)
            or (self.tokens and not after.tokens)
            or (self.cost and not after.cost)
        )

    def get(self, box: str) -> bool:
        return getattr(self, box)


NO_USAGE = UsageBoxes()
ALL_USAGE = UsageBoxes(model=True, tokens=True, cost=True)
