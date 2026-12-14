"""Service layer.

Each module here is the shared, HTTP-agnostic core for one domain — the
canonical place business logic lives. REST handlers (`backend/api/admin/`),
and later Admin Control MCP tools (`backend/admin_agent/tools/`), are thin
adapters that call into this layer and translate its domain errors into
their own transport's error shape (HTTP status codes, MCP tool errors, ...).

See `backend/services/errors.py` for the domain-error base classes and
`backend/services/automation_blocks.py` for the first extraction (the
pilot) plus the standing convention doc.
"""
