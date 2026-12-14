"""Fixtures of the definition-source tests: the definitions live in
``backend/tests/fixtures/definition_source_app.py``; importing them here makes pytest offer them."""

import pytest

from backend.tests.fixtures.definition_source_app import (  # noqa: F401
    admin,
    audit,
    db,
    source_fixture,
)


@pytest.fixture(autouse=True)
def _record_audit(request):
    """Every test records admin audit rows instead of writing them (the writer opens its own
    session, which cannot see the test transaction's admin user)."""
    return request.getfixturevalue("audit")
