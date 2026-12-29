"""Per-sandbox networks for internet-enabled sandboxes.

A sandbox whose environment has "Internet access" gets an INTERNAL bridge
network of its own — `collhive-sandbox-<key>`, labelled `collhive.managed=true`
and `collhive.sandbox_network=<key>` — whose only other member is the egress
proxy (`backend/egress_proxy/`), connected with the alias `egress-proxy`.
So the sandbox's only way out is the proxy, and two sandboxes never share a
network. The bridge carries no host address
(`com.docker.network.bridge.inhibit_ipv4`), so the sandbox cannot reach the
Docker host either: on a plain internal network the host answers on the
gateway address (proven on a real daemon by
`backend/tests/integration/test_sandbox_egress_docker.py`).

The network's key, not the container id, links the two: the network must
exist before the container is created on it. The container carries the
same key as its `collhive.sandbox_network` label.

Subnets are carved from `ENVIRONMENT_SANDBOX_NETWORK_POOL` (one
/ENVIRONMENT_SANDBOX_NETWORK_PREFIX each), choosing the first one that
overlaps no existing Docker network — never Docker's own default address
pools, which run out after a few dozen networks. A lock serialises
allocation within this runner; Docker's own overlap check backs it up
against anything else creating networks at the same moment.

The network goes with its sandbox on every removal path (`SandboxService`:
delete, expiry, the sweep, a sandbox destroyed after a failed stop, a
failed create): the proxy is disconnected, then the network removed. The
sweep (at startup and every interval) also removes orphans: a labelled
network no CollHive container names, older than the create grace.

Each network also carries its egress RULE: stored as the
network label `collhive.egress_rule` (compact JSON) and published, keyed by
the network's subnet, in the shared rules file the proxy reads
(`backend/egress_proxy/rules_file.py`). The order is the security property:
the rule is in the file BEFORE the sandbox container joins the network, and
leaves it AFTER the container is gone and BEFORE the network is removed and
its /29 freed. The file is rebuilt in full from the live labelled networks
(and the current `denied_networks`: the sandbox pool plus every other Docker
network on the host) at startup and on every sweep, so a runner restart or a
lost file heals itself; a labelled network without a rule label (one a
legacy runner made) is rebuilt as `public_web`, what it always had.

No proxy configured (`EGRESS_PROXY_CONTAINER` unset, e.g. `make dev`'s
in-process runner) or found (missing, stopped, or not labelled
`collhive.egress_proxy=true`): the start is refused (`EgressUnavailableError`),
never given an open network.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import uuid
from collections.abc import Iterable, Mapping
from ipaddress import IPv4Network
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from backend.constants import (
    EGRESS_MIN_DOCKER_ENGINE_VERSION,
    EGRESS_PROXY_ALIAS,
    EGRESS_PROXY_CONTAINER_LABEL,
    EGRESS_REPORTS_READ_MAX_BYTES,
    ENV_EGRESS_PROXY_CONTAINER,
    ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL,
    ENVIRONMENT_LABEL_CREATED_AT,
    ENVIRONMENT_LABEL_EGRESS_RULE,
    ENVIRONMENT_LABEL_MANAGED,
    ENVIRONMENT_LABEL_RUNNER_ID,
    ENVIRONMENT_LABEL_SANDBOX_NETWORK,
    ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX,
    ENVIRONMENT_SANDBOX_NETWORK_PREFIX,
    SANDBOX_CREATE_GRACE_SECONDS,
)
from backend.egress_proxy.rules_file import serialise_document, write_rules_file
from backend.egress_proxy.sandbox_rules import (
    EgressRule,
    RuleError,
    public_web_rule,
    rule_from_json,
)
from backend.sandbox_runner.config import EgressSettings, runner_owns
from backend.sandbox_runner.docker_backend import DockerError, SandboxEgress, container_data
from backend.sandbox_runner.lease import Clock

logger = logging.getLogger(__name__)

_NETWORK_FILTER = {"label": [f"{ENVIRONMENT_LABEL_SANDBOX_NETWORK}"]}
# How many subnets to try when Docker reports an overlap the listing did not
# show (another process created a network meanwhile).
_ALLOCATION_ATTEMPTS = 3
# Docker's network driver option: no address on the host side of the bridge.
_INHIBIT_IPV4 = "com.docker.network.bridge.inhibit_ipv4"

EGRESS_UNAVAILABLE_PREFIX = "Internet access needs the egress proxy: "


class EgressUnavailableError(Exception):
    """An internet-enabled sandbox cannot start: there is no usable egress
    proxy. `str()` starts "Internet access needs the egress proxy: …"."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{EGRESS_UNAVAILABLE_PREFIX}{reason}")


class SandboxNetworkPoolExhaustedError(Exception):
    """No free subnet is left in the per-sandbox network pool."""


def _subnets(network: Mapping[str, Any]) -> Iterable[IPv4Network]:
    for config in (network.get("IPAM") or {}).get("Config") or []:
        try:
            subnet = ipaddress.ip_network(config.get("Subnet") or "", strict=False)
        except ValueError:
            continue
        if isinstance(subnet, IPv4Network):
            yield subnet


def _labels(network: Mapping[str, Any]) -> Mapping[str, str]:
    return network.get("Labels") or {}


def _all_subnets(network: Mapping[str, Any]) -> Iterable[str]:
    """Every subnet of a Docker network, either family, as text."""
    for config in (network.get("IPAM") or {}).get("Config") or []:
        try:
            yield str(ipaddress.ip_network(config.get("Subnet") or "", strict=False))
        except ValueError:
            continue


_ENGINE_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def engine_version(raw: str) -> tuple[int, int, int] | None:
    """`26.1.5+dfsg1` -> (26, 1, 5); None when it does not start with one."""
    match = _ENGINE_VERSION.match(raw.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


class SandboxNetworks:
    """The runner's per-sandbox networks, over its Docker handle."""

    def __init__(
        self, docker: Any, settings: EgressSettings, clock: Clock, runner_id: str = "default"
    ) -> None:
        self._handle = docker
        self.runner_id = runner_id
        self.settings = settings
        self._clock = clock
        self._allocating = asyncio.Lock()
        # Keys of networks being set up: no container names them yet, but
        # they are not orphans.
        self.pending: set[str] = set()
        # The rules file's content: network key -> (subnet, rule). Every
        # change goes through `_rules_lock` and is written before it is
        # kept; keys in `_closing` are never put back by a rebuild.
        self._rules: dict[str, tuple[str, EgressRule]] = {}
        self._denied: list[str] = []
        # False until one rebuild from the live networks succeeded (after a
        # runner restart `_rules` is empty, not authoritative): until then a
        # publish or a removal rebuilds first, so it can never rewrite the
        # file from an empty state and drop live sandboxes' rules.
        self._loaded = False
        self._rules_lock = asyncio.Lock()
        self._closing: set[str] = set()

    def _docker(self) -> Any:
        return self._handle.client()

    # -- the daemon --

    async def check_engine(self) -> None:
        """Refuse internet access on a Docker Engine older than
        EGRESS_MIN_DOCKER_ENGINE_VERSION (CVE-2024-29018: its embedded DNS
        answered external names on internal networks). Read on every
        internet-enabled start (one API call), so a daemon downgraded under
        a running runner is caught; an unparseable version is refused too."""
        engine = str((await self._docker().version()).get("Version") or "")
        version = engine_version(engine)
        if version is None or version < EGRESS_MIN_DOCKER_ENGINE_VERSION:
            major, minor, _patch = EGRESS_MIN_DOCKER_ENGINE_VERSION
            minimum = f"{major}.{minor}"
            raise EgressUnavailableError(
                f"Docker Engine {minimum} or newer is required for internet access "
                f"(CVE-2024-29018); this daemon reports {engine or 'no version'!r}."
            )

    # -- the proxy --

    async def find_proxy(self) -> str:
        """The proxy container's id, or `EgressUnavailableError` saying why not."""
        name = self.settings.proxy_container
        if not name:
            raise EgressUnavailableError(
                f"none is configured on this sandbox runner (set {ENV_EGRESS_PROXY_CONTAINER} "
                "and run the egress-proxy service)."
            )
        try:
            container = await self._docker().containers.get(name)
        except DockerError as exc:
            if exc.status == 404:
                raise EgressUnavailableError(f"its container {name!r} was not found.") from exc
            raise
        data = container_data(container)
        labels = (data.get("Config") or {}).get("Labels") or {}
        if labels.get(EGRESS_PROXY_CONTAINER_LABEL) != "true":
            raise EgressUnavailableError(
                f"the container {name!r} is not labelled {EGRESS_PROXY_CONTAINER_LABEL}=true."
            )
        if not (data.get("State") or {}).get("Running"):
            raise EgressUnavailableError(f"its container {name!r} is not running.")
        return str(data.get("Id") or container.id)

    # -- allocation --

    async def _free_subnet(self, excluded: set[IPv4Network]) -> IPv4Network:
        taken = set(excluded)
        for network in await self._docker().networks.list():
            taken.update(_subnets(network))
        pool = self.settings.pool
        for candidate in pool.subnets(new_prefix=ENVIRONMENT_SANDBOX_NETWORK_PREFIX):
            if not any(candidate.overlaps(used) for used in taken):
                return candidate
        raise SandboxNetworkPoolExhaustedError(
            f"No free /{ENVIRONMENT_SANDBOX_NETWORK_PREFIX} is left in "
            f"{ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL}={pool} for another internet-enabled "
            "sandbox; end some sessions or widen the pool."
        )

    def _create_config(self, key: str, subnet: IPv4Network, rule: EgressRule) -> dict[str, Any]:
        return {
            "Name": f"{ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX}{key}",
            "Driver": "bridge",
            "Internal": True,
            "Attachable": False,
            "EnableIPv6": False,
            "CheckDuplicate": True,
            "IPAM": {"Driver": "default", "Config": [{"Subnet": str(subnet)}]},
            "Options": {_INHIBIT_IPV4: "true"},
            "Labels": {
                ENVIRONMENT_LABEL_MANAGED: "true",
                ENVIRONMENT_LABEL_RUNNER_ID: self.runner_id,
                ENVIRONMENT_LABEL_SANDBOX_NETWORK: key,
                ENVIRONMENT_LABEL_CREATED_AT: str(int(self._clock())),
                ENVIRONMENT_LABEL_EGRESS_RULE: json.dumps(rule.to_json(), separators=(",", ":")),
            },
        }

    async def open(self, rule: EgressRule | None = None) -> SandboxEgress:
        """Create a sandbox's network, publish its egress *rule* (default
        `public_web`) and connect the proxy to it. The key stays `pending`
        until the caller calls `release` (after creating the sandbox on it,
        or after `close` on a failure). The rule is in the rules file before
        this returns, so before any container can join the network."""
        rule = rule or public_web_rule()
        await self.check_engine()
        proxy_id = await self.find_proxy()
        key = uuid.uuid4().hex
        self.pending.add(key)
        try:
            network, subnet = await self._create(key, rule)
            try:
                await self._publish(key, str(subnet), rule)
            except (OSError, DockerError) as exc:
                # A rule never committed for a brand-new key cannot be in the
                # file: nothing to take out before the network goes.
                await self.close(key, unpublished=True)
                raise EgressUnavailableError(
                    f"its egress rule could not be written to the rules file ({exc})."
                ) from exc
            try:
                await network.connect(
                    {"Container": proxy_id, "EndpointConfig": {"Aliases": [EGRESS_PROXY_ALIAS]}}
                )
            except DockerError as exc:
                await self.close(key)
                raise EgressUnavailableError(
                    f"it could not be connected to the sandbox's network ({exc.message})."
                ) from exc
        except BaseException:
            self.pending.discard(key)
            raise
        logger.info("sandbox network %s created", key)
        return SandboxEgress(key=key, proxy_url=self.settings.proxy_url)

    async def _create(self, key: str, rule: EgressRule) -> tuple[Any, IPv4Network]:
        excluded: set[IPv4Network] = set()
        async with self._allocating:
            for attempt in range(_ALLOCATION_ATTEMPTS):
                subnet = await self._free_subnet(excluded)
                try:
                    network = await self._docker().networks.create(
                        self._create_config(key, subnet, rule)
                    )
                    return network, subnet
                except DockerError as exc:
                    # An overlap the listing missed: another creator was quicker.
                    if "overlap" not in str(exc.message).lower() or (
                        attempt == _ALLOCATION_ATTEMPTS - 1
                    ):
                        raise
                    excluded.add(subnet)
        raise AssertionError("unreachable")

    def release(self, key: str) -> None:
        self.pending.discard(key)

    async def proxy_endpoint(self, key: str) -> tuple[str, int]:
        """The egress proxy's address ON sandbox network *key*, as an IP
        literal and its port (proxychains-ng cannot use the
        `egress-proxy` alias). Read from the network's own member list, for
        the proxy container this runner trusts; `EgressUnavailableError` when
        it is not attached."""
        proxy_id = await self.find_proxy()
        try:
            handle = await self._docker().networks.get(
                f"{ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX}{key}"
            )
            info = await handle.show()
        except DockerError as exc:
            raise EgressUnavailableError(
                f"the sandbox's network could not be read ({exc.message})."
            ) from exc
        member = (info.get("Containers") or {}).get(proxy_id) or {}
        try:
            address = ipaddress.ip_interface(str(member.get("IPv4Address") or "")).ip
        except ValueError as exc:
            raise EgressUnavailableError(
                "the proxy has no address on the sandbox network."
            ) from exc
        if address.version != 4:
            raise EgressUnavailableError("the proxy has no IPv4 address on the sandbox network.")
        port = urlsplit(self.settings.proxy_url).port
        if port is None:
            raise EgressUnavailableError("the proxy URL has no port.")
        return str(address), port

    # -- removal --

    async def close(self, key: str, *, unpublished: bool = False) -> bool:
        """Disconnect whatever is still attached (the proxy) and remove the
        network. Never raises: a failure is logged and the sweep retries."""
        self._closing.add(key)
        try:
            return await self._close(key, unpublished=unpublished)
        finally:
            self._closing.discard(key)

    async def _close(self, key: str, *, unpublished: bool = False) -> bool:
        name = f"{ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX}{key}"
        try:
            network = await self._docker().networks.get(name)
            info = await network.show()
        except DockerError as exc:
            if exc.status != 404:
                logger.warning("could not inspect sandbox network %s: %s", key, exc)
            else:
                await self._forget(key)  # the network is gone: so is its rule
            return False
        except Exception:  # noqa: BLE001 - the sweep retries
            logger.warning("could not inspect sandbox network %s", key, exc_info=True)
            return False
        if _labels(info).get(ENVIRONMENT_LABEL_SANDBOX_NETWORK) != key:
            return False  # never touch a network that is not ours
        # The rule leaves the file BEFORE the network (and its /29) goes: a
        # rule that cannot be removed keeps the network, the sweep retries.
        if not (unpublished and key not in self._rules) and not await self._forget(key):
            return False
        try:
            for endpoint in info.get("Containers") or {}:
                try:
                    await network.disconnect({"Container": endpoint, "Force": True})
                except DockerError as exc:
                    if exc.status != 404:
                        raise
            await network.delete()
        except Exception:  # noqa: BLE001 - one network must never stop the caller
            logger.warning(
                "could not remove sandbox network %s; the sweep retries", key, exc_info=True
            )
            return False
        logger.info("sandbox network %s removed", key)
        return True

    # -- the rules file --

    async def _write(self, denied: list[str], rules: Mapping[str, EgressRule]) -> None:
        content = serialise_document(denied, rules)
        await asyncio.to_thread(write_rules_file, self.settings.rules_file, content)

    def _by_subnet(self, entries: Mapping[str, tuple[str, EgressRule]]) -> dict[str, EgressRule]:
        return {subnet: rule for subnet, rule in entries.values()}

    def _denied_for(self, networks: Iterable[Mapping[str, Any]]) -> list[str]:
        """The sandbox pool plus the subnet of every Docker network on the
        host (the per-sandbox ones too): CollHive's own compose networks
        (its database included) are unreachable even through a listed
        `host:port`."""
        # Every network, the live sandbox ones included: after a pool change an
        # old /29 outside the current pool must stay unreachable too.
        denied = {str(self.settings.pool)}
        for network in networks:
            denied.update(_all_subnets(network))
        return sorted(denied)

    async def _publish(self, key: str, subnet: str, rule: EgressRule) -> None:
        """Put one network's rule into the file (raises OSError)."""
        async with self._rules_lock:
            if not self._loaded:
                await self._rebuild_locked()
            denied = self._denied_for(await self._docker().networks.list())
            entries = {**self._rules, key: (subnet, rule)}
            await self._write(denied, self._by_subnet(entries))
            self._rules, self._denied = entries, denied

    async def _forget(self, key: str) -> bool:
        """Take one network's rule out of the file. False when the file
        could not be written (the rule is still in force)."""
        try:
            async with self._rules_lock:
                if not self._loaded:
                    await self._rebuild_locked()
                if key not in self._rules:
                    return True
                entries = {k: v for k, v in self._rules.items() if k != key}
                await self._write(self._denied, self._by_subnet(entries))
                self._rules = entries
        except (OSError, DockerError):
            logger.warning(
                "could not remove the egress rule of sandbox network %s; the sweep retries",
                key,
                exc_info=True,
            )
            return False
        return True

    async def refresh_rules(self) -> None:
        """Rebuild the whole rules file from the live labelled sandbox
        networks and the current `denied_networks` (startup and every
        sweep). Without a configured proxy there is no file: nothing to do.
        A failure is logged; the next sweep retries."""
        if not self.settings.proxy_container:
            return
        try:
            async with self._rules_lock:
                await self._rebuild_locked()
        except Exception:  # noqa: BLE001 - one failed rebuild must not stop the sweep
            logger.warning(
                "could not rebuild the egress rules file; retrying next sweep", exc_info=True
            )

    async def _rebuild_locked(self) -> None:
        """Rebuild and write the file from the live networks (the caller
        holds `_rules_lock`); raises on a Docker or write failure."""
        networks = list(await self._docker().networks.list())
        entries = self._entries_from(networks)
        denied = self._denied_for(networks)
        await self._write(denied, self._by_subnet(entries))
        self._rules, self._denied, self._loaded = entries, denied, True

    def _entries_from(
        self, networks: Iterable[Mapping[str, Any]]
    ) -> dict[str, tuple[str, EgressRule]]:
        entries: dict[str, tuple[str, EgressRule]] = {}
        for network in networks:
            labels = _labels(network)
            key = labels.get(ENVIRONMENT_LABEL_SANDBOX_NETWORK, "")
            if labels.get(ENVIRONMENT_LABEL_MANAGED) != "true" or not key or key in self._closing:
                continue
            # Only a network shaped like the ones `open` creates.
            if network.get("Name") != f"{ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX}{key}":
                continue
            subnet = next((str(item) for item in _subnets(network)), None)
            if subnet is None:
                continue
            raw = labels.get(ENVIRONMENT_LABEL_EGRESS_RULE)
            try:
                rule = public_web_rule() if raw is None else rule_from_json(json.loads(raw))
            except (ValueError, RuleError):
                # Fail closed: no rule, so the proxy refuses that network.
                logger.warning("sandbox network %s has an unreadable egress rule label", key)
                continue
            entries[key] = (subnet, rule)
        return entries

    async def list_networks(self) -> list[Mapping[str, Any]]:
        """Every labelled sandbox network THIS runner owns (one without a
        runner label is the "default" runner's). The sweep lists these BEFORE the
        containers: a network created after this listing is not
        swept, and its container — created after it — cannot be missing from
        a container listing taken later."""
        return [
            network
            for network in await self._docker().networks.list(filters=_NETWORK_FILTER)
            if _labels(network).get(ENVIRONMENT_LABEL_MANAGED) == "true"
            and _labels(network).get(ENVIRONMENT_LABEL_SANDBOX_NETWORK)
            and runner_owns(_labels(network), self.runner_id)
        ]

    async def list_foreign_networks(self) -> list[Mapping[str, Any]]:
        """Labelled sandbox networks another runner owns (see `list_networks`)."""
        return [
            network
            for network in await self._docker().networks.list(filters=_NETWORK_FILTER)
            if _labels(network).get(ENVIRONMENT_LABEL_MANAGED) == "true"
            and _labels(network).get(ENVIRONMENT_LABEL_SANDBOX_NETWORK)
            and not runner_owns(_labels(network), self.runner_id)
        ]

    async def reattach_proxy(
        self, networks: list[Mapping[str, Any]], referenced: set[str]
    ) -> list[str]:
        """Connect the CURRENT proxy, with its alias, to every live sandbox
        network that lacks it: recreating the proxy container (a
        compose upgrade) drops it from every network, which would silently
        cut off running sandboxes. Returns the keys re-attached; without a
        usable proxy, nothing (a start still refuses on its own)."""
        try:
            proxy_id = await self.find_proxy()
        except EgressUnavailableError as exc:
            if referenced:
                logger.warning("cannot re-attach the egress proxy to sandbox networks: %s", exc)
            return []
        reattached = []
        for network in networks:
            key = _labels(network)[ENVIRONMENT_LABEL_SANDBOX_NETWORK]
            if key not in referenced:
                continue
            try:
                handle = await self._docker().networks.get(network["Name"])
                info = await handle.show()
                if proxy_id in (info.get("Containers") or {}):
                    continue
                # Only a network shaped like the ones `open` creates:
                # internal, and named for its own key. A labelled
                # network made by anyone else never gets the proxy.
                expected = f"{ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX}{key}"
                if info.get("Internal") is not True or info.get("Name") != expected:
                    logger.warning(
                        "not attaching the egress proxy to network %r: it is labelled as a "
                        "sandbox network but is not an internal network named %s",
                        info.get("Name"),
                        expected,
                    )
                    continue
                await handle.connect(
                    {"Container": proxy_id, "EndpointConfig": {"Aliases": [EGRESS_PROXY_ALIAS]}}
                )
            except Exception:  # noqa: BLE001 - one network must never stop the sweep
                logger.warning(
                    "could not re-attach the egress proxy to sandbox network %s", key, exc_info=True
                )
                continue
            logger.info("egress proxy re-attached to sandbox network %s", key)
            reattached.append(key)
        return reattached

    async def sweep_orphans(
        self, networks: list[Mapping[str, Any]], referenced: set[str]
    ) -> list[str]:
        """Remove every labelled sandbox network (*networks*, listed before
        the containers) that no CollHive container names (*referenced*), is not
        being set up, and is older than the create grace. Returns the keys
        removed."""
        removed = []
        now = self._clock()
        for network in networks:
            labels = _labels(network)
            key = labels.get(ENVIRONMENT_LABEL_SANDBOX_NETWORK, "")
            if labels.get(ENVIRONMENT_LABEL_MANAGED) != "true" or not key:
                continue
            if key in referenced or key in self.pending:
                continue
            try:
                created = float(labels.get(ENVIRONMENT_LABEL_CREATED_AT, "0"))
            except ValueError:
                created = 0.0
            if now - created < SANDBOX_CREATE_GRACE_SECONDS:
                continue
            if await self.close(key):
                removed.append(key)
        return removed


#: The report `GET /egress/refusals` answers when the proxy has written none.
EMPTY_REFUSAL_REPORT = b'{"version":1,"refusals":{}}'


def read_refusal_report(path: Path) -> bytes:
    """The proxy's refusal report file as it is, or the empty report when it is missing,
    unreadable or over `EGRESS_REPORTS_READ_MAX_BYTES` (the proxy caps it; a bigger one is not
    its). Not interpreted: the backend parses it."""
    try:
        with open(path, "rb") as handle:
            content = handle.read(EGRESS_REPORTS_READ_MAX_BYTES + 1)
    except FileNotFoundError:
        return EMPTY_REFUSAL_REPORT
    except OSError as exc:
        logger.warning("the egress refusal report could not be read (%s)", exc.strerror or exc)
        return EMPTY_REFUSAL_REPORT
    if len(content) > EGRESS_REPORTS_READ_MAX_BYTES:
        logger.warning("the egress refusal report is over its size cap; ignoring it")
        return EMPTY_REFUSAL_REPORT
    return content or EMPTY_REFUSAL_REPORT
