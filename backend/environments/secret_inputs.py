"""The swap of a secret input at dispatch (decision 2026-12-29).

A tool may declare a string input a SECRET (``x-collhive-secret``): the model never writes its
value.
It asks the employee (``ask_user`` with ``secret``), gets a placeholder ``secret:N`` back, and puts
exactly that in the tool's input. This module is the generic CollHive code that turns the
placeholder
into the value, after the call's arguments were recorded for audit and trace (those hold the
placeholder) and only for a declared input:

* the WHOLE value must equal a placeholder - no substring, no concatenation;
* the placeholder must belong to this turn and this conversation (it is looked up among the secrets
  sealed on THIS conversation's prompt for THIS turn: ``backend.services.turn_secrets``);
* its ``tool`` (and server) must be the tool being called;
* the value must not have been cleared (the turn ended): "that secret is no longer available; ask
  the user again".

Anything else is refused back to the model with a sentence, as is a declared input given a literal
value, and a placeholder of this turn in ANY other input (an undeclared one, an ``exec`` command, a
file tool, another tool's argument). The value is delivered:

* a **workspace tool** gets one JSON object on the stdin of its one command (the runner's exec
  ``stdin``): ``{"collhive_stdin": 1, "inputs": {"<input>": {"value": ..., "origin": ...}}}``;
  nothing goes in argv, the environment or a file;
* a **code service** gets the real value as the parameter and ``context.secret_origin(name)``.

``SecretSwap.scrub`` then replaces every exact occurrence of a delivered value in the call's result
(and ``scrub_exception`` in an error) with ``[secret]``, before anything reads it: the model, the
trace, the audit rows, the employee. A value shorter than four characters is scrubbed too; the false
positives are accepted.

Pure apart from the one service read that looks the placeholder up.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic_ai import ModelRetry

from backend.constants import (
    ASK_USER_SECRET_PLACEHOLDER_PREFIX,
    ENVIRONMENT_SECRET_STDIN_VERSION,
    ENVIRONMENT_STDIN_SECRETS_KEY,
    SECRET_SCRUB_MARKER,
)
from backend.services import turn_secrets
from backend.services.turn_secrets import TurnSecret

_PLACEHOLDER = re.compile(re.escape(ASK_USER_SECRET_PLACEHOLDER_PREFIX) + r"(\d+)")

GONE_MESSAGE = "That secret is no longer available; ask the user again."


@dataclass(frozen=True)
class SecretSwap:
    """What a call carries after the swap. ``arguments`` is what to dispatch with: for a workspace
    tool the secret inputs are removed (they travel on ``stdin``), for a code service they hold the
    real values. ``values`` is every delivered value, for the scrub; never in ``repr``."""

    arguments: dict[str, Any]
    stdin: bytes | None = field(default=None, repr=False)
    origins: dict[str, str] = field(default_factory=dict)
    values: tuple[str, ...] = field(default=(), repr=False)
    #: The values this very call delivered (a subset of ``values``, which holds every value the
    #: turn holds): what a code service is told to scrub from its own live view and logs.
    delivered: tuple[str, ...] = field(default=(), repr=False)

    def _forms(self) -> list[str]:
        forms: list[str] = []
        for value in self.values:
            forms.append(value)
            escaped = json.dumps(value, ensure_ascii=True)[1:-1]
            if escaped != value:
                forms.append(escaped)
            escaped = json.dumps(value, ensure_ascii=False)[1:-1]
            if escaped != value:
                forms.append(escaped)
        return sorted(set(forms), key=len, reverse=True)

    def scrub_text(self, text: str) -> str:
        for form in self._forms():
            text = text.replace(form, SECRET_SCRUB_MARKER)
        return text

    def scrub(self, value: Any) -> Any:
        """*value* (a result: strings, lists, dicts) with every delivered value replaced by
        ``[secret]``. A copy; *value* itself is returned when nothing was delivered."""
        if not self.values:
            return value
        forms = self._forms()
        stack: list[tuple[Any, Any, Any]] = []
        root: list[Any] = [None]
        stack.append((value, root, 0))
        while stack:
            item, parent, slot = stack.pop()
            if isinstance(item, str):
                for form in forms:
                    item = item.replace(form, SECRET_SCRUB_MARKER)
                parent[slot] = item
            elif isinstance(item, list):
                copy: list[Any] = [None] * len(item)
                parent[slot] = copy
                stack.extend((child, copy, i) for i, child in enumerate(item))
            elif isinstance(item, tuple):
                copy = [None] * len(item)
                parent[slot] = copy
                stack.extend((child, copy, i) for i, child in enumerate(item))
            elif isinstance(item, dict):
                new: dict[Any, Any] = {}
                parent[slot] = new
                for key, child in item.items():
                    clean_key = self.scrub_text(key) if isinstance(key, str) else key
                    new[clean_key] = None
                    stack.append((child, new, clean_key))
            else:
                parent[slot] = item
        return root[0]

    def scrub_exception(self, exc: BaseException) -> None:
        """Take every delivered value out of *exc* (its message, its ``message`` attribute and the
        chain it was raised from), in place."""
        if not self.values:
            return
        seen: set[int] = set()
        pending: list[BaseException | None] = [exc]
        while pending:
            current = pending.pop()
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            current.args = tuple(
                self.scrub_text(a) if isinstance(a, str) else a for a in current.args
            )
            message = getattr(current, "message", None)
            if isinstance(message, str):
                try:
                    current.message = self.scrub_text(message)  # type: ignore[attr-defined]
                except AttributeError:
                    pass
            pending.extend([current.__cause__, current.__context__])


def stdin_document(
    inputs: dict[str, dict[str, str]], secrets: Mapping[str, str] | None = None
) -> bytes:
    """What a declared workspace tool reads on stdin: one JSON object, UTF-8. *secrets*: the
    values of the workspace's secret settings (``{"NAME": "value"}``), present only when it
    declares some that are set."""
    document: dict[str, Any] = {
        "collhive_stdin": ENVIRONMENT_SECRET_STDIN_VERSION,
        "inputs": inputs,
    }
    if secrets:
        document[ENVIRONMENT_STDIN_SECRETS_KEY] = dict(secrets)
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()


def with_secrets(stdin: bytes | None, secrets: Mapping[str, str]) -> bytes:
    """The call's stdin with the workspace's secret settings added under ``"secrets"`` (the same
    object that carries the secret inputs, never a second channel); *stdin* None: a document with
    no inputs."""
    inputs = json.loads(stdin).get("inputs", {}) if stdin else {}
    return stdin_document(inputs, secrets)


def no_swap(arguments: dict[str, Any]) -> SecretSwap:
    return SecretSwap(arguments=arguments)


def _placeholder_number(value: Any) -> int | None:
    if isinstance(value, str):
        match = _PLACEHOLDER.fullmatch(value)
        if match is not None:
            return int(match.group(1))
    return None


def _strings(value: Any) -> list[str]:
    """Every string in *value* (keys and nested values), iteratively."""
    found: list[str] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return found


async def prepare(
    *,
    mcp_server_id: UUID,
    tool: str,
    declared: Sequence[str],
    arguments: dict[str, Any],
    user_id: UUID,
    conversation_id: UUID | None,
    prompt_id: UUID | None,
    deliver: str,
    nested: bool = False,
) -> SecretSwap:
    """The swap for one call of *tool* with the model's *arguments*. *declared* is the tool's secret
    inputs (empty for a tool that takes none, a built-in, an ``exec``...). *deliver* is ``stdin`` (a
    workspace tool: the values go to the command's stdin and leave the arguments) or
    ``argument`` (a code service: the values replace the placeholders in the arguments). Raises
    ``ModelRetry`` - the sentence the model reads - for every refusal."""
    declared_set = set(declared)
    held: dict[int, TurnSecret] | None = None

    async def turn_holds() -> dict[int, TurnSecret]:
        nonlocal held
        if held is None:
            held = (
                await turn_secrets.read(conversation_id, prompt_id, user_id)
                if conversation_id is not None
                else {}
            )
        return held

    delivered: dict[str, TurnSecret] = {}
    for name in sorted(declared_set):
        if arguments.get(name) is None:
            continue
        if nested:
            # A consulted persona's run takes no secret: the employee was asked through the
            # assistant they are talking to, not through it.
            raise ModelRetry(
                f"The input {name!r} of {tool} takes a secret, which a consulted assistant "
                "cannot give. Say so in your answer so the main assistant asks the user."
            )
        number = _placeholder_number(arguments[name])
        if number is None:
            raise ModelRetry(
                f"The input {name!r} of {tool} takes only a secret the user gave through "
                "ask_user: ask for it (secret question) and pass exactly its secret:N."
            )
        secret = (await turn_holds()).get(number)
        if secret is None:
            raise ModelRetry(GONE_MESSAGE)
        if secret.tool != tool or secret.server_id != str(mcp_server_id):
            raise ModelRetry(
                f"The secret:{number} was asked for the tool {secret.tool!r}, not {tool!r}; "
                "it cannot be used here. Ask the user again for this tool."
            )
        delivered[name] = secret

    # Whatever the call holds outside its declared inputs may not carry a placeholder of this turn:
    # an undeclared input, an `exec` command line, a file tool, another tool's argument.
    others = {k: v for k, v in arguments.items() if k not in declared_set}
    nested_note = " A consulted assistant cannot use one." if nested else ""
    if any(_PLACEHOLDER.search(text) for text in _strings(others)):
        live = await turn_holds()
        for text in _strings(others):
            for match in _PLACEHOLDER.finditer(text):
                if int(match.group(1)) in live:
                    raise ModelRetry(
                        f"The secret:{match.group(1)} can be used only as the value of the "
                        "secret input of the tool it was asked for, never anywhere else."
                        + nested_note
                    )

    if not delivered:
        # Nothing is delivered, but a result or an error of ANY tool of the turn (a read_file of a
        # file the tool left, another declared tool, a built-in) may hold a value the turn holds.
        return SecretSwap(
            arguments=dict(arguments),
            values=tuple(s.value for s in (await turn_holds()).values()),
        )
    swapped = dict(arguments)
    stdin_inputs: dict[str, dict[str, str]] = {}
    origins: dict[str, str] = {}
    for name, secret in delivered.items():
        if deliver == "stdin":
            del swapped[name]
            stdin_inputs[name] = {"value": secret.value}
            if secret.origin:
                stdin_inputs[name]["origin"] = secret.origin
        else:
            swapped[name] = secret.value
        if secret.origin:
            origins[name] = secret.origin
    return SecretSwap(
        arguments=swapped,
        stdin=stdin_document(stdin_inputs) if stdin_inputs else None,
        origins=origins,
        delivered=tuple(dict.fromkeys(s.value for s in delivered.values())),
        values=tuple(
            dict.fromkeys(
                [s.value for s in delivered.values()]
                + [s.value for s in (await turn_holds()).values()]
            )
        ),
    )
