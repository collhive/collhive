"""Rendering a launch spec's templates for one call.

The placeholder set is closed (the backend validated the spec at save, but the bridge
checks again: it is the thing that actually puts values into a process):

    {{ credential.value }}  {{ credential.username }}  {{ credential.password }}
    {{ oauth_token }}       {{ secrets.NAME }}         {{ user.id }}  {{ user.email }}
    {{ config_file }}       (the path of the rendered config file; arguments and env only)

A value is never put on the command line except the config file's PATH; the credential
reaches the server through its environment or the 0600 config file in the call's private
directory. Imports nothing from ``backend`` (it runs inside the sandbox).
"""

from __future__ import annotations

import base64
import json
import re
import urllib.parse

PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_SECRET_RE = re.compile(r"secrets\.[A-Z][A-Z0-9_]{0,63}")
FIXED = frozenset(
    {
        "credential.value",
        "credential.username",
        "credential.password",
        "oauth_token",
        "user.id",
        "user.email",
        "config_file",
    }
)
CONFIG_FILE = "config_file"


class RenderError(Exception):
    """A template that cannot be rendered for this call; ``str()`` names the placeholder
    (never a value) and is fit for the model and the admin."""


_HOW = {
    "credential.value": "the employee's own credential (Connected Integrations)",
    "credential.username": "a username and password credential (the basic scheme)",
    "credential.password": "a username and password credential (the basic scheme)",
    "oauth_token": "the employee's connected OAuth account",
}


def values_from_context(context) -> dict[str, str]:
    """The placeholder values this call can fill, from the shim's ``Context``."""
    values: dict[str, str] = {}
    user = context.user
    if user.id is not None:
        values["user.id"] = str(user.id)
    if user.email is not None:
        values["user.email"] = str(user.email)
    credential = context.credential
    if credential is not None and isinstance(credential.value, str):
        values["credential.value"] = credential.value
        if credential.scheme == "basic":
            username, separator, password = credential.value.partition(":")
            if separator:
                values["credential.username"] = username
                values["credential.password"] = password
    if context.oauth_token:
        values["oauth_token"] = context.oauth_token
    for name, value in context.secrets.items():
        values[f"secrets.{name}"] = value
    return values


def _check_name(name: str) -> None:
    if name not in FIXED and not _SECRET_RE.fullmatch(name):
        raise RenderError(f"the launch spec uses an unknown placeholder {{{{ {name} }}}}")


def placeholders(template: str) -> list[str]:
    names = [m.group(1) for m in PLACEHOLDER_RE.finditer(template)]
    for name in names:
        _check_name(name)
    rest = PLACEHOLDER_RE.sub("", template)
    if "{{" in rest or "}}" in rest:
        raise RenderError("the launch spec has an unclosed '{{' or '}}'")
    return names


def render(template: str, values: dict[str, str], config_path: str | None = None) -> str:
    """*template* with every placeholder filled. ``RenderError`` for one with no value."""

    def fill(match: re.Match[str]) -> str:
        name = match.group(1)
        _check_name(name)
        if name == CONFIG_FILE:
            if config_path is None:
                raise RenderError("{{ config_file }} is used, but the spec has no config file")
            return config_path
        if name in values:
            return values[name]
        if name.startswith("secrets."):
            raise RenderError(
                f"the secret {name[len('secrets.') :]} is not set for this service "
                "(an administrator sets it on the service's Secrets tab)"
            )
        raise RenderError(
            f"{{{{ {name} }}}} needs {_HOW.get(name, 'a value')}, which this call has not got"
        )

    placeholders(template)  # unbalanced braces
    return PLACEHOLDER_RE.sub(fill, template)


def secret_names(launch: dict) -> list[str]:
    """The ``secrets.NAME`` names a launch document uses (sorted)."""
    texts = list((launch.get("env") or {}).values())
    config = launch.get("config_file")
    if isinstance(config, dict) and isinstance(config.get("template"), str):
        texts.append(config["template"])
    found = set()
    for text in texts:
        if isinstance(text, str):
            found.update(
                n[len("secrets.") :] for n in placeholders(text) if n.startswith("secrets.")
            )
    return sorted(found)


MIN_SCRUB_CHARS = 4  # shorter values would mangle ordinary text


def scrub_forms(values: dict[str, str]) -> list[str]:
    """Every string that must never leave the call, longest first: each secret value this
    call rendered (the credential, a basic password, the OAuth token, the service's secrets)
    and its URL-encoded, JSON-escaped and base64 forms (standard and URL-safe, with and
    without padding). A server that echoes its credential in an error, a log or a resource -
    in any of the usual encodings - is redacted."""
    plain: set[str] = set()
    for name, value in values.items():
        if name.startswith(("credential.", "secrets.")) or name == "oauth_token":
            if name == "credential.username":
                continue
            plain.add(value)
    found: set[str] = set()
    for value in plain:
        raw = value.encode()
        std = base64.b64encode(raw).decode()
        urlsafe = base64.urlsafe_b64encode(raw).decode()
        found.update(
            {
                value,
                urllib.parse.quote(value, safe=""),
                json.dumps(value, ensure_ascii=True)[1:-1],
                json.dumps(value, ensure_ascii=False)[1:-1],
                std,
                std.rstrip("="),
                urlsafe,
                urlsafe.rstrip("="),
            }
        )
    return sorted((f for f in found if len(f) >= MIN_SCRUB_CHARS), key=len, reverse=True)
