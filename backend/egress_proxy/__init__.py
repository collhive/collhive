"""The egress proxy of internet-enabled sandboxes (egress).

A process role of its own (`PROCESS_ROLE=egress-proxy`, run as
`python -m backend.egress_proxy`, from the backend image; decisions
2026-10-13 and 2026-10-14). A sandbox whose environment has
"Internet access" sits on an internal Docker network of its own whose only
other member is this proxy, so the proxy is its only way out.

- `rules` — the destination rule: only public addresses
  (`ipaddress.is_global`, embedded IPv4 unwrapped), only allowed ports.
- `sandbox_rules` — the per-sandbox rule: the entry
  grammar, parser and matcher shared with the sandbox runner. `public_web`
  is today's rule; `allowlist` lists `host`, `*.host`, `host:port` and
  `ip:port` entries.
- `rules_file` — the shared rules file the runner writes and the proxy
  reads (fail closed): a rule per sandbox network, plus `denied_networks`.
- `proxy` — the server: HTTP `CONNECT` tunnels and absolute-form plain
  HTTP, connecting to exactly the address it checked, with every bound.
- `config` — `EGRESS_PROXY_BIND`, also read by the sandbox runner for the
  port it points each sandbox's `HTTP_PROXY` at.
- `__main__` — the process entrypoint.

Plain asyncio and the standard library: no database, no Docker, no HTTP
framework. Import-linter contract 11 (`.importlinter`) keeps it that way.
"""
