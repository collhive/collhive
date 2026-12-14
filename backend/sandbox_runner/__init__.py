"""The sandbox runner (topology decision 2026-10-12).

A process role of its own (`PROCESS_ROLE=sandbox-runner`, run as
`python -m backend.sandbox_runner`). It is the ONLY holder of the Docker
socket and the only code that imports `aiodocker`, it has NO database
access, and it serves a small CollHive API — never the Docker API — that the
backend and the worker call directly (the one hop: caller → runner).

- `config` — env parsing and the boot refusals (token, bind, URL, TLS).
- `app` — the runner's FastAPI app; every route requires the bearer token.
- `server` — serving that app with uvicorn (plain HTTP or TLS).
- `client` — the callers' client; "not configured" is a typed error.
- `embedded` — `all` mode's optional in-process runner (dev only).
- `egress` — the per-sandbox networks of internet-enabled sandboxes, each
  shared only with the egress proxy (`backend/egress_proxy/`).
- `__main__` — the dedicated process's entrypoint.

Import-linter contracts (`.importlinter`) keep this package off the web
tier, the worker entrypoint, the service layer and the database.
"""
