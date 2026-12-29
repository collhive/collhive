"""A workspace's site allowlist, at the egress layer: the public-only allowlist rule, its wire
form (and the fail-closed reading of a key the reader does not know), the proxy's refusal report
and the proxy counting what a keyed rule refuses."""

from __future__ import annotations

import asyncio
import json
from ipaddress import ip_address, ip_network

import pytest

from backend.constants import (
    EGRESS_REPORT_MAX_HOSTS,
    EGRESS_REPORT_MAX_KEYS,
    EGRESS_REPORTS_FILE_MAX_BYTES,
    EGRESS_RULES_FILE_MAX_BYTES,
)
from backend.egress_proxy.refusal_report import RefusalReport
from backend.egress_proxy.rules_file import (
    RulesDocument,
    parse_document,
    serialise_document,
)
from backend.egress_proxy.sandbox_rules import (
    PUBLIC_ONLY_MESSAGE,
    Access,
    EgressRule,
    HostEntry,
    IpEntry,
    RuleError,
    allowlist_rule,
    parse_public_entry,
    public_web_rule,
    rule_from_json,
)
from backend.tests.unit.test_egress_proxy import (
    PUBLIC_A,
    Connector,
    Resolver,
    StaticRules,
    _capture,  # noqa: F401 - autouse fixture
    _echo_server,
    _proxy,
    _send,
    _status,
)

# --- the entry grammar of a workspace -----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("example.com", "example.com"),
        ("  Example.COM ", "example.com"),
        ("*.Example.com", "*.example.com"),
        ("bücher.example", "xn--bcher-kva.example"),
    ],
)
def test_a_workspace_entry_is_a_host_or_a_one_level_wildcard(raw, canonical):
    assert str(parse_public_entry(raw)) == canonical


@pytest.mark.parametrize(
    "raw",
    [
        "example.com:443",
        "example.com:8443",
        "*.example.com:443",
        "10.0.0.5",
        "10.0.0.5:80",
        "93.184.216.34",
        "[::1]:80",
        "[fd00::5]:445",
        "::1",
        "0x7f.1",
        "127.1",
    ],
)
def test_a_workspace_refuses_a_port_and_any_ip_literal_in_every_form(raw):
    with pytest.raises(RuleError, match="a workspace reaches public sites only") as caught:
        parse_public_entry(raw)
    assert PUBLIC_ONLY_MESSAGE in str(caught.value)
    assert raw.strip() in str(caught.value)  # it names the entry


@pytest.mark.parametrize("raw", ["", "a b", "a.com/path", "*", "*.*.a.com", "a*.com"])
def test_a_workspace_entry_outside_the_grammar_keeps_the_grammars_own_refusal(raw):
    with pytest.raises(RuleError):
        parse_public_entry(raw)


def test_a_public_only_rule_is_bounded_and_deduplicated():
    rule = allowlist_rule(["A.example", "a.example", "*.a.example"], public_only=True)
    assert [str(e) for e in rule.entries] == ["a.example", "*.a.example"]
    with pytest.raises(RuleError):
        allowlist_rule([], public_only=True)
    with pytest.raises(RuleError, match="public sites only"):
        allowlist_rule(["a.example", "db.corp:5432"], public_only=True)


# --- what a public-only rule grants ---------------------------------------------------------


def test_a_public_only_allowlist_matches_a_wildcard_as_a_service_rule_does():
    workspace = allowlist_rule(["*.x.test", "y.test"], public_only=True)
    service = allowlist_rule(["*.x.test", "y.test"])
    for host in ("a.x.test", "x.test", "a.b.x.test", "y.test", "z.y.test", "other.test"):
        for port in (80, 443, 8443):
            assert workspace.access(host, port) == service.access(host, port), (host, port)
    assert workspace.access("a.x.test", 443) == Access(public_only=True)


@pytest.mark.parametrize(
    ("host", "port"),
    [("db.corp", 5432), ("db.corp", 443), ("10.20.30.40", 5432), ("93.184.216.34", 443)],
)
def test_a_crafted_public_only_rule_never_grants_an_explicit_or_private_destination(host, port):
    # Not built through the parser: a rule a tampered label or file could carry.
    crafted = EgressRule(
        "allowlist",
        (
            HostEntry("db.corp", port=5432),
            IpEntry(ip_address("10.20.30.40"), 5432),
            IpEntry(ip_address("93.184.216.34"), 443),
        ),
        public_only=True,
    )
    assert crafted.access(host, port) is None


def test_a_crafted_public_only_rule_still_grants_a_plain_name_the_public_bar_only():
    crafted = EgressRule(
        "allowlist", (HostEntry("db.corp", port=5432), HostEntry("a.test")), public_only=True
    )
    assert crafted.access("a.test", 443) == Access(public_only=True)
    assert crafted.access("db.corp", 5432) is None


# --- the wire form ---------------------------------------------------------------------------


def test_a_rule_without_the_new_keys_is_byte_for_byte_what_it_was():
    assert allowlist_rule(["a.example", "db.corp:5432"]).to_json() == {
        "kind": "allowlist",
        "entries": ["a.example", "db.corp:5432"],
    }
    assert public_web_rule().to_json() == {"kind": "public_web"}
    content = serialise_document(
        [], {"10.213.0.8/29": public_web_rule(), "10.213.0.16/29": allowlist_rule(["a.example"])}
    )
    assert content == (
        b'{"version":1,"denied_networks":[],"rules":{"10.213.0.16/29":'
        b'{"kind":"allowlist","entries":["a.example"]},"10.213.0.8/29":{"kind":"public_web"}}}'
    )


def test_public_only_and_report_key_round_trip():
    rule = allowlist_rule(["*.a.example"], public_only=True, report_key="env-1")
    assert rule.to_json() == {
        "kind": "allowlist",
        "entries": ["*.a.example"],
        "public_only": True,
        "report_key": "env-1",
    }
    assert rule_from_json(rule.to_json()) == rule
    keyed_only = allowlist_rule(["db.corp:5432"], report_key="svc_1")
    assert rule_from_json(keyed_only.to_json()) == keyed_only
    document = parse_document(serialise_document([], {"10.213.0.8/29": rule}))
    assert document.rule_for("10.213.0.9") == rule


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "allowlist", "entries": ["a.test"], "public_only": False},
        {"kind": "allowlist", "entries": ["a.test"], "public_only": "yes"},
        {"kind": "allowlist", "entries": ["a.test"], "report_key": ""},
        {"kind": "allowlist", "entries": ["a.test"], "report_key": "a/b"},
        {"kind": "allowlist", "entries": ["a.test"], "report_key": "x" * 65},
        {"kind": "allowlist", "entries": ["a.test"], "report_key": 7},
        {"kind": "allowlist", "entries": ["a.test"], "public_only": True, "future_key": 1},
        {"kind": "allowlist", "entries": ["a.test"], "something_else": True},
        {"kind": "allowlist", "entries": ["db.corp:5432"], "public_only": True},
        {"kind": "allowlist", "entries": ["10.0.0.1:80"], "public_only": True},
        {"kind": "public_web", "report_key": "k"},
        {"kind": "public_web", "public_only": True},
    ],
)
def test_an_unknown_key_or_a_bad_value_is_refused_never_ignored(bad):
    # The reader of an old version refuses the rule the same way: a restriction it cannot read
    # must never be read as a plain allowlist.
    with pytest.raises(RuleError):
        rule_from_json(bad)


def test_a_document_holding_such_a_rule_is_invalid_as_a_whole():
    content = json.dumps(
        {
            "version": 1,
            "denied_networks": [],
            "rules": {"10.213.0.8/29": {"kind": "allowlist", "entries": ["a.test"], "next": 1}},
        }
    )
    with pytest.raises(RuleError):
        parse_document(content)


def test_a_full_size_keyed_document_still_fits_the_file_cap():
    rule = allowlist_rule(
        [f"{'a' * 60}.{'b' * 60}.{'c' * 60}.{i:04d}.example" for i in range(64)],
        public_only=True,
        report_key="k" * 64,
    )
    content = serialise_document(
        [], {f"10.213.{i // 32}.{(i % 32) * 8}/29": rule for i in range(1)}
    )
    assert len(content) < EGRESS_RULES_FILE_MAX_BYTES


# --- the refusal report ----------------------------------------------------------------------


class Clock:
    def __init__(self, now: float = 1_800_000_000) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _read(path):
    return json.loads(path.read_bytes())


def test_refusals_are_counted_per_key_and_host(tmp_path):
    clock = Clock()
    report = RefusalReport(tmp_path / "r.json", clock=clock)
    report.record("env-a", "CDN.example.com")
    clock.now += 5
    report.record("env-a", "cdn.example.com")
    report.record("env-a", "fonts.example.net")
    report.record("env-b", "cdn.example.com")
    assert report.flush() is True
    assert _read(tmp_path / "r.json") == {
        "version": 1,
        "refusals": {
            "env-a": {
                "cdn.example.com": {
                    "count": 2,
                    "first_seen": 1_800_000_000,
                    "last_seen": 1_800_000_005,
                },
                "fonts.example.net": {
                    "count": 1,
                    "first_seen": 1_800_000_005,
                    "last_seen": 1_800_000_005,
                },
            },
            "env-b": {
                "cdn.example.com": {
                    "count": 1,
                    "first_seen": 1_800_000_005,
                    "last_seen": 1_800_000_005,
                }
            },
        },
    }


@pytest.mark.parametrize("host", ["10.0.0.5", "0x7f.1", "::1", "[::1]", "a b", "", "x" * 300])
def test_only_a_plain_host_name_is_counted(tmp_path, host):
    report = RefusalReport(tmp_path / "r.json")
    report.record("env-a", host)
    assert report.flush() is False
    assert not (tmp_path / "r.json").exists()


def test_the_hosts_of_a_key_are_capped_and_the_oldest_last_seen_goes(tmp_path):
    clock = Clock()
    report = RefusalReport(tmp_path / "r.json", max_hosts=3, clock=clock)
    for index, host in enumerate(("a.test", "b.test", "c.test")):
        clock.now = 1_800_000_000 + index
        report.record("k", host)
    clock.now += 1
    report.record("k", "a.test")  # a.test is now the newest, b.test the oldest
    clock.now += 1
    report.record("k", "d.test")
    report.flush()
    assert sorted(_read(tmp_path / "r.json")["refusals"]["k"]) == ["a.test", "c.test", "d.test"]
    assert EGRESS_REPORT_MAX_HOSTS == 200


def test_the_keys_are_capped_and_the_least_recent_key_goes(tmp_path):
    clock = Clock()
    report = RefusalReport(tmp_path / "r.json", max_keys=2, clock=clock)
    report.record("one", "a.test")
    clock.now += 1
    report.record("two", "a.test")
    clock.now += 1
    report.record("three", "a.test")
    report.flush()
    assert sorted(_read(tmp_path / "r.json")["refusals"]) == ["three", "two"]


def test_the_file_is_capped_in_size_and_the_oldest_hosts_go_first(tmp_path):
    clock = Clock()
    report = RefusalReport(tmp_path / "r.json", max_bytes=600, clock=clock)
    for index in range(40):
        clock.now += 1
        report.record("k", f"host-{index:02d}.example.test")
    report.flush()
    raw = (tmp_path / "r.json").read_bytes()
    assert len(raw) <= 600
    hosts = _read(tmp_path / "r.json")["refusals"]["k"]
    assert "host-39.example.test" in hosts and "host-00.example.test" not in hosts


def test_a_full_report_is_built_fast_and_fits_the_cap(tmp_path):
    """The worst case (every key full of the longest names) must not be quadratic: building the
    file once took minutes when each cut re-serialised the whole report."""
    import time

    clock = Clock()
    report = RefusalReport(tmp_path / "r.json", clock=clock)
    for key in range(EGRESS_REPORT_MAX_KEYS):
        for host in range(EGRESS_REPORT_MAX_HOSTS):
            clock.now += 1
            label = f"{key:02d}{host:03d}".ljust(63, "x")
            report.record(f"key-{key:02d}", f"{label}.{label}.{label}.com")
    started = time.perf_counter()
    document = report.document()
    assert time.perf_counter() - started < 5
    assert len(document) <= EGRESS_REPORTS_FILE_MAX_BYTES
    kept = json.loads(document)["refusals"]
    assert sum(len(h) for h in kept.values()) > 0
    # What goes is the oldest: the newest host of the newest key is still there.
    newest = f"{EGRESS_REPORT_MAX_KEYS - 1:02d}{EGRESS_REPORT_MAX_HOSTS - 1:03d}".ljust(63, "x")
    assert f"{newest}.{newest}.{newest}.com" in kept[f"key-{EGRESS_REPORT_MAX_KEYS - 1:02d}"]


def test_the_file_is_written_only_on_a_change_and_atomically(tmp_path, monkeypatch):
    report = RefusalReport(tmp_path / "r.json")
    assert report.flush() is False  # nothing yet: no file
    assert not (tmp_path / "r.json").exists()
    report.record("k", "a.test")
    assert report.flush() is True
    first = (tmp_path / "r.json").stat()
    assert report.flush() is False  # nothing changed: not rewritten
    assert (tmp_path / "r.json").stat().st_ino == first.st_ino
    assert oct(first.st_mode & 0o777) == "0o644"
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]  # no temp file left
    report.record("k", "a.test")
    assert report.flush() is True
    assert (tmp_path / "r.json").stat().st_ino != first.st_ino  # a rename over the old file

    # A failed write leaves the old file whole and is retried.
    before = (tmp_path / "r.json").read_bytes()
    report.record("k", "b.test")

    def broken(*_a, **_k):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr("backend.egress_proxy.rules_file.os.replace", broken)
    assert report.flush() is False
    assert (tmp_path / "r.json").read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]
    monkeypatch.undo()
    assert report.flush() is True
    assert "b.test" in _read(tmp_path / "r.json")["refusals"]["k"]


def test_the_report_holds_hosts_and_counts_only(tmp_path):
    report = RefusalReport(tmp_path / "r.json")
    report.record("k", "a.test")
    report.flush()
    entry = _read(tmp_path / "r.json")["refusals"]["k"]["a.test"]
    assert set(entry) == {"count", "first_seen", "last_seen"}


# --- the proxy counting what a keyed rule refuses ---------------------------------------------


def _rules(rule: EgressRule) -> StaticRules:
    return StaticRules(RulesDocument((), ((ip_network("127.0.0.0/8"), rule),)))


async def _connect(port: int, target: str) -> bytes:
    return await _send(port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())


@pytest.mark.asyncio
async def test_a_refused_host_is_counted_under_the_rules_key_and_a_listed_one_is_not(tmp_path):
    report = RefusalReport(tmp_path / "r.json")
    rule = allowlist_rule(["*.ok.test"], public_only=True, report_key="env-1")
    resolver = Resolver({"a.ok.test": [[PUBLIC_A]]})
    async with _echo_server() as (echo_port, _received):
        connector = Connector({PUBLIC_A: echo_port})
        async with _proxy(resolver, connector, rules=_rules(rule), report=report) as (_p, port):
            assert _status(await _connect(port, "tracker.other.test:443")) == 403
            assert _status(await _connect(port, "Tracker.Other.test:443")) == 403
            assert _status(await _connect(port, "ok.test:443")) == 403  # a wildcard is one label
            assert _status(await _connect(port, "tracker.other.test:8443")) == 403  # a port
            assert _status(await _connect(port, "10.0.0.5:443")) == 403  # an address
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT a.ok.test:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            assert b"200 Connection Established" in await reader.readuntil(b"\r\n\r\n")
            writer.close()
    # The proxy wrote the report when it closed.
    counted = _read(tmp_path / "r.json")["refusals"]["env-1"]
    assert {h: v["count"] for h, v in counted.items()} == {"tracker.other.test": 2, "ok.test": 1}


@pytest.mark.asyncio
async def test_a_rule_without_a_key_is_not_counted(tmp_path):
    report = RefusalReport(tmp_path / "r.json")
    rule = allowlist_rule(["ok.test"])
    async with _proxy(Resolver({}), Connector({}), rules=_rules(rule), report=report) as (_p, port):
        assert _status(await _connect(port, "other.test:443")) == 403
    assert report.flush() is False
    assert not (tmp_path / "r.json").exists()


@pytest.mark.asyncio
async def test_a_public_only_rule_refuses_a_private_answer_and_counts_nothing_for_it(tmp_path):
    report = RefusalReport(tmp_path / "r.json")
    rule = allowlist_rule(["internal.test"], public_only=True, report_key="env-1")
    resolver = Resolver({"internal.test": [["10.20.30.40"]]})
    async with _proxy(resolver, Connector({}), rules=_rules(rule), report=report) as (_p, port):
        response = await _connect(port, "internal.test:443")
    assert _status(response) == 403
    assert b"not a public address" in response
    assert report.flush() is False  # a listed host: nothing for the admin to add


@pytest.mark.asyncio
async def test_the_report_is_written_by_the_proxys_own_writer_and_at_close(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.egress_proxy.proxy.EGRESS_REPORT_FLUSH_SECONDS", 0.05)
    report = RefusalReport(tmp_path / "r.json")
    rule = allowlist_rule(["ok.test"], public_only=True, report_key="env-1")
    async with _proxy(Resolver({}), Connector({}), rules=_rules(rule), report=report) as (_p, port):
        await _connect(port, "x.test:443")
        async with asyncio.timeout(5):
            while not (tmp_path / "r.json").exists():
                await asyncio.sleep(0.02)
    assert "x.test" in _read(tmp_path / "r.json")["refusals"]["env-1"]
