"""The ``context`` object a tool receives in run mode (context API v2).

context.call_id        this call's id
context.user           .id, .email, .display_name
context.credential     the employee's own static credential, or None
    .scheme            "basic" | "bearer" | "header"
    .value             the secret as stored (basic: "user:password")
    .basic()           (username, password), for a "basic" scheme
context.oauth_token    the employee's OAuth access token, or None
context.secrets        the service's own secrets, a read-only mapping NAME -> value
                       (context.secrets["API_KEY"]); set by an admin on the service's
                       page, shared by every version, never shown after they are saved
context.settings       (context API 8) the service's settings an admin sets in Studio, a read-only
                       mapping NAME -> value, typed as declared (bool, int, float, str, list of
                       str); a secret setting is read as context.secrets["NAME"]. Read afresh
                       for each call; an unset setting is its declared default
context.secret_origin(name)
                       (context API 7) the site (``https://host[:port]``) the employee was asked
                       for the secret parameter ``name`` for, or None. The tool, not CollHive,
                       checks the value is used only there
context.log(message)   a line for the administrators (never the employee)
context.read_file(ref) the bytes of a file passed to this call: ``ref`` is the
                       ``<attachment:N>`` token of a tool argument: a file of this
                       conversation the turn lists (this turn's uploads and the
                       newest earlier ones, uploads or delivered files)
context.file_info(ref) {"name", "content_type", "size"} of that file
context.send_file(name, data, content_type=None)
                       hand the employee a file with the answer (a chat attachment);
                       delivered only when the call succeeds
context.stream_frame(data)
                       (context API 4) show the employee a live view while the call runs:
                       one JPEG (bytes). Best effort, never raises; dropped over the call's
                       frame rate, size or kinds. The last frame is kept with the answer
context.streaming      (context API 5) read-only: True when this call has a live-view channel
context.stream_text(text)
                       a one-line status next to the live view (cut at 300 characters)
"""

from __future__ import annotations

import base64
import os
import urllib.parse
from collections.abc import Iterator, Mapping
from typing import Any

from collhive._stream import Stream
from collhive._tool import ToolError

MAX_LOG_LINES = 100
MAX_LOG_LINE_CHARS = 2000
LOG_TRUNCATED_MARK = "...[truncated]"


# The limits on the files of one call; CollHive sends its own in the payload
# (`limits`) and re-checks everything, these are only the fallback.
DEFAULT_MAX_FILES = 10
DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_FILES_BYTES = 16 * 1024 * 1024

REDACTED = "[redacted]"
_SECRETS: list[str] = []


def set_secrets(secrets: list[str]) -> None:
    _SECRETS[:] = secrets


def scrub_text(text: str) -> str:
    """Replace every known secret (and its encoded forms) in *text*."""
    for secret in _SECRETS:
        text = text.replace(secret, REDACTED)
    return text


class LogBuffer:
    """Bounded: at most MAX_LOG_LINES lines of MAX_LOG_LINE_CHARS characters."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.dropped = 0

    def add(self, message: Any) -> None:
        try:
            text = scrub_text(str(message))  # before any clip: a cut must not split a secret
        except Exception:  # noqa: BLE001
            text = "<unprintable>"
        if len(self.lines) >= MAX_LOG_LINES:
            self.dropped += 1
            return
        if len(text) > MAX_LOG_LINE_CHARS:
            text = text[: MAX_LOG_LINE_CHARS - len(LOG_TRUNCATED_MARK)] + LOG_TRUNCATED_MARK
        self.lines.append(text)

    def as_document(self) -> dict:
        out: dict[str, Any] = {"logs": self.lines}
        if self.dropped:
            out["logs_dropped"] = self.dropped
        return out


def _limit(limits: dict, key: str, default: int) -> int:
    value = limits.get(key)
    return (
        value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default
    )


def _mb(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


class User:
    __slots__ = ("id", "email", "display_name")

    def __init__(self, raw: dict) -> None:
        self.id = raw.get("id")
        self.email = raw.get("email")
        self.display_name = raw.get("display_name")

    def __repr__(self) -> str:
        return f"User(id={self.id!r})"


class Credential:
    __slots__ = ("scheme", "value", "header_name")

    def __init__(self, raw: dict) -> None:
        self.scheme = raw.get("scheme")
        self.value = raw.get("value")
        self.header_name = raw.get("header_name")

    def basic(self) -> tuple[str, str]:
        if self.scheme != "basic":
            raise ValueError(
                f"credential.basic() needs a 'basic' credential, this one is {self.scheme!r}"
            )
        username, separator, password = str(self.value).partition(":")
        if not separator:
            raise ValueError("the basic credential is not in the form user:password")
        return username, password

    def __repr__(self) -> str:  # never print the secret
        return f"Credential(scheme={self.scheme!r})"


MIN_SECRET_CHARS = 4  # shorter values would mangle ordinary text when scrubbed


class Secrets(Mapping):
    """The service's own secrets: read-only, and printing it shows names only."""

    __slots__ = ("_values",)

    def __init__(self, raw: Any) -> None:
        values = {}
        if isinstance(raw, dict):
            values = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
        object.__setattr__(self, "_values", values)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("context.secrets is read-only")

    def __getitem__(self, name: str) -> str:
        try:
            return self._values[name]
        except KeyError:
            raise KeyError(f"the secret {name!r} is not set for this service") from None

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:  # never print a value
        return f"Secrets(names={sorted(self._values)!r})"


class Settings(Mapping):
    """The service's settings: read-only, typed as the definition declares them."""

    __slots__ = ("_values",)

    def __init__(self, raw: Any) -> None:
        values = {}
        if isinstance(raw, dict):
            values = {k: v for k, v in raw.items() if isinstance(k, str)}
        object.__setattr__(self, "_values", values)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("context.settings is read-only")

    def __getitem__(self, name: str) -> Any:
        try:
            value = self._values[name]
        except KeyError:
            raise KeyError(f"the setting {name!r} is not declared by this service") from None
        return list(value) if isinstance(value, list) else value

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"Settings({self._values!r})"


class Context:
    """``__slots__`` keeps the secrets out of ``vars(context)``."""

    __slots__ = (
        "call_id",
        "user",
        "credential",
        "oauth_token",
        "secrets",
        "settings",
        "_secret_origins",
        "_typed_values",
        "_logs",
        "_files",
        "_sent",
        "_sent_bytes",
        "_limits",
        "_stream",
    )

    def __init__(
        self,
        raw: dict,
        logs: LogBuffer,
        files: Any = None,
        limits: Any = None,
        stream: Any = None,
    ) -> None:
        self.call_id = raw.get("call_id")
        user = raw.get("user")
        self.user = User(user if isinstance(user, dict) else {})
        credential = raw.get("credential")
        self.credential = Credential(credential) if isinstance(credential, dict) else None
        token = raw.get("oauth_token")
        self.oauth_token = token if isinstance(token, str) else None
        self.secrets = Secrets(raw.get("secrets"))
        self.settings = Settings(raw.get("settings"))
        origins = raw.get("secret_origins")
        self._secret_origins = (
            {k: v for k, v in origins.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(origins, dict)
            else {}
        )
        typed = raw.get("typed_values")
        self._typed_values = (
            [v for v in typed if isinstance(v, str) and v] if isinstance(typed, list) else []
        )
        self._logs = logs
        self._files = files if isinstance(files, dict) else {}
        self._sent: list[tuple[str, bytes, str | None]] = []
        self._sent_bytes = 0
        limits = limits if isinstance(limits, dict) else {}
        self._limits = (
            _limit(limits, "max_files", DEFAULT_MAX_FILES),
            _limit(limits, "max_file_bytes", DEFAULT_MAX_FILE_BYTES),
            _limit(limits, "max_files_bytes", DEFAULT_MAX_FILES_BYTES),
        )
        # The live view: the channel the runner made for this call (COLLHIVE_STREAM) and the
        # limits of this request (the document's `stream`). A call not allowed to stream has
        # neither, and both methods do nothing.
        self._stream = Stream(stream, os.environ.get("COLLHIVE_STREAM"), self.log, scrub_text)

    @classmethod
    def from_payload(
        cls,
        raw: dict,
        logs: LogBuffer,
        files: Any = None,
        limits: Any = None,
        stream: Any = None,
    ) -> Context:
        return cls(raw, logs, files, limits, stream)

    def _file(self, ref: Any, what: str) -> dict:
        entry = self._files.get(ref) if isinstance(ref, str) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("data"), str):
            raise ToolError(
                f"{what}: {ref!r} is not a file passed to this call. Give the tool an "
                "argument that is an <attachment:N> token of a file in the conversation, "
                "and pass that argument to it."
            )
        return entry

    def read_file(self, ref: str) -> bytes:
        """The bytes of the file *ref* names: an ``<attachment:N>`` token the tool
        received as an argument."""
        return base64.b64decode(self._file(ref, "read_file")["data"])

    def file_info(self, ref: str) -> dict[str, Any]:
        """``{"name", "content_type", "size"}`` of the file *ref* names."""
        entry = self._file(ref, "file_info")
        size = entry.get("size")
        if not isinstance(size, int) or isinstance(size, bool):
            text = entry["data"]
            size = len(text) // 4 * 3 - (len(text) - len(text.rstrip("=")))
        return {
            "name": entry.get("name"),
            "content_type": entry.get("content_type"),
            "size": size,
        }

    def send_file(self, name: str, data: bytes, content_type: str | None = None) -> None:
        """Hand the employee a file with the answer (a chat attachment). Delivered
        only if the call succeeds; CollHive names the file, stores it and applies its
        own limits."""
        if not isinstance(name, str) or not name.strip():
            raise TypeError("send_file: name must be a non-empty string")
        if isinstance(data, str) or not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(
                f"send_file: data must be bytes, got {type(data).__name__} "
                "(encode a string first, e.g. text.encode())"
            )
        if content_type is not None and not isinstance(content_type, str):
            raise TypeError("send_file: content_type must be a string or None")
        max_files, max_file, max_total = self._limits
        size = len(data)
        shown = scrub_text(name)[:80]
        if len(self._sent) >= max_files:
            raise ToolError(
                f"send_file: {shown!r} was not sent: a call can send at most {max_files} "
                f"file{'s' if max_files != 1 else ''}."
            )
        if size > max_file:
            raise ToolError(
                f"send_file: {shown!r} is {_mb(size)}, over the {_mb(max_file)} limit for one file."
            )
        if self._sent_bytes + size > max_total:
            raise ToolError(
                f"send_file: {shown!r} would take the call's files over the {_mb(max_total)} "
                "limit for one call."
            )
        self._sent.append((name, bytes(data), content_type))
        self._sent_bytes += size

    def sent_files(self) -> list[dict[str, str]]:
        """The files for the result document (name and content type scrubbed
        like any text; the bytes are not touched)."""
        out = []
        for name, data, content_type in self._sent:
            entry = {"name": scrub_text(name)}
            if content_type:
                entry["content_type"] = scrub_text(content_type)
            entry["data"] = base64.b64encode(data).decode("ascii")
            out.append(entry)
        return out

    def scrub_list(self) -> list[str]:
        """Every secret string the shim scrubs (plain, base64 of a basic
        credential, URL-encoded), longest first."""
        plain: list[str] = []
        credential = self.credential
        if credential is not None and isinstance(credential.value, str) and credential.value:
            plain.append(credential.value)
            if credential.scheme == "basic":
                plain.append(credential.value.partition(":")[2])
        if self.oauth_token:
            plain.append(self.oauth_token)
        service_secrets = [v for v in self.secrets.values() if v]
        found = list(plain) + service_secrets
        for value in plain + service_secrets:
            found.append(urllib.parse.quote(value, safe=""))
        if credential is not None and credential.scheme == "basic" and plain:
            found.append(base64.b64encode(plain[0].encode()).decode())
        # What the employee typed for this call is scrubbed whatever its length.
        typed = list(self._typed_values)
        typed += [urllib.parse.quote(v, safe="") for v in self._typed_values]
        return sorted(
            {v for v in found if len(v) >= MIN_SECRET_CHARS} | set(typed), key=len, reverse=True
        )

    def secret_origin(self, name: str) -> str | None:
        """The site the employee was asked for the secret parameter *name* for, or None."""
        return self._secret_origins.get(name)

    def log(self, message: Any) -> None:
        self._logs.add(message)

    @property
    def streaming(self) -> bool:
        """True when this call has a live-view channel (the tool may stream, the live view is on
        and the channel started). Fixed before the tool runs, never assignable. Check it before
        work that exists only for the live view."""
        return self._stream.enabled

    def stream_frame(self, data: bytes) -> None:
        """Show the employee *data* (the bytes of a JPEG) as the call's live view. The newest
        frame replaces the last; the final one is kept with the answer, so never stream a
        secret. Best effort: it never raises and never fails the call - a frame over the
        call's rate or size, of a kind it may not send, or with no channel is dropped."""
        self._stream.frame(data)

    def stream_text(self, text: str) -> None:
        """Show a one-line status (cut at 300 characters) next to the live view. Best effort,
        like ``stream_frame``."""
        self._stream.text(text)

    def __repr__(self) -> str:
        return f"Context(call_id={self.call_id!r})"
