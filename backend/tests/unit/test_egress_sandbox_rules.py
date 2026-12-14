"""The per-sandbox egress rule and its shared file:
the entry grammar, the matcher, the address bar of a port-explicit entry, and
the rules file's atomic write and fail-closed read. Pure: no proxy, no
Docker."""

from __future__ import annotations

import json
import logging
import os
from ipaddress import IPv4Address, IPv6Address, ip_network

import pytest

from backend.constants import (
    EGRESS_RULE_ENTRY_MAX_LENGTH,
    EGRESS_RULE_MAX_ENTRIES,
    EGRESS_RULES_FILE_DENIED_NETWORKS_BUDGET,
    EGRESS_RULES_FILE_MAX_BYTES,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX,
)
from backend.egress_proxy.rules_file import (
    RulesFile,
    parse_document,
    serialise_document,
    write_rules_file,
)
from backend.egress_proxy.sandbox_rules import (
    Access,
    HostEntry,
    IpEntry,
    RuleError,
    allowlist_rule,
    explicit_addresses,
    normalise_host,
    numeric_ipv4,
    parse_entry,
    public_web_rule,
    rule_from_json,
)

# --- the grammar -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "parsed", "text"),
    [
        ("example.com", HostEntry("example.com"), "example.com"),
        ("EXAMPLE.com", HostEntry("example.com"), "example.com"),
        ("  db.corp  ", HostEntry("db.corp"), "db.corp"),
        ("db.corp:5432", HostEntry("db.corp", port=5432), "db.corp:5432"),
        ("db:1", HostEntry("db", port=1), "db:1"),
        ("db:65535", HostEntry("db", port=65535), "db:65535"),
        ("*.example.com", HostEntry("example.com", wildcard=True), "*.example.com"),
        ("bücher.example", HostEntry("xn--bcher-kva.example"), "xn--bcher-kva.example"),
        ("10.0.0.5:445", IpEntry(IPv4Address("10.0.0.5"), 445), "10.0.0.5:445"),
        ("[fd00::5]:445", IpEntry(IPv6Address("fd00::5"), 445), "[fd00::5]:445"),
        ("[::1]:80", IpEntry(IPv6Address("::1"), 80), "[::1]:80"),
        ("my_host.corp:88", HostEntry("my_host.corp", port=88), "my_host.corp:88"),
    ],
)
def test_every_accepted_entry_form(raw, parsed, text):
    entry = parse_entry(raw)
    assert entry == parsed
    assert str(entry) == text
    assert parse_entry(str(entry)) == entry  # the canonical form round-trips


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "10.0.0.5",  # an IP literal needs a port
        "fd00::5",  # a bare IPv6 literal
        "[fd00::5]",  # IPv6 without a port
        "fd00::5:445",  # IPv6 without brackets
        "[fd00::5%eth0]:445",  # scoped
        "[not-an-ip]:445",
        "[fd00::5]445",
        "*.example.com:443",  # a wildcard cannot have a port
        "*",
        "*.",
        "**.example.com",
        "a.*.example.com",
        "*example.com",
        "ex*mple.com",
        "example.com:0",
        "example.com:65536",
        "example.com:-1",
        "example.com:+80",
        "example.com:8o",
        "example.com:",
        "example.com:²",
        ":443",
        "http://example.com",
        "example.com/path",
        "user@example.com",
        "exa mple.com",
        "-bad.example",
        "bad-.example",
        "a..b",
        ".example.com",
        "1.2.3",  # looks like a shortened IPv4, never a name
        "010.0.0.1",
        "foo.123",
        "x" * (EGRESS_RULE_ENTRY_MAX_LENGTH + 1),
        ("a" * 64) + ".example",  # a label over 63
    ],
)
def test_every_refused_entry_form(raw):
    with pytest.raises(RuleError):
        parse_entry(raw)


def test_an_allowlist_is_bounded_and_deduplicated():
    with pytest.raises(RuleError):
        allowlist_rule([])
    with pytest.raises(RuleError):
        allowlist_rule([f"h{i}.example" for i in range(EGRESS_RULE_MAX_ENTRIES + 1)])
    assert len(
        allowlist_rule([f"h{i}.example" for i in range(EGRESS_RULE_MAX_ENTRIES)]).entries
    ) == (EGRESS_RULE_MAX_ENTRIES)
    rule = allowlist_rule(["a.example", "A.example", "a.example:80", "a.example"])
    assert [str(e) for e in rule.entries] == ["a.example", "a.example:80"]


def test_the_json_shape_is_closed_and_round_trips():
    rule = allowlist_rule(["*.x.test", "db.corp:5432", "[fd00::5]:445"])
    assert rule_from_json(rule.to_json()) == rule
    assert rule_from_json(public_web_rule().to_json()) == public_web_rule()
    for bad in (
        None,
        [],
        {},
        {"kind": "open"},
        {"kind": "public_web", "entries": []},
        {"kind": "allowlist"},
        {"kind": "allowlist", "entries": "a.test"},
        {"kind": "allowlist", "entries": ["a.test"], "extra": 1},
        {"kind": "allowlist", "entries": ["10.0.0.1"]},
    ):
        with pytest.raises(RuleError):
            rule_from_json(bad)


# --- matching ---------------------------------------------------------------------


PUBLIC = Access(public_only=True)
EXPLICIT = Access(public_only=False)


def test_public_web_is_ports_80_and_443_with_public_addresses():
    rule = public_web_rule()
    assert rule.access("anything.example", 443) == PUBLIC
    assert rule.access("anything.example", 80) == PUBLIC
    assert rule.access("8.8.8.8", 443) == PUBLIC
    assert rule.access("anything.example", 22) is None


@pytest.mark.parametrize(
    ("host", "port", "expected"),
    [
        ("a.example.com", 443, PUBLIC),
        ("a.example.com", 80, PUBLIC),
        ("A.EXAMPLE.COM", 443, PUBLIC),
        ("a.example.com.", 443, PUBLIC),  # a trailing dot
        ("a.example.com", 22, None),  # port-less entries are 80/443 only
        ("example.com", 443, None),  # the wildcard is NOT the apex
        ("a.b.example.com", 443, None),  # ... and exactly one level
        ("xexample.com", 443, None),
        ("a.example.com.evil.test", 443, None),
        ("evil.test", 443, None),
    ],
)
def test_a_one_level_wildcard(host, port, expected):
    assert allowlist_rule(["*.example.com"]).access(host, port) == expected


def test_an_exact_host_without_a_port_is_80_and_443_and_public_only():
    rule = allowlist_rule(["example.com"])
    assert rule.access("example.com", 443) == PUBLIC
    assert rule.access("EXAMPLE.com", 80) == PUBLIC
    assert rule.access("example.com", 5432) is None
    assert rule.access("www.example.com", 443) is None


def test_host_and_port_is_that_port_only_and_may_be_private():
    rule = allowlist_rule(["db.corp:5432"])
    assert rule.access("db.corp", 5432) == EXPLICIT
    assert rule.access("DB.Corp", 5432) == EXPLICIT
    assert rule.access("db.corp", 443) is None
    assert rule.access("db.corp", 5433) is None
    assert rule.access("other.corp", 5432) is None


def test_the_more_permissive_matching_entry_wins():
    rule = allowlist_rule(["db.corp", "db.corp:443"])
    assert rule.access("db.corp", 443) == EXPLICIT
    assert rule.access("db.corp", 80) == PUBLIC


def test_idna_names_match_in_either_spelling():
    rule = allowlist_rule(["bücher.example", "*.bücher.test"])
    assert rule.access("xn--bcher-kva.example", 443) == PUBLIC
    assert rule.access("BÜCHER.example", 443) == PUBLIC
    assert rule.access("shop.xn--bcher-kva.test", 443) == PUBLIC
    assert rule.access("shop.bücher.test", 443) == PUBLIC


def test_ip_entries_match_only_that_address_and_port_and_may_be_private():
    rule = allowlist_rule(["10.0.0.5:445", "[fd00::5]:445"])
    assert rule.access("10.0.0.5", 445) == EXPLICIT
    assert rule.access("10.0.0.5", 443) is None
    assert rule.access("10.0.0.6", 445) is None
    assert rule.access("fd00::5", 445) == EXPLICIT
    assert rule.access("FD00:0:0:0:0:0:0:5", 445) == EXPLICIT  # one address, any spelling
    assert rule.access("::ffff:10.0.0.5", 445) == EXPLICIT  # mapped IS the IPv4 address
    assert rule.access("fd00::6", 445) is None


def test_a_hostname_entry_never_admits_an_ip_and_an_ip_entry_never_a_name():
    names = allowlist_rule(["example.com", "db.corp:5432", "*.example.com"])
    assert names.access("93.184.216.34", 443) is None  # example.com's resolved address
    assert names.access("93.184.216.34", 5432) is None
    ips = allowlist_rule(["10.0.0.5:445"])
    assert ips.access("db.corp", 445) is None  # even if db.corp resolves to 10.0.0.5
    assert ips.access("10.0.0.5.nip.io", 445) is None


def test_a_scoped_ipv6_request_matches_nothing():
    assert allowlist_rule(["[fe80::1]:80"]).access("fe80::1%eth0", 80) is None


def test_an_unnormalisable_name_matches_nothing():
    assert normalise_host("") is None
    assert normalise_host("a b") is None
    assert allowlist_rule(["example.com"]).access("exa mple.com", 443) is None


# --- the address bar of a port-explicit entry --------------------------------------

DENIED = [ip_network("172.18.0.0/16"), ip_network("10.213.0.0/16"), ip_network("fd12:3456::/48")]


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.5",
        "10.1.2.3",
        "192.168.1.1",
        "172.16.0.9",
        "100.64.0.1",  # CGNAT is private-ish space, allowed when explicit
        "fd00::5",  # ULA
        "8.8.8.8",  # public is fine too
        "2001:4860:4860::8888",
    ],
)
def test_a_port_explicit_entry_may_reach_private_and_public_space(address):
    assert explicit_addresses([address], DENIED) == [address]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.9.9.9",
        "::1",
        "169.254.169.254",  # cloud metadata
        "169.254.0.1",
        "fe80::1",
        "fe80::1%eth0",  # scoped
        "224.0.0.1",
        "ff02::1",
        "0.0.0.0",
        "0.1.2.3",  # "this network"
        "::",
        "240.0.0.1",
        "255.255.255.255",
        "::ffff:127.0.0.1",  # mapped: judged as the IPv4 address
        "::ffff:169.254.169.254",
        "64:ff9b::7f00:1",  # well-known NAT64 around loopback
        "64:ff9b::a9fe:a9fe",  # ... around metadata
        "2002:a00:1::1",  # 6to4
        "2001::1",  # Teredo
        "64:ff9b:1::a00:1",  # NAT64 local use
        "::a00:1",  # IPv4-compatible
        "example.com",
        "",
    ],
)
def test_a_port_explicit_entry_still_refuses_these_addresses(address):
    assert explicit_addresses([address], DENIED) == []


@pytest.mark.parametrize(
    "address",
    [
        "172.18.0.2",  # a compose network
        "10.213.4.9",  # the sandbox pool
        "fd12:3456::7",  # an IPv6 compose network
        "::ffff:172.18.0.2",  # mapped into a denied network
    ],
)
def test_denied_networks_are_refused_even_when_listed(address):
    assert explicit_addresses([address], DENIED) == []
    assert explicit_addresses([address], []) != []  # allowed but for the denied network


@pytest.mark.parametrize("address", ["64:ff9b::ac12:2", "64:ff9b::a00:1", "64:ff9b::808:808"])
def test_every_nat64_address_is_refused_outright_by_a_port_explicit_entry(address):
    """The well-known prefix is inside the reserved ::/8: refused, public or
    private target alike, with no denied network involved."""
    assert explicit_addresses([address], []) == []


def test_an_ipv4_mapped_ip_entry_is_stored_and_matched_as_its_ipv4_form():
    entry = parse_entry("[::ffff:10.0.0.5]:445")
    assert entry == IpEntry(IPv4Address("10.0.0.5"), 445) and str(entry) == "10.0.0.5:445"
    rule = allowlist_rule(["[::ffff:10.0.0.5]:445"])
    assert [str(e) for e in rule.entries] == ["10.0.0.5:445"]
    assert rule.access("10.0.0.5", 445) == EXPLICIT
    assert rule.access("::ffff:10.0.0.5", 445) == EXPLICIT
    assert len(allowlist_rule(["[::ffff:10.0.0.5]:445", "10.0.0.5:445"]).entries) == 1


@pytest.mark.parametrize(
    "raw",
    [
        "0x7f.1",
        "0x7f.0x0.0x0.0x1",
        "0177.0.0.1",
        "127.1",
        "1.0x7f",
        "2130706433",
        "0x7f000001",
        "10",
    ],
)
def test_a_hostname_entry_the_resolver_would_read_as_a_number_is_refused(raw):
    for entry in (raw, f"{raw}:80"):
        with pytest.raises(RuleError):
            parse_entry(entry)


def test_a_numeric_request_host_matches_only_ip_entries_in_its_dotted_form():
    ips = allowlist_rule(["10.20.30.40:5432"])
    assert ips.access("0xa.0x14.0x1e.0x28", 5432) == EXPLICIT
    assert ips.access("10.20.30.40", 5432) == EXPLICIT
    assert allowlist_rule(["db.corp:5432", "*.corp"]).access("0xa.0x14.0x1e.0x28", 5432) is None
    assert numeric_ipv4("0x7f.1") == IPv4Address("127.0.0.1")
    assert numeric_ipv4("db.corp") is None


def test_a_full_size_document_fits_the_file_cap():
    entry = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 63 + ".example.com:65535"
    entry = entry[:EGRESS_RULE_ENTRY_MAX_LENGTH]
    entries = [f"{i:02d}{entry[2:]}" for i in range(EGRESS_RULE_MAX_ENTRIES)]
    assert all(len(e) == EGRESS_RULE_ENTRY_MAX_LENGTH for e in entries)
    body = {
        "kind": "allowlist",
        "entries": entries,
    }
    rules = {
        f"255.{i // 256 % 256}.{i % 256}.248/29": body
        for i in range(ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX)
    }
    denied = [f"ffff:ffff:ffff:ffff:ffff:ffff:ffff:ff{i:02x}/128" for i in range(256)] * 1
    denied += [
        f"2001:db8:{i:x}:ffff:ffff:ffff:ffff:ffff/128"
        for i in range(EGRESS_RULES_FILE_DENIED_NETWORKS_BUDGET - 256)
    ]
    content = json.dumps(
        {"version": 1, "denied_networks": denied, "rules": rules}, separators=(",", ":")
    ).encode()
    assert len(content) <= EGRESS_RULES_FILE_MAX_BYTES
    assert EGRESS_RULES_FILE_MAX_BYTES < 32 * 1024 * 1024  # still a sane bound


def test_the_reader_holds_the_loaded_file_open_until_a_newer_one_is_loaded(tmp_path):
    path = tmp_path / "rules.json"
    write_rules_file(path, _document(**{"10.213.0.8/29": public_web_rule()}))
    reader = RulesFile(path)
    assert reader.current() is not None
    first = reader._handle
    assert first is not None and not first.closed
    reader.current()
    assert reader._handle is first  # unchanged file: same descriptor
    os.unlink(path)  # the inode is pinned even after the name is gone
    write_rules_file(path, _document(**{"10.213.0.16/29": public_web_rule()}))
    assert reader.current() is not None
    assert first.closed and reader._handle is not None and reader._handle is not first
    reader.close()
    assert reader._handle is None


def test_a_mixed_answer_keeps_the_allowed_addresses_in_order_without_duplicates():
    answer = ["172.18.0.2", "10.0.0.5", "127.0.0.1", "::ffff:10.0.0.5", "10.0.0.6", "10.0.0.5"]
    assert explicit_addresses(answer, DENIED) == ["10.0.0.5", "10.0.0.6"]


# --- the file: document, atomic write, fail-closed read ----------------------------


def _document(**rules) -> bytes:
    return serialise_document(
        ["172.18.0.0/16", "10.213.0.0/16"],
        {subnet: rule for subnet, rule in rules.items()},
    )


def test_the_document_round_trips_and_picks_a_rule_by_subnet():
    content = serialise_document(
        [ip_network("10.213.0.0/16"), "172.18.0.0/16"],
        {
            "10.213.0.8/29": public_web_rule(),
            "10.213.0.16/29": allowlist_rule(["db.corp:5432"]),
        },
    )
    assert json.loads(content) == {
        "version": 1,
        "denied_networks": ["10.213.0.0/16", "172.18.0.0/16"],
        "rules": {
            "10.213.0.16/29": {"kind": "allowlist", "entries": ["db.corp:5432"]},
            "10.213.0.8/29": {"kind": "public_web"},
        },
    }
    document = parse_document(content)
    assert document.rule_for("10.213.0.10") == public_web_rule()
    assert document.rule_for("10.213.0.18") == allowlist_rule(["db.corp:5432"])
    assert document.rule_for("::ffff:10.213.0.18") == allowlist_rule(["db.corp:5432"])
    assert document.rule_for("10.213.0.24") is None  # no rule: refused
    assert document.rule_for("10.213.0.7") is None  # the /29 below
    assert document.rule_for("not-an-ip") is None
    assert ip_network("172.18.0.0/16") in document.denied_networks


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"[]",
        b'{"version": 2, "denied_networks": [], "rules": {}}',
        b'{"denied_networks": [], "rules": {}}',
        b'{"version": 1, "denied_networks": {}, "rules": {}}',
        b'{"version": 1, "denied_networks": [], "rules": []}',
        b'{"version": 1, "denied_networks": ["nope"], "rules": {}}',
        b'{"version": 1, "denied_networks": [], "rules": {"nope": {"kind": "public_web"}}}',
        b'{"version": 1, "denied_networks": [], "rules": {"10.0.0.0/29": {"kind": "x"}}}',
        b'{"version": 1, "denied_networks": [], "rules": {"10.0.0.0/29": '
        b'{"kind": "allowlist", "entries": ["10.0.0.1"]}}}',
    ],
)
def test_an_invalid_document_is_refused(content):
    with pytest.raises(RuleError):
        parse_document(content)


def test_the_write_is_atomic_0644_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "run" / "rules.json"
    write_rules_file(path, b'{"a":1}')
    assert path.read_bytes() == b'{"a":1}'
    assert (path.stat().st_mode & 0o777) == 0o644
    first_inode = path.stat().st_ino
    write_rules_file(path, b'{"a":2}')
    assert path.read_bytes() == b'{"a":2}'
    assert path.stat().st_ino != first_inode  # a rename, never an in-place rewrite
    assert os.listdir(path.parent) == ["rules.json"]


def test_a_failed_write_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    write_rules_file(path, b"old")

    def boom(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        write_rules_file(path, b"new")
    assert path.read_bytes() == b"old"
    assert os.listdir(tmp_path) == ["rules.json"]


def test_an_oversized_document_is_not_written(tmp_path):
    with pytest.raises(OSError):
        write_rules_file(tmp_path / "rules.json", b"x" * (EGRESS_RULES_FILE_MAX_BYTES + 1))
    assert os.listdir(tmp_path) == []


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_the_reader_fails_closed_when_the_file_is_missing(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="backend.egress_proxy")
    reader = RulesFile(tmp_path / "rules.json")
    assert reader.current() is None
    assert reader.current() is None
    assert reader.current() is None
    assert len(_warnings(caplog)) == 1  # one WARNING per change of state, not per connection


def test_the_reader_reloads_only_when_the_file_changed(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    write_rules_file(path, _document(**{"10.213.0.8/29": public_web_rule()}))
    reader = RulesFile(path)
    reads = []
    real_open = open

    def counting_open(file, *args, **kwargs):
        reads.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)
    first = reader.current()
    assert first is not None and first.rule_for("10.213.0.10") == public_web_rule()
    assert reader.current() is first and reader.current() is first
    assert reads == [str(path)]  # read once for three connections
    write_rules_file(path, _document(**{"10.213.0.8/29": allowlist_rule(["a.test:1"])}))
    second = reader.current()
    assert second is not None and second.rule_for("10.213.0.10") == allowlist_rule(["a.test:1"])
    assert len(reads) == 2


@pytest.mark.parametrize(
    "content",
    [b"{broken", b'{"version": 1, "denied_networks": [], "rules": {"x": 1}}', b"x" * 600],
)
def test_the_reader_refuses_everything_on_an_invalid_or_oversized_file(tmp_path, caplog, content):
    caplog.set_level(logging.INFO, logger="backend.egress_proxy")
    path = tmp_path / "rules.json"
    write_rules_file(path, _document(**{"10.213.0.8/29": public_web_rule()}))
    reader = RulesFile(path, max_bytes=500)
    assert reader.current() is not None
    write_rules_file(path, content)
    assert reader.current() is None
    assert reader.current() is None
    assert len(_warnings(caplog)) == 1
    # ... and it recovers when the file is fixed (and says so once).
    write_rules_file(path, _document(**{"10.213.0.8/29": public_web_rule()}))
    assert reader.current() is not None


def test_no_stale_rule_survives_a_removal_or_a_bad_file(tmp_path):
    """A reused /29 must never inherit a removed sandbox's rule: the old copy
    is dropped the moment the file stops saying it."""
    path = tmp_path / "rules.json"
    reader = RulesFile(path)
    write_rules_file(path, _document(**{"10.213.0.8/29": allowlist_rule(["db.corp:5432"])}))
    document = reader.current()
    assert document is not None and document.rule_for("10.213.0.10") is not None
    write_rules_file(path, _document())  # the sandbox was removed
    document = reader.current()
    assert document is not None and document.rule_for("10.213.0.10") is None
    write_rules_file(path, _document(**{"10.213.0.8/29": allowlist_rule(["db.corp:5432"])}))
    assert reader.current() is not None
    path.write_bytes(b"{broken")  # then the file breaks
    assert reader.current() is None  # not the last good copy
    path.unlink()
    assert reader.current() is None


def test_the_reader_never_reads_a_file_past_the_cap(tmp_path):
    path = tmp_path / "rules.json"
    path.write_bytes(b"x" * 500)
    reader = RulesFile(path, max_bytes=500)
    assert reader.current() is None
