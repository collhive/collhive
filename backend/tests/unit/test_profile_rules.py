"""Pure ``ProfileRules`` evaluation — no DB.

The integration matrix (``test_security_profile_gate.py``) and drift tests
(``test_security_profile_drift.py``) drive these rules through the real
gate; this pins the value object's own edge cases."""

from uuid import uuid4

from backend.rbac.profile_rules import ProfileRules, ProfileWarning

S, T = uuid4(), uuid4()


def _rules(**kw) -> ProfileRules:
    return ProfileRules(profile_id=uuid4(), profile_name="P", **kw)


def test_empty_profile_denies_nothing():
    rules = _rules()
    assert not rules.denies_tool(S, "anything")
    assert not rules.denies_any([(S, "anything")])
    assert rules.warnings() == []


def test_whitelist_mode_is_the_flag_never_the_row_count():
    """An EMPTY list in whitelist mode denies every
    server (its last allow row may have cascaded away with its target) —
    and allow rows with the flag off narrow nothing."""
    empty = _rules(restrict_servers=True)
    assert empty.denies_server(S)
    assert empty.denies_tool(S, "a")
    assert [(w.kind, w.list_kind) for w in empty.warnings()] == [
        ("allow_list_empty", "servers"),
    ]
    off = _rules(server_allow=frozenset({S}))
    assert not off.denies_server(T)
    assert off.warnings() == []


def test_tool_allow_list_is_scoped_to_its_server_and_strict():
    rules = _rules(
        tool_allow={S: frozenset({"a"})},
        manifests={S: frozenset({"a", "b"})},
    )
    assert not rules.denies_tool(S, "a")
    assert rules.denies_tool(S, "b")
    assert not rules.denies_tool(T, "anything")  # other servers untouched
    gone = _rules(tool_allow={S: frozenset({"a"})}, manifests={S: frozenset({"b"})})
    assert gone.denies_tool(S, "a")  # listed but no longer in the manifest


def test_server_deny_beats_a_tool_allow_entry():
    rules = _rules(
        server_deny=frozenset({S}),
        tool_allow={S: frozenset({"a"})},
        manifests={S: frozenset({"a"})},
    )
    assert rules.denies_tool(S, "a")


def test_denies_any_is_over_the_tools_only():
    rules = _rules(tool_deny=frozenset({(S, "a")}), manifests={S: frozenset({"a"})})
    assert not rules.denies_any([])
    assert not rules.denies_any([(S, "b")])
    assert rules.denies_any([(S, "b"), (S, "a")])
    assert rules.denied_tools([(S, "a"), (S, "b")]) == frozenset({(S, "a")})


def test_warnings_deny_first_then_allow_sorted():
    rules = _rules(
        tool_deny=frozenset({(S, "zz"), (S, "live")}),
        tool_allow={T: frozenset({"b", "a"})},
        manifests={S: frozenset({"live"}), T: frozenset()},
    )
    assert rules.warnings() == [
        ProfileWarning("unresolvable_deny", S, "zz"),
        ProfileWarning("allow_not_in_manifest", T, "a"),
        ProfileWarning("allow_not_in_manifest", T, "b"),
    ]
