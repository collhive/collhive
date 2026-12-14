"""The one error a built-in tool's handler raises."""

from __future__ import annotations


class BuiltinToolError(Exception):
    """A refusal the MODEL can act on (a bad argument, a limit): its message
    goes back to the model verbatim as a tool error, so it must name what to
    change and never carry anything internal."""
