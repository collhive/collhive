"""Unit tests for the slug helper (auto-slug).

Covers `slugify` (pure). `unique_slug` is DB-backed (exercised end-to-end by the
create endpoints) and not unit-tested here.
"""

from backend.db.slug import SLUG_FALLBACK, slugify


def test_basic_lowercase_and_spaces():
    assert slugify("Finance Operations") == "finance-operations"


def test_strips_punctuation():
    assert slugify("Jira MCP!") == "jira-mcp"
    assert slugify("Finance & Ops") == "finance-ops"


def test_underscores_become_hyphens():
    assert slugify("list_calendar_events") == "list-calendar-events"


def test_collapses_repeated_separators():
    assert slugify("a   b") == "a-b"
    assert slugify("a___b") == "a-b"
    assert slugify("a - - b") == "a-b"


def test_trims_whitespace_and_edge_hyphens():
    assert slugify("  Hello World  ") == "hello-world"
    assert slugify("--edge--") == "edge"


def test_strips_emoji_and_unicode():
    assert slugify("Finance & Ops 💰") == "finance-ops"
    assert slugify("Café Crew") == "caf-crew"  # non-ASCII letters removed


def test_keeps_digits():
    assert slugify("Region 1 Sales") == "region-1-sales"


def test_already_a_slug_is_stable():
    assert slugify("already-a-slug") == "already-a-slug"


def test_empty_or_symbol_only_falls_back():
    assert slugify("") == SLUG_FALLBACK
    assert slugify("   ") == SLUG_FALLBACK
    assert slugify("!!!") == SLUG_FALLBACK
    assert slugify("💰") == SLUG_FALLBACK
