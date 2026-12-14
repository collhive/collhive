"""Unit tests for the whole-graph validator.

Pure logic — plain Pydantic ``Graph*In`` models + bare (unpersisted)
``AutomationBlock`` ORM instances in, no DB, no HTTP. Every stable issue
code documented in ``backend/automations/graph_validation.py``'s module
docstring gets its own targeted test, plus a clean pass exercising a richer
graph (condition + for_each + fan-in) with zero issues.
"""

from uuid import uuid4

import pytest

from backend.automations.graph_validation import validate_graph
from backend.db.constants import AutomationBlockKind, StepRole
from backend.db.models.automations import AutomationBlock
from backend.schemas.automations import GraphEdgeIn, GraphPathIn, GraphStepIn

# ---------------------------------------------------------------------------
# Builders — plain, unpersisted objects; no DB session involved anywhere.
# ---------------------------------------------------------------------------


def _block(kind: str, subtype: str = "x") -> AutomationBlock:
    return AutomationBlock(
        id=uuid4(),
        kind=kind,
        subtype=subtype,
        display_name="Block",
        config={},
        parameter_schema={},
        caps={},
        enabled=True,
    )


def _step(
    step_id,
    block_id,
    role: str,
    *,
    position: int = 0,
    params: dict | None = None,
    output_key: str | None = None,
    container_step_id=None,
) -> GraphStepIn:
    if params is None and role == StepRole.TRIGGER:
        # Default every trigger-role step (built against a trigger/scheduled
        # block in every fixture in this file) to a well-formed schedule so
        # tests targeting OTHER rules don't spuriously trip the
        # "missing_trigger_schedule" rider — tests that specifically
        # exercise trigger-schedule validation pass explicit params (see
        # TestTriggerSchedule below), which this default never overrides.
        params = {"cron": "0 8 * * *"}
    return GraphStepIn(
        id=step_id,
        block_id=block_id,
        role=role,
        position=position,
        params=params or {},
        output_key=output_key,
        container_step_id=container_step_id,
    )


def _edge(from_id, to_id, outcome_key: str | None = None) -> GraphEdgeIn:
    return GraphEdgeIn(from_step_id=from_id, to_step_id=to_id, outcome_key=outcome_key)


def _path(
    condition_step_id,
    outcome_key: str,
    when: str,
    *,
    path_id=None,
    name: str = "Path",
    color: str = "#d9b878",
) -> GraphPathIn:
    return GraphPathIn(
        id=path_id or uuid4(),
        condition_step_id=condition_step_id,
        outcome_key=outcome_key,
        name=name,
        color=color,
        when=when,
    )


def _codes(issues) -> set[str]:
    return {i.code for i in issues}


# A minimal, valid trigger->action->delivery chain, reused as a base by most
# single-rule-violation tests below (each test perturbs exactly one thing).
def _linear_graph():
    trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
    action_block = _block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = _block(AutomationBlockKind.DELIVERY, "chat")

    t, a, d = uuid4(), uuid4(), uuid4()
    steps = [
        _step(t, trigger_block.id, StepRole.TRIGGER),
        _step(a, action_block.id, StepRole.ACTION),
        _step(d, delivery_block.id, StepRole.DELIVERY),
    ]
    edges = [_edge(t, a), _edge(a, d)]
    blocks_by_id = {b.id: b for b in (trigger_block, action_block, delivery_block)}
    return steps, edges, blocks_by_id, (t, a, d)


class TestCleanGraphs:
    def test_linear_graph_is_clean(self):
        steps, edges, blocks_by_id, _ids = _linear_graph()
        assert validate_graph(steps, edges, [], blocks_by_id) == []

    def test_richer_graph_condition_for_each_fan_in_is_clean(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        condition_block = _block(AutomationBlockKind.CONDITION, "expression")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        delivery_block = _block(AutomationBlockKind.DELIVERY, "chat")
        blocks_by_id = {
            b.id: b
            for b in (trigger_block, condition_block, for_each_block, action_block, delivery_block)
        }

        trigger, cond, loop, body1, body2, delivery = (
            uuid4(),
            uuid4(),
            uuid4(),
            uuid4(),
            uuid4(),
            uuid4(),
        )
        steps = [
            _step(trigger, trigger_block.id, StepRole.TRIGGER),
            _step(
                cond,
                condition_block.id,
                StepRole.CONDITION,
                params={"left_ref": "{trigger.count}", "operator": "gt", "right": "0"},
            ),
            _step(
                loop,
                for_each_block.id,
                StepRole.FOR_EACH,
                params={"list_ref": "{trigger.items}"},
                output_key="loop",
            ),
            _step(
                body1,
                action_block.id,
                StepRole.ACTION,
                container_step_id=loop,
                output_key="body1",
            ),
            _step(
                body2,
                action_block.id,
                StepRole.ACTION,
                container_step_id=loop,
                output_key="body2",
            ),
            _step(delivery, delivery_block.id, StepRole.DELIVERY),
        ]
        # The loop's aggregated per-iteration result reaches delivery via an
        # edge from the LOOP STEP ITSELF, not from individual body members —
        # a body member's own edges never leave its container in the engine's
        # dispatch model (see edge_crosses_loop_boundary's test below for the
        # negative case).
        edges = [
            _edge(trigger, cond),
            _edge(cond, loop, "yes"),
            _edge(loop, delivery),
        ]
        paths = [_path(cond, "yes", "true"), _path(cond, "no", "false")]

        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert issues == []


class TestGraphShape:
    def test_unknown_block(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        bogus_block_id = uuid4()
        steps = [s if s.id != a else _step(a, bogus_block_id, StepRole.ACTION) for s in steps]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "unknown_block" in _codes(issues)

    def test_role_block_kind_mismatch(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [s if s.id != a else _step(a, action_block_id, StepRole.DELIVERY) for s in steps]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "role_block_kind_mismatch" in _codes(issues)

    def test_invalid_role(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [s if s.id != a else _step(a, action_block_id, "bogus_role") for s in steps]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_role" in _codes(issues)

    def test_dangling_edge_endpoint(self):
        steps, edges, blocks_by_id, (t, a, _d) = _linear_graph()
        edges = [_edge(t, a), _edge(a, uuid4())]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "dangling_edge_endpoint" in _codes(issues)

    def test_edge_self_loop(self):
        steps, edges, blocks_by_id, (t, a, _d) = _linear_graph()
        edges = [_edge(t, a), _edge(a, a)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "edge_self_loop" in _codes(issues)

    def test_cycle_detected(self):
        steps, edges, blocks_by_id, (t, a, d) = _linear_graph()
        edges = [_edge(t, a), _edge(a, d), _edge(d, a)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "cycle_detected" in _codes(issues)

    def test_step_not_reachable(self):
        steps, edges, blocks_by_id, _ids = _linear_graph()
        orphan_block = _block(AutomationBlockKind.ACTION, "ai_step")
        blocks_by_id[orphan_block.id] = orphan_block
        orphan = _step(uuid4(), orphan_block.id, StepRole.ACTION)
        steps = [*steps, orphan]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        matches = [i for i in issues if i.code == "step_not_reachable"]
        assert matches and matches[0].step_id == orphan.id

    def test_no_trigger_step(self):
        """Zero trigger-role steps must 422 — nothing
        would ever run this automation."""
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        steps = [s for s in steps if s.id != t]
        edges = [e for e in edges if e.from_step_id != t]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "no_trigger_step" in _codes(issues)

    def test_no_runnable_steps(self):
        """A trigger with nothing after it must 422."""
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        blocks_by_id = {trigger_block.id: trigger_block}
        steps = [_step(uuid4(), trigger_block.id, StepRole.TRIGGER)]
        issues = validate_graph(steps, [], [], blocks_by_id)
        assert "no_runnable_steps" in _codes(issues)

    def test_trigger_with_a_runnable_step_is_not_flagged(self):
        """Control case: the ordinary linear graph must not trip either
        new rule."""
        steps, edges, blocks_by_id, _ids = _linear_graph()
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "no_trigger_step" not in _codes(issues)
        assert "no_runnable_steps" not in _codes(issues)

    def test_duplicate_edge(self):
        """The exact same (from, to, outcome_key) edge
        appearing twice must 422 — would otherwise hit
        ``uq_automation_edges_from_to_outcome`` as a raw IntegrityError."""
        steps, edges, blocks_by_id, (t, a, _d) = _linear_graph()
        edges = [_edge(t, a), _edge(t, a)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "duplicate_edge" in _codes(issues)


class TestOutputKey:
    def test_invalid_output_key_slug(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s if s.id != a else _step(a, action_block_id, StepRole.ACTION, output_key="not a slug!")
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_output_key_slug" in _codes(issues)

    def test_invalid_output_key_slug_reserved_name(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s if s.id != a else _step(a, action_block_id, StepRole.ACTION, output_key="trigger")
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_output_key_slug" in _codes(issues)

    def test_duplicate_output_key(self):
        steps, edges, blocks_by_id, (t, a, d) = _linear_graph()
        steps = [
            _step(s.id, s.block_id, s.role, output_key="dup") if s.id in (t, a) else s
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        dup_step_ids = {i.step_id for i in issues if i.code == "duplicate_output_key"}
        assert dup_step_ids == {t, a}

    def test_missing_output_key_fan_in_source(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        delivery_block = _block(AutomationBlockKind.DELIVERY, "chat")
        blocks_by_id = {b.id: b for b in (trigger_block, action_block, delivery_block)}
        t, a1, a2, d = uuid4(), uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(a1, action_block.id, StepRole.ACTION),
            _step(a2, action_block.id, StepRole.ACTION),
            _step(d, delivery_block.id, StepRole.DELIVERY),
        ]
        edges = [_edge(t, a1), _edge(t, a2), _edge(a1, d), _edge(a2, d)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        offenders = {i.step_id for i in issues if i.code == "missing_output_key_fan_in_source"}
        assert offenders == {a1, a2}

    def test_missing_output_key_loop_sink(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block, action_block)}
        t, loop, s1, s2 = uuid4(), uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(loop, for_each_block.id, StepRole.FOR_EACH, params={"list_ref": "{trigger.x}"}),
            _step(s1, action_block.id, StepRole.ACTION, container_step_id=loop),
            _step(s2, action_block.id, StepRole.ACTION, container_step_id=loop),
        ]
        # No edges connecting s1/s2 to each other -> both are sinks (2 sinks).
        edges = [_edge(t, loop)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        offenders = {i.step_id for i in issues if i.code == "missing_output_key_loop_sink"}
        assert offenders == {s1, s2}


class TestReferenceValidation:
    def test_unknown_reference(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s
            if s.id != a
            else _step(a, action_block_id, StepRole.ACTION, params={"instruction": "{bogus.thing}"})
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "unknown_reference" in _codes(issues)

    def test_forward_reference(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        blocks_by_id = {b.id: b for b in (trigger_block, action_block)}
        t, a, b = uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(a, action_block.id, StepRole.ACTION, params={"x": "{b.output}"}),
            _step(b, action_block.id, StepRole.ACTION, output_key="b"),
        ]
        # `a` references `b`'s output but `b` is NOT an ancestor of `a` (they
        # are unconnected siblings off the trigger).
        edges = [_edge(t, a), _edge(t, b)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "forward_reference" in _codes(issues)

    def test_each_outside_loop(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s
            if s.id != a
            else _step(a, action_block_id, StepRole.ACTION, params={"x": "{each.item}"})
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "each_outside_loop" in _codes(issues)

    def test_reserved_output_key(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s if s.id != a else _step(a, action_block_id, StepRole.ACTION, output_key="each")
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "reserved_output_key" in _codes(issues)


class TestConditionSteps:
    def _condition_graph(self, params: dict):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        condition_block = _block(AutomationBlockKind.CONDITION, "expression")
        blocks_by_id = {b.id: b for b in (trigger_block, condition_block)}
        t, c = uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(c, condition_block.id, StepRole.CONDITION, params=params),
        ]
        edges = [_edge(t, c)]
        return steps, edges, blocks_by_id, c

    def test_missing_condition_left_ref(self):
        steps, edges, blocks_by_id, _c = self._condition_graph({"operator": "gt", "right": "0"})
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "missing_condition_left_ref" in _codes(issues)

    def test_invalid_condition_operator(self):
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "regex_bomb", "right": "0"}
        )
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_condition_operator" in _codes(issues)

    def test_missing_condition_right(self):
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt"}
        )
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "missing_condition_right" in _codes(issues)

    def test_is_empty_operator_does_not_require_right(self):
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "is_empty"}
        )
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "missing_condition_right" not in _codes(issues)

    def test_invalid_condition_regex(self):
        """A literal `matches` pattern RE2 can't compile
        (a lookbehind — RE2 is linear-time, no backtracking, so it rejects
        backreferences/lookaround by design) must 422 at save time."""
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "matches", "right": "(?<=foo)bar"}
        )
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_condition_regex" in _codes(issues)

    def test_valid_condition_regex_passes(self):
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "matches", "right": "^bar[0-9]+$"}
        )
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_condition_regex" not in _codes(issues)

    def test_condition_regex_with_reference_right_skips_static_check(self):
        """A `right` containing a `{ref}` token resolves at RUN time — its
        final pattern text isn't known here, so it must be skipped rather
        than flagged (or wrongly passed) as a static pattern."""
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "matches", "right": "{trigger.pattern}"}
        )
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_condition_regex" not in _codes(issues)

    def test_missing_true_path(self):
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [_path(c, "no", "false")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "missing_true_path" in _codes(issues)

    def test_true_path_only_is_valid(self):
        """The 'notify only when X' shape — false is genuinely optional."""
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [_path(c, "yes", "true")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert issues == []

    def test_too_many_paths(self):
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [
            _path(c, "a", "true"),
            _path(c, "b", "false"),
            _path(c, "c", "true"),
        ]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "too_many_paths" in _codes(issues)

    def test_duplicate_path_when(self):
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [_path(c, "a", "true"), _path(c, "b", "true")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "duplicate_path_when" in _codes(issues)

    def test_invalid_path_when(self):
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [_path(c, "a", "maybe")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "invalid_path_when" in _codes(issues)

    def test_duplicate_path_outcome_key(self):
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [_path(c, "same", "true"), _path(c, "same", "false")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "duplicate_path_outcome_key" in _codes(issues)

    def test_path_condition_step_invalid_unknown_step(self):
        steps, edges, blocks_by_id, _c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        paths = [_path(uuid4(), "a", "true")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "path_condition_step_invalid" in _codes(issues)

    def test_path_condition_step_invalid_wrong_role(self):
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        paths = [_path(t, "a", "true")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "path_condition_step_invalid" in _codes(issues)

    def test_labelled_edge_not_from_condition(self):
        steps, edges, blocks_by_id, (t, a, d) = _linear_graph()
        edges = [_edge(t, a), _edge(a, d, "yes")]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "labelled_edge_not_from_condition" in _codes(issues)

    def test_edge_outcome_key_unknown(self):
        steps, edges, blocks_by_id, c = self._condition_graph(
            {"left_ref": "{trigger.x}", "operator": "gt", "right": "0"}
        )
        delivery_block = _block(AutomationBlockKind.DELIVERY, "chat")
        blocks_by_id[delivery_block.id] = delivery_block
        d = uuid4()
        steps = [*steps, _step(d, delivery_block.id, StepRole.DELIVERY)]
        edges = [*edges, _edge(c, d, "not_a_real_outcome")]
        paths = [_path(c, "yes", "true")]
        issues = validate_graph(steps, edges, paths, blocks_by_id)
        assert "edge_outcome_key_unknown" in _codes(issues)


class TestForEach:
    def test_missing_for_each_list_ref(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block)}
        t, loop = uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(loop, for_each_block.id, StepRole.FOR_EACH, params={}),
        ]
        edges = [_edge(t, loop)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "missing_for_each_list_ref" in _codes(issues)

    def test_invalid_item_cap(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block)}
        t, loop = uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(
                loop,
                for_each_block.id,
                StepRole.FOR_EACH,
                params={"list_ref": "{trigger.items}", "item_cap": "not-a-number"},
            ),
        ]
        edges = [_edge(t, loop)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_item_cap" in _codes(issues)

    def test_nested_for_each(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block)}
        t, outer, inner = uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(outer, for_each_block.id, StepRole.FOR_EACH, params={"list_ref": "{trigger.a}"}),
            _step(
                inner,
                for_each_block.id,
                StepRole.FOR_EACH,
                params={"list_ref": "{trigger.b}"},
                container_step_id=outer,
            ),
        ]
        edges = [_edge(t, outer)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "nested_for_each" in _codes(issues)

    def test_containment_cycle(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block)}
        t, x, y = uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(
                x,
                for_each_block.id,
                StepRole.FOR_EACH,
                params={"list_ref": "{trigger.a}"},
                container_step_id=y,
            ),
            _step(
                y,
                for_each_block.id,
                StepRole.FOR_EACH,
                params={"list_ref": "{trigger.b}"},
                container_step_id=x,
            ),
        ]
        edges = [_edge(t, x)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "containment_cycle" in _codes(issues)

    def test_invalid_container_reference_unknown_step(self):
        steps, edges, blocks_by_id, (_t, a, _d) = _linear_graph()
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s
            if s.id != a
            else _step(a, action_block_id, StepRole.ACTION, container_step_id=uuid4())
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_container_reference" in _codes(issues)

    def test_invalid_container_reference_wrong_role(self):
        steps, edges, blocks_by_id, (t, a, _d) = _linear_graph()
        # `a`'s container points at the trigger step, which is not for_each.
        action_block_id = next(s.block_id for s in steps if s.id == a)
        steps = [
            s if s.id != a else _step(a, action_block_id, StepRole.ACTION, container_step_id=t)
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_container_reference" in _codes(issues)

    def test_trigger_step_cannot_be_contained(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block)}
        loop = uuid4()
        t = uuid4()
        steps = [
            _step(loop, for_each_block.id, StepRole.FOR_EACH, params={"list_ref": "{trigger.a}"}),
            _step(t, trigger_block.id, StepRole.TRIGGER, container_step_id=loop),
        ]
        edges: list[GraphEdgeIn] = []
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "trigger_step_cannot_be_contained" in _codes(issues)

    def test_edge_crosses_loop_boundary(self):
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block, action_block)}
        t, loop, body, outside = uuid4(), uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(loop, for_each_block.id, StepRole.FOR_EACH, params={"list_ref": "{trigger.a}"}),
            _step(body, action_block.id, StepRole.ACTION, container_step_id=loop),
            _step(outside, action_block.id, StepRole.ACTION),
        ]
        # `body` -> `outside` escapes the loop body without going through
        # the loop node itself.
        edges = [_edge(t, loop), _edge(body, outside)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "edge_crosses_loop_boundary" in _codes(issues)

    def test_edge_from_own_loop_node_into_body_is_allowed(self):
        """loop -> body (the loop step fanning out into its own body) is the
        one legitimate loop-boundary-crossing shape."""
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block, action_block)}
        t, loop, body = uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(loop, for_each_block.id, StepRole.FOR_EACH, params={"list_ref": "{trigger.a}"}),
            _step(body, action_block.id, StepRole.ACTION, container_step_id=loop),
        ]
        edges = [_edge(t, loop), _edge(loop, body)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "edge_crosses_loop_boundary" not in _codes(issues)

    def test_edge_from_body_back_to_own_loop_node_is_rejected(self):
        """Body -> loop (an edge from inside the body
        back to the loop step itself) reads like the mirror image of the
        allowed loop -> body shape above, but the engine does NOT tolerate
        it (``graph_runner._run_for_each_loop`` classifies it as a nested
        loop and raises at runtime) — so the validator must reject it too,
        asymmetrically from the loop -> body case."""
        trigger_block = _block(AutomationBlockKind.TRIGGER, "scheduled")
        for_each_block = _block(AutomationBlockKind.FOR_EACH, "for_each")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        blocks_by_id = {b.id: b for b in (trigger_block, for_each_block, action_block)}
        t, loop, body = uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER),
            _step(loop, for_each_block.id, StepRole.FOR_EACH, params={"list_ref": "{trigger.a}"}),
            _step(body, action_block.id, StepRole.ACTION, container_step_id=loop),
        ]
        edges = [_edge(t, loop), _edge(body, loop)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "edge_crosses_loop_boundary" in _codes(issues)


class TestTriggerSchedule:
    """The trigger-schedule rider — closes the ledgered ``int("")`` class (see
    the module docstring's trigger/scheduled rule table entry: an
    empty-string ``interval_seconds`` silently shadowed a valid
    ``cron`` and landed on the scheduler's 60-second poll floor)."""

    def test_missing_trigger_schedule(self):
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        trigger_block_id = next(s.block_id for s in steps if s.id == t)
        steps = [
            s if s.id != t else _step(t, trigger_block_id, StepRole.TRIGGER, params={})
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "missing_trigger_schedule" in _codes(issues)

    def test_invalid_interval_seconds_empty_string(self):
        """The exact production bug: a form field cleared to "" instead of
        the key being removed."""
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        trigger_block_id = next(s.block_id for s in steps if s.id == t)
        steps = [
            s
            if s.id != t
            else _step(t, trigger_block_id, StepRole.TRIGGER, params={"interval_seconds": ""})
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_trigger_schedule" in _codes(issues)

    def test_invalid_interval_seconds_garbage(self):
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        trigger_block_id = next(s.block_id for s in steps if s.id == t)
        steps = [
            s
            if s.id != t
            else _step(t, trigger_block_id, StepRole.TRIGGER, params={"interval_seconds": "soon"})
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        assert "invalid_trigger_schedule" in _codes(issues)

    @staticmethod
    def _issues_with(params: dict):
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        trigger_block_id = next(s.block_id for s in steps if s.id == t)
        steps = [
            s if s.id != t else _step(t, trigger_block_id, StepRole.TRIGGER, params=params)
            for s in steps
        ]
        return validate_graph(steps, edges, [], blocks_by_id)

    def test_invalid_interval_seconds_shadows_a_valid_cron(self):
        """Mirrors scheduler._compute_next_run_at's own precedence exactly
        (interval_seconds wins over cron) — a garbage interval_seconds is
        flagged even when cron is well-formed."""
        issues = self._issues_with({"interval_seconds": "", "cron": "0 8 * * *"})
        assert "invalid_trigger_schedule" in _codes(issues)

    @pytest.mark.parametrize(
        "cron",
        ["not-a-cron", "0 25 * * *", "60 7 * * *", "0 0 30 2 *", "* * * *", "", "@daily"],
    )
    def test_invalid_cron_rejected(self, cron):
        issues = self._issues_with({"cron": cron})
        codes = _codes(issues)
        assert "invalid_trigger_schedule" in codes or "missing_trigger_schedule" in codes
        assert "cron" in next(i.message for i in issues if i.code.endswith("trigger_schedule"))

    def test_unknown_timezone_rejected(self):
        issues = self._issues_with({"cron": "0 8 * * *", "timezone": "Mars/Olympus"})
        assert "invalid_trigger_schedule" in _codes(issues)

    def test_timezone_without_cron_rejected(self):
        issues = self._issues_with({"interval_seconds": 300, "timezone": "Europe/Berlin"})
        assert "invalid_trigger_schedule" in _codes(issues)

    def test_daily_at_is_refused_and_the_message_names_cron(self):
        issues = self._issues_with({"daily_at": "08:00"})
        bad = [i for i in issues if i.code == "invalid_trigger_schedule"]
        assert bad
        assert "cron" in bad[0].message

    def test_daily_at_refused_even_beside_a_valid_interval(self):
        issues = self._issues_with({"interval_seconds": 300, "daily_at": "08:00"})
        assert "invalid_trigger_schedule" in _codes(issues)

    def test_null_daily_at_key_is_ignored(self):
        issues = self._issues_with({"interval_seconds": 300, "daily_at": None})
        assert "invalid_trigger_schedule" not in _codes(issues)

    @pytest.mark.parametrize(
        "params",
        [
            {"cron": "0 8 * * *"},
            {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"},
            {"cron": "30 8 * * 1-5", "timezone": "America/New_York"},
            {"cron": "0 0 1 * *", "timezone": "UTC"},
            {"interval_seconds": 300, "cron": None, "timezone": None, "jitter_seconds": None},
        ],
    )
    def test_valid_schedules_pass(self, params):
        codes = _codes(self._issues_with(params))
        assert "invalid_trigger_schedule" not in codes
        assert "missing_trigger_schedule" not in codes

    def test_valid_interval_seconds_only_passes(self):
        """Legitimate shape: interval-only."""
        steps, edges, blocks_by_id, (t, _a, _d) = _linear_graph()
        trigger_block_id = next(s.block_id for s in steps if s.id == t)
        steps = [
            s
            if s.id != t
            else _step(t, trigger_block_id, StepRole.TRIGGER, params={"interval_seconds": 300})
            for s in steps
        ]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        codes = _codes(issues)
        assert "invalid_trigger_schedule" not in codes
        assert "missing_trigger_schedule" not in codes

    def test_webhook_trigger_is_untouched_by_this_rule(self):
        """A webhook trigger carries no schedule keys at all — the rule
        must not fire regardless of params."""
        trigger_block = _block(AutomationBlockKind.TRIGGER, "webhook")
        action_block = _block(AutomationBlockKind.ACTION, "ai_step")
        delivery_block = _block(AutomationBlockKind.DELIVERY, "chat")
        blocks_by_id = {b.id: b for b in (trigger_block, action_block, delivery_block)}
        t, a, d = uuid4(), uuid4(), uuid4()
        steps = [
            _step(t, trigger_block.id, StepRole.TRIGGER, params={}),
            _step(a, action_block.id, StepRole.ACTION),
            _step(d, delivery_block.id, StepRole.DELIVERY),
        ]
        edges = [_edge(t, a), _edge(a, d)]
        issues = validate_graph(steps, edges, [], blocks_by_id)
        codes = _codes(issues)
        assert "invalid_trigger_schedule" not in codes
        assert "missing_trigger_schedule" not in codes
