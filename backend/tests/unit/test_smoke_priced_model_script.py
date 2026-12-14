"""Tests for scripts/smoke-priced-model.py's secret-redaction helpers.

The script's whole output is a PASS/FAIL report meant to be pasted into an
issue/PR/chat when it fails — exactly the place a live bearer token or DB
password must never end up. These tests exercise the three redaction
helpers directly, hermetically (no network, no DB, no websocket) against
inputs that DO carry a live-looking secret, and assert the secret is gone
from the output — not merely that the function runs.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent / "scripts" / "smoke-priced-model.py"
)

# A deliberately distinctive secret value — chosen so a substring match can't
# accidentally hit on ordinary URL syntax and produce a false-pass test.
_SECRET_TOKEN = "sk-live-eyJhbGciOiJIUzI1NiJ9-VERY-SECRET-BEARER-9f3a7c"
_SECRET_PASSWORD = "Sup3rSecretDbPassw0rd!"


def _load_script_module():
    """Import the hyphenated-filename script as a module (can't `import` it
    directly — `smoke-priced-model` isn't a valid Python identifier)."""
    spec = importlib.util.spec_from_file_location("smoke_priced_model", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_mod = _load_script_module()


class TestRedactWsUri:
    """`_redact_ws_uri` — the chat WebSocket URI carries the live bearer token
    verbatim in its `token=` query value."""

    def test_token_is_removed_from_output(self):
        uri = f"ws://localhost:8000/ws/chat?token={_SECRET_TOKEN}"
        redacted = _mod._redact_ws_uri(uri)

        assert _SECRET_TOKEN not in redacted
        assert "<redacted>" in redacted
        # The rest of the URI (host, path) is still useful to see.
        assert "ws://localhost:8000/ws/chat" in redacted

    def test_token_not_at_end_of_query_string_still_redacted(self):
        uri = f"ws://localhost:8000/ws/chat?foo=bar&token={_SECRET_TOKEN}&debug=true"
        redacted = _mod._redact_ws_uri(uri)

        assert _SECRET_TOKEN not in redacted
        assert "<redacted>" in redacted
        # Neighbouring, non-secret query params survive untouched.
        assert "foo=bar" in redacted
        assert "debug=true" in redacted

    def test_no_token_param_is_a_no_op(self):
        uri = "ws://localhost:8000/ws/chat"
        assert _mod._redact_ws_uri(uri) == uri


class TestSafeDbUrl:
    """`_safe_db_url` — `--database-url` is documented as carrying a password
    (`postgresql://user:pass@host/dbname`)."""

    def test_password_and_username_are_removed_from_output(self):
        url = f"postgresql://collhive_user:{_SECRET_PASSWORD}@db.internal:5432/collhive"
        safe = _mod._safe_db_url(url)

        assert _SECRET_PASSWORD not in safe
        assert "collhive_user" not in safe
        # Host, port, and dbname are exactly the useful, non-secret part.
        assert "db.internal" in safe
        assert "5432" in safe
        assert "collhive" in safe

    def test_bang_r_repr_would_not_have_helped_this_stays_out_too(self):
        """Regression guard: `!r` only adds quoting,
        it does not strip the password — assert the fixed helper's output
        really doesn't contain it, independent of any quoting style."""
        url = f"postgresql://collhive_user:{_SECRET_PASSWORD}@db.internal:5432/collhive"
        safe = _mod._safe_db_url(url)

        assert _SECRET_PASSWORD not in repr(safe)

    def test_unparseable_url_degrades_to_a_fixed_placeholder_not_a_crash(self):
        # Whatever urlsplit does with this, the helper must never raise and
        # must never echo the input back verbatim.
        garbage = f"not a url at all :{_SECRET_PASSWORD}@///"
        safe = _mod._safe_db_url(garbage)

        assert _SECRET_PASSWORD not in safe


class TestScrub:
    """`_scrub` — the last-resort net for a secret surfacing inside an
    exception message this script didn't author (e.g. a connection error
    that echoes the request URI or DSN back verbatim)."""

    def test_removes_every_secret_it_is_given(self):
        text = (
            f"ConnectionError: could not connect to ws://host/ws/chat?token={_SECRET_TOKEN} "
            f"or postgresql://user:{_SECRET_PASSWORD}@host/db"
        )
        scrubbed = _mod._scrub(text, _SECRET_TOKEN, _SECRET_PASSWORD)

        assert _SECRET_TOKEN not in scrubbed
        assert _SECRET_PASSWORD not in scrubbed
        assert "<redacted>" in scrubbed

    def test_empty_secrets_are_skipped_not_matched_against_everything(self):
        # An empty string secret (e.g. no DB password configured) must not
        # turn every character/position into a match.
        text = "some ordinary text with no secrets in it"
        assert _mod._scrub(text, "", None or "") == text

    def test_no_secrets_given_is_a_no_op(self):
        text = "nothing to scrub here"
        assert _mod._scrub(text) == text
