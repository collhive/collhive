"""The egress proxy's settings (egress).

`EGRESS_PROXY_BIND` is the only one: where the proxy listens. The sandbox
runner reads its port too (`backend/sandbox_runner/egress.py`), to point
each internet-enabled sandbox's `HTTP_PROXY` at it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from backend.constants import DEFAULT_EGRESS_PROXY_BIND, ENV_EGRESS_PROXY_BIND, env_str


class EgressProxyConfigError(RuntimeError):
    """A proxy setting is invalid; the process must not start."""


@dataclass(frozen=True)
class ProxyBind:
    host: str
    port: int


def resolve_egress_proxy_bind() -> ProxyBind:
    """Parse `EGRESS_PROXY_BIND` (`host:port`, IPv6 as `[::]:3128`)."""
    raw = env_str(ENV_EGRESS_PROXY_BIND, DEFAULT_EGRESS_PROXY_BIND).strip()
    host, sep, port_raw = raw.rpartition(":")
    if not sep or not host:
        raise EgressProxyConfigError(
            f"{ENV_EGRESS_PROXY_BIND}={raw!r} is not host:port "
            f"(e.g. {DEFAULT_EGRESS_PROXY_BIND!r}, or '[::]:3128' for IPv6)."
        )
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    port = int(port_raw) if re.fullmatch(r"[0-9]{1,5}", port_raw) else -1
    if not 1 <= port <= 65535:
        raise EgressProxyConfigError(
            f"{ENV_EGRESS_PROXY_BIND}={raw!r} has no valid port (1-65535)."
        )
    return ProxyBind(host=host, port=port)
