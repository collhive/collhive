"""A workspace's site allowlist: the sites a workspace with internet access may reach.

``execution_environments.network_allowlist`` is NULL (the whole public web, what a workspace
always had) or a list of entries, ``host`` or ``*.host`` (one label), stored in canonical form
(lower-case, IDNA, a repeat dropped). The grammar is the services' allowlist
(``backend.egress_proxy.sandbox_rules.parse_entry``) narrowed to what a workspace may reach:
names only, ports 80 and 443, public addresses (``parse_public_entry``); a port or an IP literal
is refused with "a workspace reaches public sites only: use a host name, without a port". The
runner and the proxy enforce the same rule again, so this check is the admin's early answer, not
the only gate.

Pure functions: the service layer, the Studio Assistant and the definitions import all go
through ``validate_network_allowlist``.
"""

from __future__ import annotations

from collections.abc import Sequence

from backend.constants import EGRESS_RULE_MAX_ENTRIES
from backend.egress_proxy.sandbox_rules import RuleError, parse_public_entry
from backend.environments.validation import EnvironmentDefinitionError
from backend.sandbox_runner.schemas import AllowlistEgress, EgressRequest

FIELD = "network_allowlist"


def canonical_workspace_allowlist(entries: Sequence[str]) -> list[str]:
    """The list as stored: each entry parsed by the workspace grammar and written back
    canonically, in the given order, an entry that is the same host as an earlier one dropped.
    ``EnvironmentDefinitionError`` for an empty list (use internet off, or public web), more
    than ``EGRESS_RULE_MAX_ENTRIES`` entries, or an entry outside the grammar."""
    if not entries:
        raise EnvironmentDefinitionError(
            "network_allowlist_empty",
            FIELD,
            "A site list needs at least one site. To give the workspace no internet, turn "
            "internet access off; to allow the whole public web, remove the list.",
        )
    if len(entries) > EGRESS_RULE_MAX_ENTRIES:
        raise EnvironmentDefinitionError(
            "too_many_network_allowlist_entries",
            FIELD,
            f"At most {EGRESS_RULE_MAX_ENTRIES} sites, got {len(entries)}.",
        )
    canonical: list[str] = []
    for index, raw in enumerate(entries):
        try:
            entry = str(parse_public_entry(raw))
        except RuleError as exc:
            raise EnvironmentDefinitionError(
                "network_allowlist_invalid", f"{FIELD}[{index}]", str(exc)
            ) from exc
        if entry not in canonical:
            canonical.append(entry)
    return canonical


def validate_network_allowlist(
    entries: Sequence[str] | None, *, internet_access: bool
) -> list[str] | None:
    """The effective list of a workspace after a create or a patch, canonical: None stays None;
    a list needs internet access on (``network_allowlist_without_internet``). Raises
    ``EnvironmentDefinitionError``."""
    if entries is None:
        return None
    canonical = canonical_workspace_allowlist(entries)
    if not internet_access:
        raise EnvironmentDefinitionError(
            "network_allowlist_without_internet",
            FIELD,
            "A site list limits a workspace's internet access, which is off: turn internet "
            "access on, or remove the list.",
        )
    return canonical


def egress_request(entries: Sequence[str] | None) -> EgressRequest | None:
    """What a session's sandbox is created with: None (no ``egress`` field, so ``public_web``,
    exactly as before) without a list, else the allowlist. The runner makes it public-only and
    reports its refusals under the environment's id."""
    if not entries:
        return None
    return AllowlistEgress(kind="allowlist", entries=list(entries))
