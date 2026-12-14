# ruff: noqa: F811 - the imported fixtures are used as parameters
"""First-call and warm-call time of a kept-open stdio MCP service, and the memory of N idle
sessions, on a REAL daemon.

A measurement, not a regression test: skipped unless ``MEASURE_SERVICE_MCP=1``. For each real
server (mcp-server-time on pip, server-memory and server-sequential-thinking on npm) it builds the
image and measures, through the chat dispatch:

- ``per_call``: the median wall time of ``CALLS`` calls (a fresh bridge and server each);
- ``per_user``: the wall time of the first call (it starts the process) and the median of
  ``CALLS`` warm calls after it;
- the memory of ``SESSIONS`` employees' idle processes: the container's memory before and after
  (the runner's stats), and the resident memory of each bridge and each server read from /proc.

Prints one ``MEASURE`` JSON line per server.
"""

from __future__ import annotations

import json
import os
import statistics
import time

import pytest

if os.environ.get("MEASURE_SERVICE_MCP") != "1":
    pytest.skip("set MEASURE_SERVICE_MCP=1 to measure", allow_module_level=True)

from backend.schemas.tool_services import ServicePatch  # noqa: E402
from backend.services import tool_services as svc  # noqa: E402
from backend.tests.fixtures.persona_access import connect  # noqa: E402
from backend.tests.fixtures.service_calls import drive  # noqa: E402
from backend.tests.integration.test_service_mcp_docker import (  # noqa: E402,F401
    _create,
    _employee_world,
    cleanup,
    db,
    docker,
)
from backend.tests.integration.test_service_mcp_sessions_docker import (  # noqa: E402,F401
    _no_admin_audit_writes,
    _sandbox_of,
    kept,
)
from backend.tests.integration.test_user_personas_service import make_user  # noqa: E402

CALLS = 10
SESSIONS = 5
SERVERS = {
    "mcp-server-time (pip)": (
        'package: "mcp-server-time==2026.10.28"\ncommand: ["mcp-server-time"]\n',
        "get_current_time",
        {"timezone": "Europe/Berlin"},
    ),
    "server-memory (npm)": (
        'package: "@modelcontextprotocol/server-memory@2.0.1"\ncommand: ["mcp-server-memory"]\n'
        'env: {MEMORY_FILE_PATH: "/tmp/none.jsonl"}\n',
        "read_graph",
        {},
    ),
    "server-sequential-thinking (npm)": (
        'package: "@modelcontextprotocol/server-sequential-thinking@2.0.0"\n'
        'command: ["mcp-server-sequential-thinking"]\n',
        "sequentialthinking",
        {"thought": "x", "nextThoughtNeeded": False, "thoughtNumber": 1, "totalThoughts": 1},
    ),
}

# Every process of a leased pool uid: its resident memory (KiB) and what it runs.
_RSS = (
    "for p in /proc/[0-9]*; do u=; r=; "
    "while read -r k v _; do case $k in Uid:) u=$v;; VmRSS:) r=$v;; esac; done < $p/status; "
    '[ "${u:-0}" -ge 200000 ] 2>/dev/null && '
    "echo \"$u $r $(tr '\\0' ' ' < $p/cmdline | cut -c1-160)\"; done; true"
)


async def _employee(db, world):
    user = await make_user(db)
    await connect(db, user.id, world.persona.id)
    return user


async def _timed(world, db, args, tool, user=None) -> float:
    started = time.monotonic()
    await drive(world, db, args, tool=tool, user=user)
    return (time.monotonic() - started) * 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(SERVERS))
async def test_measure(db, kept, cleanup, label):  # noqa: F811
    spec, tool, args = SERVERS[label]
    admin, got = await _create(db, kept.client, cleanup, spec)
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    world = await _employee_world(db, kept.client, admin, got)
    assert world.service.lifecycle == "per_user"

    # Fresh process per call.
    await svc.update_service(admin, got.id, ServicePatch(lifecycle="per_call"))
    await drive(world, db, args, tool=tool)  # starts the container
    per_call = [await _timed(world, db, args, tool) for _ in range(CALLS)]

    # A process per employee.
    await svc.update_service(admin, got.id, ServicePatch(lifecycle="per_user"))
    await drive(world, db, args, tool=tool)  # starts the new container
    await kept.service.sessions.end_all()
    first = await _timed(world, db, args, tool)
    warm = [await _timed(world, db, args, tool) for _ in range(CALLS)]

    # N idle sessions.
    sandbox = await _sandbox_of(world)
    await kept.service.sessions.end_all()
    before = (await kept.client.sandbox_stats(sandbox)).memory_used_bytes
    users = [world.user] + [await _employee(db, world) for _ in range(SESSIONS - 1)]
    for user in users:
        await drive(world, db, args, tool=tool, user=user)
    after = (await kept.client.sandbox_stats(sandbox)).memory_used_bytes
    listing = (await kept.client.exec(sandbox, ["/bin/sh", "-c", _RSS], 20)).stdout.splitlines()
    rows = [line.split(None, 2) for line in listing if line.strip()]
    bridges = [int(r[1]) for r in rows if "bridge.py" in r[2]]
    servers = [int(r[1]) for r in rows if "bridge.py" not in r[2] and r[1].isdigit()]
    med = statistics.median
    print(
        "MEASURE "
        + json.dumps(
            {
                "server": label,
                "per_call_wall_ms_median": round(med(per_call)),
                "per_user_first_call_ms": round(first),
                "per_user_warm_call_ms_median": round(med(warm)),
                "sessions": SESSIONS,
                "container_mem_mib_before": round(before / 2**20, 1),
                "container_mem_mib_after": round(after / 2**20, 1),
                "container_mem_mib_per_session": round((after - before) / SESSIONS / 2**20, 1),
                "bridge_rss_mib_each": round(med(bridges) / 1024, 1) if bridges else None,
                "server_rss_mib_each": round(med(servers) / 1024, 1) if servers else None,
                "processes": len(rows),
            }
        )
    )
