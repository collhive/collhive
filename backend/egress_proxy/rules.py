"""The egress proxy's destination rule (egress).

Pure functions, no I/O. A destination is allowed only when its port is in
`EGRESS_PROXY_ALLOWED_PORTS` and the address the proxy will connect to is
**public**:

- `ipaddress.is_global` is true — so RFC 1918, CGNAT (100.64/10), loopback,
  link-local (cloud metadata 169.254.169.254 included), IPv6 ULA
  (fd00:ec2::254, AWS's IPv6 metadata, included) and link-local, the
  documentation and benchmark ranges and every other special-purpose block
  are refused;
- and it is not multicast, reserved, unspecified, loopback or link-local
  either (`is_global` alone calls IPv4 multicast global), and carries no
  IPv6 scope id.

IPv6 forms that embed an IPv4 address are unwrapped:

- an IPv4-mapped address (`::ffff:a.b.c.d`) IS that IPv4 address: it is
  decided, and connected to, as the IPv4 address;
- a NAT64 address in the well-known prefix (`64:ff9b::/96`, RFC 6052) is
  decided by the IPv4 address it embeds (it reaches exactly that address
  through a NAT64 gateway), so `64:ff9b::a00:1` (10.0.0.1) is refused;
- 6to4 (`2002::/16`), Teredo (`2001::/32`), local-use NAT64
  (`64:ff9b:1::/48`) and IPv4-compatible (`::a.b.c.d`) addresses are
  refused outright (none of them is global; checked explicitly, so the
  rule never depends on a future `ipaddress` change for them).
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address

from backend.constants import EGRESS_PROXY_ALLOWED_PORTS

_NAT64_WELL_KNOWN = IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = IPv6Network("64:ff9b:1::/48")
_SIX_TO_FOUR = IPv6Network("2002::/16")
_TEREDO = IPv6Network("2001::/32")
_IPV4_COMPATIBLE = IPv6Network("::/96")

#: Public names for `sandbox_rules`: the well-known NAT64 prefix (judged by
#: the IPv4 address it embeds) and the embedding forms refused outright.
NAT64_WELL_KNOWN = _NAT64_WELL_KNOWN
REFUSED_EMBEDDINGS = (_NAT64_LOCAL_USE, _SIX_TO_FOUR, _TEREDO, _IPV4_COMPATIBLE)


def port_allowed(port: int) -> bool:
    return port in EGRESS_PROXY_ALLOWED_PORTS


def _plainly_public(address: IPv4Address | IPv6Address) -> bool:
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_private
    )


def public_address(raw: str) -> str | None:
    """The address to connect to when *raw* (an IP literal) is a public
    destination, else None. An IPv4-mapped IPv6 address comes back as its
    IPv4 form; anything unparseable is refused."""
    try:
        address = ip_address(raw)
    except ValueError:
        return None
    if isinstance(address, IPv6Address):
        if address.scope_id:
            return None
        mapped = address.ipv4_mapped
        if mapped is not None:
            return str(mapped) if _plainly_public(mapped) else None
        if address in _NAT64_WELL_KNOWN:
            embedded = IPv4Address(address.packed[-4:])
            return str(address) if _plainly_public(embedded) else None
        if any(
            address in network
            for network in (_NAT64_LOCAL_USE, _SIX_TO_FOUR, _TEREDO, _IPV4_COMPATIBLE)
        ):
            return None
    return str(address) if _plainly_public(address) else None


def public_addresses(candidates: list[str]) -> list[str]:
    """The public ones among *candidates* (a resolver's answer), as the
    addresses to connect to, in order and without duplicates."""
    allowed: list[str] = []
    for candidate in candidates:
        checked = public_address(candidate)
        if checked is not None and checked not in allowed:
            allowed.append(checked)
    return allowed
