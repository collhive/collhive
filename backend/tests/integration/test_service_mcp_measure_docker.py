"""Startup and memory of a stdio MCP service's call on a REAL daemon.

A measurement, not a regression test: skipped unless ``MEASURE_SERVICE_MCP=1``. For each real
server (mcp-server-time on pip, server-memory on npm) it builds the image, starts the warm
container with one call, then makes ``CALLS`` timed calls through the chat dispatch and prints,
as JSON, the median of: the wall time from call start to result as the backend sees it, the
bridge's own split (process start + handshake vs the call), and the server's and the bridge's
peak RSS.
"""

from __future__ import annotations

import json
import os
import statistics
import time
import uuid

import pytest

if os.environ.get("MEASURE_SERVICE_MCP") != "1":
    pytest.skip("set MEASURE_SERVICE_MCP=1 to measure", allow_module_level=True)

from backend.tests.fixtures.service_calls import drive  # noqa: E402
from backend.tests.integration.test_service_mcp_docker import (  # noqa: E402,F401
    _create,
    _employee_world,
    _trace,
    cleanup,
    db,
    docker,
    runner,
)

CALLS = 10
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


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(SERVERS))
async def test_measure(db, runner, cleanup, label):  # noqa: F811
    spec, tool, args = SERVERS[label]
    admin, got = await _create(db, runner, cleanup, spec)
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    world = await _employee_world(db, runner, admin, got)
    await drive(world, db, args, tool=tool)  # starts the container
    walls, start, call, server_rss, bridge_rss = [], [], [], [], []
    for _ in range(CALLS):
        audit_event_id = uuid.uuid4()
        t0 = time.monotonic()
        await drive(world, db, args, tool=tool, audit_event_id=audit_event_id)
        walls.append((time.monotonic() - t0) * 1000)
        (row,) = [r for r in await _trace(db, audit_event_id) if r.event_type == "service_call"]
        timings = row.payload["admin"]["timings"]
        start.append(timings["start_handshake_ms"])
        call.append(timings["call_ms"])
        server_rss.append(timings["server_peak_rss_kib"])
        bridge_rss.append(timings["bridge_peak_rss_kib"])
    med = statistics.median
    print(
        "MEASURE "
        + json.dumps(
            {
                "server": label,
                "calls": CALLS,
                "wall_ms_median": round(med(walls)),
                "start_handshake_ms_median": med(start),
                "call_ms_median": med(call),
                "server_peak_rss_mib_median": round(med(server_rss) / 1024, 1),
                "bridge_peak_rss_mib_median": round(med(bridge_rss) / 1024, 1),
            }
        )
    )
