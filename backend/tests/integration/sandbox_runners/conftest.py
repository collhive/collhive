"""Fixtures of the sandbox-runner tests: the app, the admin and the transactional
database come from ``backend/tests/fixtures/definition_source_app.py``; the audit recorder covers
the modules that write admin rows on the runner paths."""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

import pytest
from backend.tests.fixtures.definition_source_app import (  # noqa: F401
    Audit,
    admin,
    db,
    source_fixture,
)

#: Every module that writes an admin audit row on a runner path.
RUNNER_AUDIT_WRITERS = (
    "backend.services.sandbox_runners.write_admin_action",
    "backend.services.execution_environments.write_admin_action",
    "backend.services.tool_services.write_admin_action",
    "backend.services.environment_builds.write_admin_action",
    "backend.services.definitions.write_admin_action",
    "backend.services.definition_record_updates.write_admin_action",
)


@pytest.fixture(autouse=True)
def audit():
    """Every test records admin audit rows instead of writing them (the writer opens its own
    session, which cannot see the test transaction's admin user)."""
    recorder = Audit()
    with ExitStack() as stack:
        for target in RUNNER_AUDIT_WRITERS:
            stack.enter_context(patch(target, recorder))
        yield recorder
