"""The per-sandbox egress rule: grammar, parser and matcher. Pure functions and frozen dataclasses,
no I/O. The proxy decides
with it and the sandbox runner validates with it, so the two can never
disagree about what an entry means.

Two rule kinds:

- `public_web` — today's rule for an environment sandbox: ports 80 and 443
  (`EGRESS_PROXY_ALLOWED_PORTS`), public addresses only (`rules`).
- `allowlist` — a list of entries; a request is allowed only when one of
  them matches it. Entry forms (nothing else parses):

  - `host` — an exact hostname, or a one-level wildcard `*.example.com`
    (matches `a.example.com`, not `example.com`, not `a.b.example.com`).
    Ports 80 and 443, **public addresses only**.
  - `host:port` — an exact hostname (no wildcard), port 1-65535. That port
    only, and the address **may be private**.
  - `ip:port` — an IPv4 literal, or an IPv6 literal as `[addr]:port`. That
    address and port only; it may be private.

  An IP literal needs a port, and a wildcard cannot have one.

An allowlist rule may also be `public_only` (an environment sandbox's: a
workspace reaches public sites only): then only the first form is ever
granted, whatever the entries say, so every destination gets the
public-address check of `public_web`; `parse_public_entry` is the one parser a
workspace's entries go through, and a rule file entry of another form under
`public_only` is refused when it is read. A rule may carry a `report_key`: the
proxy counts the destinations it refuses under it (`refusal_report`).

Matching: hostnames compare case-insensitively after IDNA normalisation; a
hostname request is matched only against hostname entries and an IP-literal
request only against IP entries (an entry for a name never admits its
resolved address, and the reverse). The match says whether the destination
address must then be public (`Access.public_only`) or is only held to the
explicit-entry bar (`explicit_addresses`: never loopback, link-local,
multicast, unspecified, reserved, a scoped or transition-embedded IPv6
address, nor anything inside the file's `denied_networks`).
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from typing import Any, Literal

from backend.constants import (
    EGRESS_PROXY_ALLOWED_PORTS,
    EGRESS_RULE_ENTRY_MAX_LENGTH,
    EGRESS_RULE_MAX_ENTRIES,
)
from backend.egress_proxy.rules import REFUSED_EMBEDDINGS

RuleKind = Literal["public_web", "allowlist"]
PUBLIC_WEB: RuleKind = "public_web"
ALLOWLIST: RuleKind = "allowlist"

_REPORT_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOSTNAME = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")
_PORT = re.compile(r"[0-9]{1,5}")
Address = IPv4Address | IPv6Address


class RuleError(ValueError):
    """A rule or entry that does not parse; `str()` says why."""


@dataclass(frozen=True)
class HostEntry:
    """`host`, `*.host` (wildcard) or `host:port` (port set)."""

    host: str
    wildcard: bool = False
    port: int | None = None

    def __str__(self) -> str:
        if self.wildcard:
            return f"*.{self.host}"
        return self.host if self.port is None else f"{self.host}:{self.port}"


@dataclass(frozen=True)
class IpEntry:
    address: Address
    port: int

    def __str__(self) -> str:
        if isinstance(self.address, IPv6Address):
            return f"[{self.address}]:{self.port}"
        return f"{self.address}:{self.port}"


Entry = HostEntry | IpEntry


@dataclass(frozen=True)
class Access:
    """What a rule grants a destination. `public_only`: the address the
    proxy connects to must be public; else (a port-explicit entry) it may be
    private but is held to `explicit_addresses`."""

    public_only: bool


@dataclass(frozen=True)
class EgressRule:
    """*public_only* and *report_key* belong to an allowlist rule only (see the
    module docstring); a rule without them is exactly what it always was, in
    memory and on the wire."""

    kind: RuleKind
    entries: tuple[Entry, ...] = ()
    public_only: bool = False
    report_key: str | None = None

    def to_json(self) -> dict[str, Any]:
        if self.kind == PUBLIC_WEB:
            return {"kind": PUBLIC_WEB}
        document: dict[str, Any] = {"kind": ALLOWLIST, "entries": [str(e) for e in self.entries]}
        if self.public_only:
            document["public_only"] = True
        if self.report_key is not None:
            document["report_key"] = self.report_key
        return document

    def access(self, host: str, port: int) -> Access | None:
        """The access *host*:*port* (a CONNECT target or an absolute-form
        URL's authority; *host* a name or an IP literal) is granted, or
        None. A public_web destination is checked for its port only here;
        the address is checked by the caller."""
        if self.kind == PUBLIC_WEB:
            return Access(public_only=True) if port in EGRESS_PROXY_ALLOWED_PORTS else None
        literal = _literal(host)
        granted: Access | None = None
        if literal is not None:
            if self.public_only:
                return None  # a public-only rule names hosts, never an address
            for entry in self.entries:
                if isinstance(entry, IpEntry) and entry.port == port and entry.address == literal:
                    return Access(public_only=False)
            return None
        name = normalise_host(host)
        if name is None:
            return None
        for entry in self.entries:
            if not isinstance(entry, HostEntry) or not _host_matches(entry, name):
                continue
            if entry.port is not None:
                if entry.port == port and not self.public_only:
                    return Access(public_only=False)
            elif port in EGRESS_PROXY_ALLOWED_PORTS:
                granted = Access(public_only=True)
        return granted


def port_refusal(rule: EgressRule, port: int) -> bool:
    """True when *port* alone already ends a public_web request (the proxy's
    long-standing `port N is not allowed`)."""
    return rule.kind == PUBLIC_WEB and port not in EGRESS_PROXY_ALLOWED_PORTS


# -- hostnames ---------------------------------------------------------------


def normalise_host(host: str) -> str | None:
    """Lower-case ASCII (IDNA) form of a hostname, no trailing dot, or None."""
    host = host.strip().rstrip(".")
    if not host or len(host) > 253:
        return None
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    return ascii_host if _HOSTNAME.match(ascii_host) and len(ascii_host) <= 253 else None


def numeric_ipv4(host: str) -> IPv4Address | None:
    """The IPv4 address the system resolver would read *host* as when it is a
    number in any `inet_aton` form (`0x7f.1`, octal, short `127.1`), else
    None. Such a "name" is an IP literal, never a hostname."""
    try:
        return IPv4Address(socket.inet_aton(host))
    except (OSError, UnicodeError, ValueError):
        return None


def _literal(host: str) -> Address | None:
    """*host* as an IP address (an IPv4-mapped IPv6 one as its IPv4 form; a
    resolver-numeric name such as `0x7f.1` as its dotted form), or None when
    it is a name. A scoped IPv6 literal never equals an entry (entries carry
    no scope)."""
    try:
        address = ip_address(host)
    except ValueError:
        return numeric_ipv4(host)
    if isinstance(address, IPv6Address):
        if address.scope_id:
            return address  # never equal to a scope-less entry
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
    return address


def _host_matches(entry: HostEntry, name: str) -> bool:
    if entry.wildcard:
        head, sep, rest = name.partition(".")
        return bool(sep) and bool(head) and rest == entry.host
    return name == entry.host


# -- parsing -----------------------------------------------------------------


def _port(raw: str, entry: str) -> int:
    if not _PORT.fullmatch(raw) or not 1 <= int(raw) <= 65535:
        raise RuleError(f"{entry!r}: the port must be a number from 1 to 65535")
    return int(raw)


def _checked_host(raw: str, entry: str) -> str:
    name = normalise_host(raw)
    # A dotted-number-looking name is an IP (or an attempt at one: octal and
    # shortened forms resolve as addresses on some resolvers), never a name.
    if name is None or name.rsplit(".", 1)[-1].isdigit() or numeric_ipv4(name) is not None:
        raise RuleError(f"{entry!r}: {raw!r} is not a valid hostname")
    return name


def parse_entry(raw: str) -> Entry:
    """Parse one allowlist entry; `RuleError` on anything outside the grammar."""
    if not isinstance(raw, str):
        raise RuleError("an entry must be text")
    entry = raw.strip()
    if not entry:
        raise RuleError("an entry must not be empty")
    if len(entry) > EGRESS_RULE_ENTRY_MAX_LENGTH:
        raise RuleError(f"an entry is at most {EGRESS_RULE_ENTRY_MAX_LENGTH} characters")
    if any(char.isspace() for char in entry) or "/" in entry or "@" in entry:
        raise RuleError(f"{entry!r}: not a host, host:port or ip:port")
    if entry.startswith("["):
        end = entry.find("]")
        if end < 0 or entry[end + 1 : end + 2] != ":":
            raise RuleError(f"{entry!r}: an IPv6 address needs a port, as [address]:port")
        try:
            address = ipaddress.IPv6Address(entry[1:end])
        except ValueError as exc:
            raise RuleError(f"{entry!r}: not an IPv6 address") from exc
        if address.scope_id:
            raise RuleError(f"{entry!r}: a scoped IPv6 address is not allowed")
        port = _port(entry[end + 2 :], entry)
        if address.ipv4_mapped is not None:  # one address, one canonical (IPv4) form
            return IpEntry(address.ipv4_mapped, port)
        return IpEntry(address, port)
    if entry.count(":") > 1:
        raise RuleError(f"{entry!r}: an IPv6 address needs a port, as [address]:port")
    host, sep, port_raw = entry.partition(":")
    port = _port(port_raw, entry) if sep else None
    if host.startswith("*"):
        if sep:
            raise RuleError(f"{entry!r}: a wildcard cannot have a port")
        if not host.startswith("*.") or "*" in host[1:]:
            raise RuleError(f"{entry!r}: a wildcard is one leading '*.' label only")
        return HostEntry(_checked_host(host[2:], entry), wildcard=True)
    if "*" in host:
        raise RuleError(f"{entry!r}: a wildcard is one leading '*.' label only")
    try:
        address = ip_address(host)
    except ValueError:
        return HostEntry(_checked_host(host, entry), port=port)
    if port is None:
        raise RuleError(f"{entry!r}: an IP address needs a port")
    assert isinstance(address, IPv4Address)  # a name with a colon-free host
    return IpEntry(address, port)


def parse_entries(raw: Iterable[str]) -> tuple[Entry, ...]:
    entries: list[Entry] = []
    for item in raw:
        entry = parse_entry(item)
        if entry not in entries:
            entries.append(entry)
    return tuple(entries)


PUBLIC_ONLY_MESSAGE = "a workspace reaches public sites only: use a host name, without a port"


# The four characters the two IDNA standards encode differently (IDNA2003 maps the first two to
# `ss` and `σ` and drops the joiners; IDNA2008 keeps all four): a name with one of them has two
# ASCII forms, and a client that picks the other would never match the entry.
_IDNA_DEVIATIONS = "\u00df\u03c2\u200c\u200d"


def parse_public_entry(raw: str) -> HostEntry:
    """A workspace's allowlist entry: `host` or `*.host` and nothing else. An
    IP literal or a port, in any form, is refused with `PUBLIC_ONLY_MESSAGE`
    (the grammar's own errors for what is not an entry at all). A name whose
    IDNA2003 and IDNA2008 forms differ (ß, a final sigma, a joiner) is refused:
    write it in its `xn--` form."""
    if isinstance(raw, str):
        text = raw.strip()
        if any(c in _IDNA_DEVIATIONS for c in text):
            raise RuleError(
                f"{text!r}: this name has two internationalised forms (a character such as ß, "
                "a final sigma or a joiner is encoded differently by IDNA2003 and IDNA2008): "
                "write it in its xn-- form"
            )
        if ":" in text or "[" in text or _literal(text) is not None:
            raise RuleError(f"{text!r}: {PUBLIC_ONLY_MESSAGE}")
    entry = parse_entry(raw)
    if not isinstance(entry, HostEntry) or entry.port is not None:
        raise RuleError(f"{raw.strip()!r}: {PUBLIC_ONLY_MESSAGE}")
    return entry


def allowlist_rule(
    raw_entries: Iterable[str], *, public_only: bool = False, report_key: str | None = None
) -> EgressRule:
    """An allowlist rule. *public_only*: every entry must be a name (see
    `parse_public_entry`). *report_key*: 1-64 letters, digits, `_` or `-`."""
    raw = list(raw_entries)
    if not raw:
        raise RuleError("an allowlist needs at least one entry")
    if len(raw) > EGRESS_RULE_MAX_ENTRIES:
        raise RuleError(f"an allowlist has at most {EGRESS_RULE_MAX_ENTRIES} entries")
    if report_key is not None and not (
        isinstance(report_key, str) and _REPORT_KEY.fullmatch(report_key)
    ):
        raise RuleError("a report_key is 1-64 letters, digits, '_' or '-'")
    if public_only:
        entries: list[Entry] = []
        for item in raw:
            entry = parse_public_entry(item)
            if entry not in entries:
                entries.append(entry)
        return EgressRule(ALLOWLIST, tuple(entries), public_only=True, report_key=report_key)
    return EgressRule(ALLOWLIST, parse_entries(raw), report_key=report_key)


def public_web_rule() -> EgressRule:
    return EgressRule(PUBLIC_WEB)


def rule_from_json(data: Any) -> EgressRule:
    """The rule a `to_json()` (or an API body, or a network label) holds;
    `RuleError` on any other shape — the shape is closed."""
    if not isinstance(data, dict):
        raise RuleError("a rule must be an object")
    kind = data.get("kind")
    if kind == PUBLIC_WEB:
        if set(data) != {"kind"}:
            raise RuleError("a public_web rule has no other field")
        return public_web_rule()
    if kind == ALLOWLIST:
        entries = data.get("entries")
        if (
            not {"kind", "entries"} <= set(data) <= {"kind", "entries", "public_only", "report_key"}
            or not isinstance(entries, list)
            or data.get("public_only", True) is not True
        ):
            # An unknown key is refused, never ignored: a reader that does not know a
            # restriction (public_only) must refuse the rule, not read it as a plain allowlist.
            raise RuleError(
                "an allowlist rule is {kind, entries: [...]} with optional "
                "public_only: true and report_key"
            )
        return allowlist_rule(
            entries, public_only="public_only" in data, report_key=data.get("report_key")
        )
    raise RuleError(f"unknown rule kind {kind!r}")


# -- addresses -----------------------------------------------------------------

_THIS_NETWORK = IPv4Network("0.0.0.0/8")
Network = IPv4Network | IPv6Network


def explicit_addresses(candidates: list[str], denied: Iterable[Network]) -> list[str]:
    """The addresses among *candidates* (a resolver's answer, or an IP
    literal) a port-explicit entry may connect to, in order and without
    duplicates. Private space is allowed. Refused: loopback, link-local
    (cloud metadata included), multicast, unspecified, reserved, "this
    network" (0/8), a scoped IPv6 address, every NAT64 address (the
    well-known prefix is inside the reserved `::/8`), the 6to4 / Teredo /
    IPv4-compatible forms, and anything in *denied*. An IPv4-mapped address
    is judged, and connected to, as the IPv4 address it carries."""
    denied = list(denied)
    allowed: list[str] = []
    for candidate in candidates:
        kept = _explicit_address(candidate, denied)
        if kept is not None and kept not in allowed:
            allowed.append(kept)
    return allowed


def _explicit_ok(address: Address) -> bool:
    return not (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or (isinstance(address, IPv4Address) and address in _THIS_NETWORK)
    )


def _explicit_address(raw: str, denied: list[Network]) -> str | None:
    try:
        address = ip_address(raw)
    except ValueError:
        return None
    judged: list[Address] = [address]
    connect = address
    if isinstance(address, IPv6Address):
        if address.scope_id:
            return None
        mapped = address.ipv4_mapped
        if mapped is not None:
            connect = mapped
            judged = [mapped]
        elif any(address in network for network in REFUSED_EMBEDDINGS):
            return None
    if not all(_explicit_ok(item) for item in judged):
        return None
    if any(item in network for item in judged for network in denied):
        return None
    return str(connect)


# -- the file's document --------------------------------------------------------


def parse_network(raw: Any) -> Network:
    if not isinstance(raw, str):
        raise RuleError("a network must be text")
    try:
        return ipaddress.ip_network(raw, strict=False)
    except ValueError as exc:
        raise RuleError(f"{raw!r} is not a network") from exc
