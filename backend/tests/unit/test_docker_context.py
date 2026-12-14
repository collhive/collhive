"""Unit tests for scripts/docker-context.py's .dockerignore matcher and
builder-input reachability check.

Loads the hyphenated-filename script via `importlib` the same way
`test_check_db_access_script.py` loads `scripts/check-db-access.py` — `import
docker-context` isn't valid Python syntax. Everything here is a direct call
into the module's functions (`DockerIgnore.is_excluded`, `check_builder_inputs`)
against throwaway `tmp_path` trees — no repo tree, no CLI subprocess, no git.

Two groups:

* `TestDockerIgnoreMatching` — the moby/patternmatcher glob semantics
  (`**`, `*`, `?`, root-anchoring) and, separately, `TestNegation` — the
  `MatchesOrParentMatches` family, which an earlier version got
  backwards (a later `!` CAN re-include a path below
  an ancestor directory an earlier pattern excluded).
* `TestBuilderInputReachability` — a regression guard: a
  real (non-test-named) module importing an excluded sibling file (for example
  `apps/admin/lib/parse.spec.ts`) must make the check
  fail, and a merely-present-but-unimported excluded file must not cause a
  false failure.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent / "scripts" / "docker-context.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("docker_context", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def dc():
    return _load_module()


def _ignore(dc_module, tmp_path: Path, lines: list[str]):
    p = tmp_path / ".dockerignore"
    p.write_text("\n".join(lines) + "\n")
    return dc_module.DockerIgnore(p)


def test_script_exists():
    assert _SCRIPT_PATH.is_file(), f"expected {_SCRIPT_PATH} to exist — did it move?"


class TestDockerIgnoreMatching:
    """The moby/patternmatcher glob semantics: `**`, `*`, `?`, and
    root-anchoring for a pattern with no `**`."""

    def test_root_anchored_star_only_matches_root(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["*.md"])
        assert ig.is_excluded("README.md")
        assert not ig.is_excluded("docs/README.md")

    def test_double_star_matches_any_depth_including_root(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/*.md"])
        assert ig.is_excluded("README.md")
        assert ig.is_excluded("docs/README.md")
        assert ig.is_excluded("a/b/c/README.md")

    def test_nested_node_modules(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/node_modules"])
        assert ig.is_excluded("node_modules")
        assert ig.is_excluded("apps/admin/node_modules")
        assert ig.is_excluded("apps/admin/node_modules/react/index.js")

    def test_env_vs_env_example_vs_dotted_dev_name(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/.env", "backend/.env.dev"])
        assert ig.is_excluded("backend/.env")
        assert ig.is_excluded("backend/.env.dev")
        assert not ig.is_excluded("backend/.env.dev.example")
        assert not ig.is_excluded(".env.example")

    def test_question_mark_matches_exactly_one_char(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["temp?"])
        assert ig.is_excluded("tempo")
        assert not ig.is_excluded("temp")
        assert not ig.is_excluded("tempor")

    def test_single_star_does_not_cross_a_slash(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["apps/*/Dockerfile"])
        assert ig.is_excluded("apps/admin/Dockerfile")
        assert not ig.is_excluded("apps/admin/nested/Dockerfile")

    def test_directory_prefix_excludes_everything_beneath(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["fixtures/"])
        assert ig.is_excluded("fixtures/foo.png")
        assert ig.is_excluded("fixtures/a/b.png")

    def test_root_level_bare_directory_name(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["scripts/"])
        assert ig.is_excluded("scripts/docker-context.py")
        assert not ig.is_excluded("backend/scripts/foo.py")

    def test_leading_slash_is_equivalent_to_none(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["/fixtures/"])
        assert ig.is_excluded("fixtures/foo.png")

    def test_vitest_config_glob_does_not_match_shared_or_setup_files(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/vitest*.config.*"])
        assert ig.is_excluded("apps/admin/vitest.config.ts")
        assert not ig.is_excluded("apps/admin/vitest.shared.ts")
        assert not ig.is_excluded("apps/admin/vitest.setup.ts")

    def test_e2e_directory_at_any_depth(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/e2e/"])
        assert ig.is_excluded("e2e/mock-llm/server.test.ts")
        assert ig.is_excluded("apps/web/e2e/fixtures/seed.ts")

    def test_e2e_pattern_does_not_match_a_filename_that_merely_contains_e2e(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/e2e/"])
        assert not ig.is_excluded("apps/web/lib/e2e.ts")
        assert not ig.is_excluded("apps/web/e2e.config.ts")


class TestNegation:
    """Moby's `MatchesOrParentMatches`. Unlike
    `.gitignore`, a later `!`-negated pattern CAN re-include a file below an
    ancestor directory an earlier pattern excluded; there is no "parent
    already excluded blocks re-inclusion" special case in moby's Go source."""

    def test_negation_reincludes_a_file_under_an_excluded_directory(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["docs/", "!docs/keep.md"])
        assert not ig.is_excluded("docs/keep.md")
        assert ig.is_excluded("docs/other.md")

    def test_negation_reincludes_one_file_but_not_its_siblings(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["apps/", "!apps/admin/", "apps/admin/secret.ts"])
        assert not ig.is_excluded("apps/admin/page.tsx")
        assert ig.is_excluded("apps/admin/secret.ts")
        assert ig.is_excluded("apps/web/page.tsx")

    def test_star_md_with_readme_negation(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["*.md", "!README.md"])
        assert not ig.is_excluded("README.md")
        assert ig.is_excluded("CLAUDE.md")

    def test_exclude_reinclude_exclude_sequence_last_pattern_wins(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["a/*.ts", "!a/keep.ts", "a/keep.ts"])
        assert ig.is_excluded("a/keep.ts")
        assert ig.is_excluded("a/drop.ts")

    def test_dockerfile_negation_reaches_across_the_whole_repo(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/Dockerfile", "!backend/Dockerfile"])
        assert not ig.is_excluded("backend/Dockerfile")
        assert ig.is_excluded("apps/admin/Dockerfile")

    def test_deep_negation_on_a_spec_pattern(self, dc, tmp_path):
        ig = _ignore(dc, tmp_path, ["**/*.spec.*", "!apps/admin/lib/keep.spec.ts"])
        assert ig.is_excluded("apps/web/lib/drop.spec.ts")
        assert not ig.is_excluded("apps/admin/lib/keep.spec.ts")


def _write(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


class TestBuilderInputReachability:
    """The check must not pre-filter `*.test.*` /
    `*.spec.*` / `e2e` / `*.md` out of consideration before comparing
    against `.dockerignore` — it must detect a real module importing an
    excluded sibling file. Example:
    (`apps/admin/lib/parse.spec.ts` imported by `uses-spec.ts`)."""

    def test_import_of_an_excluded_spec_file_is_reported_missing(self, dc, tmp_path):
        root = tmp_path
        _write(root / "package.json", "{}")
        _write(root / "apps/admin/package.json", "{}")
        _write(
            root / "apps/admin/app/page.tsx", "export default function Page() { return null; }\n"
        )
        _write(
            root / "apps/admin/lib/uses-spec.ts",
            'import { SPEC_VERSION } from "./parse.spec";\nexport const v = SPEC_VERSION;\n',
        )
        _write(root / "apps/admin/lib/parse.spec.ts", 'export const SPEC_VERSION = "1";\n')
        ig = _ignore(dc, tmp_path, ["**/*.spec.*"])

        n_required, missing = dc.check_builder_inputs(root, ig, "admin")

        assert "apps/admin/lib/parse.spec.ts" in missing
        assert n_required > 0

    def test_an_excluded_spec_file_nothing_imports_is_not_a_false_positive(self, dc, tmp_path):
        root = tmp_path
        _write(root / "package.json", "{}")
        _write(root / "apps/admin/package.json", "{}")
        _write(
            root / "apps/admin/app/page.tsx", "export default function Page() { return null; }\n"
        )
        # A real, unused spec file — excluded, and correctly never required,
        # because nothing reaches it by import.
        _write(root / "apps/admin/lib/util.spec.ts", "export const x = 1;\n")
        ig = _ignore(dc, tmp_path, ["**/*.spec.*"])

        _n_required, missing = dc.check_builder_inputs(root, ig, "admin")

        assert missing == []

    def test_excluding_an_entire_required_directory_is_still_caught(self, dc, tmp_path):
        """The pre-existing negative check: excluding a
        real, non-test directory outright must still fail loudly — this
        isn't only about the new import-graph path."""
        root = tmp_path
        _write(root / "package.json", "{}")
        _write(root / "apps/admin/package.json", "{}")
        _write(
            root / "apps/admin/app/page.tsx", "export default function Page() { return null; }\n"
        )
        ig = _ignore(dc, tmp_path, ["apps/admin/app/"])

        _n_required, missing = dc.check_builder_inputs(root, ig, "admin")

        assert "apps/admin/app/page.tsx" in missing

    def test_playwright_config_and_next_env_are_never_roots(self, dc, tmp_path):
        """Regression for a false positive found while building this fix:
        `playwright.config.ts` legitimately imports from `apps/<app>/e2e/`,
        and `next-env.d.ts` self-references `.next/types/routes.d.ts` — an
        e2e-only import chain neither of which `next build` ever walks."""
        root = tmp_path
        _write(root / "package.json", "{}")
        _write(root / "apps/admin/package.json", "{}")
        _write(
            root / "apps/admin/app/page.tsx", "export default function Page() { return null; }\n"
        )
        _write(
            root / "apps/admin/playwright.config.ts",
            'import { setup } from "./e2e/globalSetup";\nexport default setup;\n',
        )
        _write(root / "apps/admin/e2e/globalSetup.ts", "export const setup = {};\n")
        _write(
            root / "apps/admin/next-env.d.ts",
            'import "./.next/types/routes.d.ts";\n',
        )
        ig = _ignore(dc, tmp_path, ["**/e2e/"])

        _n_required, missing = dc.check_builder_inputs(root, ig, "admin")

        assert missing == []
