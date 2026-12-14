"""Unit tests for the automation variable-namespace resolver.

Pure logic — plain dicts/lists in, no DB. See
``backend/automations/variables.py`` for the token grammar + semantics this
exercises.
"""

from backend.automations.variables import (
    Reference,
    ReferenceIssue,
    available_roots,
    parse_references,
    resolve,
    validate_automation_references,
)

# ---------------------------------------------------------------------------
# parse_references
# ---------------------------------------------------------------------------


class TestParseReferences:
    def test_none_and_empty(self):
        assert parse_references(None) == []
        assert parse_references("") == []
        assert parse_references("no tokens here") == []

    def test_single_root_token(self):
        assert parse_references("hello {overdue} world") == [
            Reference(root="overdue", path=(), raw="{overdue}")
        ]

    def test_dotted_path_token(self):
        assert parse_references("{trigger.time}") == [
            Reference(root="trigger", path=("time",), raw="{trigger.time}")
        ]

    def test_multi_segment_dotted_path(self):
        assert parse_references("{payment.result.amount}") == [
            Reference(root="payment", path=("result", "amount"), raw="{payment.result.amount}")
        ]

    def test_multiple_tokens_in_one_string(self):
        text = "Hi {trigger.name}, total {payment.result.amount} due for {each.invoice_id}"
        refs = parse_references(text)
        assert refs == [
            Reference(root="trigger", path=("name",), raw="{trigger.name}"),
            Reference(root="payment", path=("result", "amount"), raw="{payment.result.amount}"),
            Reference(root="each", path=("invoice_id",), raw="{each.invoice_id}"),
        ]

    def test_malformed_braces_ignored(self):
        # Empty braces, internal spaces, trailing dot, unbalanced braces —
        # none of these are valid tokens and none should raise.
        for text in ["{}", "{ }", "{trigger .time}", "{trigger.}", "{", "}", "{{}}", "{a b}"]:
            assert parse_references(text) == [], text

    def test_nested_braces_matches_inner_token(self):
        # {{trigger.time}} — the outer "{" isn't itself part of a valid
        # token, but the inner "{trigger.time}" is found.
        assert parse_references("{{trigger.time}}") == [
            Reference(root="trigger", path=("time",), raw="{trigger.time}")
        ]

    def test_digits_and_underscores_allowed(self):
        assert parse_references("{step_1.field_2}") == [
            Reference(root="step_1", path=("field_2",), raw="{step_1.field_2}")
        ]


# ---------------------------------------------------------------------------
# available_roots
# ---------------------------------------------------------------------------


def _step(id_, output_key=None, role="action", container_step_id=None, params=None):
    return {
        "id": id_,
        "output_key": output_key,
        "role": role,
        "container_step_id": container_step_id,
        "params": params or {},
    }


def _edge(from_id, to_id):
    return {"from_step_id": from_id, "to_step_id": to_id}


class TestAvailableRoots:
    def test_trigger_always_available(self):
        steps = [_step("s1")]
        assert available_roots(steps, [], "s1") == {"trigger"}

    def test_ancestor_output_key_included(self):
        # s1(output_key=fetch) -> s2 -> s3 : fetch available at s3
        steps = [
            _step("s1", output_key="fetch"),
            _step("s2"),
            _step("s3"),
        ]
        edges = [_edge("s1", "s2"), _edge("s2", "s3")]
        assert available_roots(steps, edges, "s3") == {"trigger", "fetch"}

    def test_direct_ancestor_output_key_included(self):
        steps = [_step("s1", output_key="fetch"), _step("s2")]
        edges = [_edge("s1", "s2")]
        assert available_roots(steps, edges, "s2") == {"trigger", "fetch"}

    def test_non_ancestor_output_key_excluded(self):
        # s1(output_key=fetch) has NO edge to s2 (disconnected sibling).
        steps = [_step("s1", output_key="fetch"), _step("s2")]
        edges = []
        assert available_roots(steps, edges, "s2") == {"trigger"}

    def test_forward_step_output_key_excluded(self):
        # s1 -> s2(output_key=later): later runs AFTER s1, so it must not be
        # available when resolving s1's own params.
        steps = [_step("s1"), _step("s2", output_key="later")]
        edges = [_edge("s1", "s2")]
        assert available_roots(steps, edges, "s1") == {"trigger"}

    def test_each_available_inside_for_each(self):
        steps = [
            _step("loop1", role="for_each"),
            _step("body1", role="action", container_step_id="loop1"),
        ]
        assert available_roots(steps, [], "body1") == {"trigger", "each"}

    def test_each_excluded_outside_loop(self):
        steps = [_step("s1")]
        assert "each" not in available_roots(steps, [], "s1")

    def test_each_available_in_nested_loop(self):
        steps = [
            _step("outer", role="for_each"),
            _step("inner", role="for_each", container_step_id="outer"),
            _step("body", role="action", container_step_id="inner"),
        ]
        assert available_roots(steps, [], "body") == {"trigger", "each"}

    def test_container_that_isnt_for_each_does_not_grant_each(self):
        # container_step_id pointing at a non-for_each step (shouldn't
        # happen in practice, but the analysis should not add "each").
        steps = [
            _step("c1", role="action"),
            _step("s2", container_step_id="c1"),
        ]
        assert "each" not in available_roots(steps, [], "s2")

    def test_combined_ancestor_and_loop(self):
        steps = [
            _step("trig", output_key=None, role="trigger"),
            _step("loop1", role="for_each"),
            _step("prep", output_key="prep_out", role="action"),
            _step("body1", role="action", container_step_id="loop1"),
        ]
        edges = [_edge("prep", "body1")]
        assert available_roots(steps, edges, "body1") == {"trigger", "each", "prep_out"}


# ---------------------------------------------------------------------------
# validate_automation_references
# ---------------------------------------------------------------------------


class TestValidateAutomationReferences:
    def test_clean_graph_no_issues(self):
        steps = [
            _step("trig", role="trigger", output_key=None, params={"schedule": "daily"}),
            _step(
                "act",
                role="action",
                output_key="fetch",
                params={"instruction": "Use {trigger.time} to fetch data"},
            ),
            _step(
                "del",
                role="delivery",
                output_key=None,
                params={"message": "Result: {fetch.result}"},
            ),
        ]
        edges = [_edge("trig", "act"), _edge("act", "del")]
        assert validate_automation_references(steps, edges) == []

    def test_unknown_reference(self):
        steps = [
            _step("s1", params={"instruction": "Use {nope.thing}"}),
        ]
        issues = validate_automation_references(steps, [])
        assert issues == [
            ReferenceIssue(step_id="s1", raw="{nope.thing}", issue_type="unknown_reference")
        ]

    def test_forward_reference(self):
        # b is a REAL output_key elsewhere in the automation, but s2 (which
        # produces it) is not an ancestor of s3 (no edge s2 -> s3).
        steps = [
            _step("s2", output_key="b"),
            _step("s3", params={"instruction": "{b.x}"}),
        ]
        issues = validate_automation_references(steps, [])
        assert issues == [ReferenceIssue(step_id="s3", raw="{b.x}", issue_type="forward_reference")]

    def test_forward_reference_runs_after(self):
        # s1 -> s2(output_key=later); s1 references {later.x} which hasn't
        # run yet at s1's point in the graph.
        steps = [
            _step("s1", params={"instruction": "{later.x}"}),
            _step("s2", output_key="later"),
        ]
        edges = [_edge("s1", "s2")]
        issues = validate_automation_references(steps, edges)
        assert issues == [
            ReferenceIssue(step_id="s1", raw="{later.x}", issue_type="forward_reference")
        ]

    def test_each_outside_loop(self):
        steps = [_step("s1", params={"instruction": "{each.invoice_id}"})]
        issues = validate_automation_references(steps, [])
        assert issues == [
            ReferenceIssue(step_id="s1", raw="{each.invoice_id}", issue_type="each_outside_loop")
        ]

    def test_each_inside_loop_is_fine(self):
        steps = [
            _step("loop1", role="for_each"),
            _step(
                "body1",
                role="action",
                container_step_id="loop1",
                params={"instruction": "{each.invoice_id}"},
            ),
        ]
        assert validate_automation_references(steps, []) == []

    def test_reserved_output_key_trigger(self):
        steps = [_step("s1", output_key="trigger")]
        issues = validate_automation_references(steps, [])
        assert issues == [
            ReferenceIssue(step_id="s1", raw="trigger", issue_type="reserved_output_key")
        ]

    def test_reserved_output_key_each(self):
        steps = [_step("s1", output_key="each")]
        issues = validate_automation_references(steps, [])
        assert issues == [
            ReferenceIssue(step_id="s1", raw="each", issue_type="reserved_output_key")
        ]

    def test_trigger_root_never_flagged(self):
        steps = [_step("s1", params={"instruction": "{trigger.anything.deep}"})]
        assert validate_automation_references(steps, []) == []

    def test_multiple_issues_across_steps(self):
        steps = [
            _step("s1", output_key="trigger", params={"instruction": "{each.x} and {nope.y}"}),
        ]
        issues = validate_automation_references(steps, [])
        assert len(issues) == 3
        types = {i.issue_type for i in issues}
        assert types == {"reserved_output_key", "each_outside_loop", "unknown_reference"}

    def test_references_found_in_nested_params(self):
        steps = [
            _step(
                "s1",
                params={"nested": {"list": ["plain text", "{nope.deep}"], "flag": True, "n": 3}},
            ),
        ]
        issues = validate_automation_references(steps, [])
        assert issues == [
            ReferenceIssue(step_id="s1", raw="{nope.deep}", issue_type="unknown_reference")
        ]


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------


class TestResolve:
    def test_dotted_traversal(self):
        namespace = {"trigger": {"time": "09:00"}}
        assert resolve("It is {trigger.time}", namespace) == "It is 09:00"

    def test_nested_dict_traversal(self):
        namespace = {"payment": {"result": {"amount": 42}}}
        assert resolve("Amount: {payment.result.amount}", namespace) == "Amount: 42"

    def test_root_without_path_stringifies_whole_value(self):
        namespace = {"overdue": "yes"}
        assert resolve("{overdue}", namespace) == "yes"

    def test_missing_leaf_resolves_to_empty_string(self):
        namespace = {"trigger": {"time": "09:00"}}
        assert resolve("Value: [{trigger.missing}]", namespace) == "Value: []"

    def test_missing_leaf_on_non_dict_value(self):
        namespace = {"trigger": "not-a-dict"}
        assert resolve("[{trigger.time}]", namespace) == "[]"

    def test_none_leaf_resolves_to_empty_string(self):
        namespace = {"trigger": {"time": None}}
        assert resolve("[{trigger.time}]", namespace) == "[]"

    def test_unknown_root_left_literal(self):
        namespace = {"trigger": {"time": "09:00"}}
        assert (
            resolve("{unknown_root.x} and {trigger.time}", namespace)
            == "{unknown_root.x} and 09:00"
        )

    def test_multiple_tokens_in_one_string(self):
        namespace = {"trigger": {"name": "Ada"}, "fetch": {"count": 7}}
        text = "Hi {trigger.name}, you have {fetch.count} items"
        assert resolve(text, namespace) == "Hi Ada, you have 7 items"

    def test_non_string_scalar_stringified(self):
        namespace = {"fetch": {"count": 7}}
        assert resolve("{fetch.count}", namespace) == "7"

    def test_no_tokens_returns_text_unchanged(self):
        assert resolve("plain text, no tokens", {}) == "plain text, no tokens"
