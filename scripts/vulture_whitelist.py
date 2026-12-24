"""Names vulture cannot see being used, because a framework reaches them by
reflection or a callback signature. Read by `scripts/check-deadcode-py.py`
(`npm run lint:deadcode:py`). One group per reason; never whitelist a name just
because it is reported - a symbol nothing reaches belongs in the report.

What is NOT listed here, by design (handled structurally, see the script and
`[tool.vulture]` in pyproject.toml): FastAPI route handlers, pydantic validators,
`@admin_tool` handlers, pytest fixtures, Alembic migrations (excluded), and the
fields/columns/members of pydantic, SQLAlchemy and Enum classes.
"""
# ruff: noqa: B018, F821  (bare attribute expressions are how a vulture whitelist is written)


class _Used:
    def __getattr__(self, name: str) -> "_Used":
        return self


_ = _Used()

# SQLAlchemy "checkout" pool event: the listener signature is fixed by the library.
_.connection_proxy

# uvicorn.Server: `should_exit` is the documented way to stop it; `capture_signals`
# is overridden by name so the embedded sandbox-runner does not hook OS signals.
_.should_exit
_.capture_signals

# FastAPI `response_model` objects: attributes set on a response model instance
# before it is returned are read by pydantic's serialiser, not by name.
_.needs_key
_.container_running
_.live_error

# stdlib: assigning `tempfile.tempdir` redirects tempfile; read inside the module.
_.tempdir
