"""A service's daemons in a sandbox WITH network access, on a real daemon (CI only; skipped
offline, like `test_service_calls_egress_docker.py`, whose egress world it reuses).

Two things only the proxychains path shows: a call reaches a daemon of its service on 127.0.0.1
although every socket of the call goes through the egress proxy (the `localnet` line of the
generated config sends loopback straight), and the daemon's OWN outbound traffic goes through the
same proxy and allowlist as a call's: the allowlisted destination answers, any other is refused.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest
from backend.tests.integration.test_sandbox_egress_docker import (  # noqa: F401
    _HOST_NAME,
    _host_echo_server,
    egress_proxychains,
)

PORT = 8766

# The daemon: reach out to the allowlisted echo server and to a destination the rule does not
# list (both through proxychains, so the proxy decides), log both outcomes, then serve HTTP on
# loopback.
DAEMON_PY = f"""
import socket, http.server, sys
def reach(host, port):
    try:
        s = socket.create_connection((host, port), 8)
        s.sendall(b'hi\\n'); return s.recv(100).decode().strip()
    except OSError as e:
        return 'FAILED ' + type(e).__name__
port = int(sys.argv[1])
print('allowed:', reach('{_HOST_NAME}', port), flush=True)
print('refused:', reach('elsewhere.test', port), flush=True)
import os
print('proxy env:', os.environ.get('HTTPS_PROXY'), os.environ.get('NO_PROXY'),
      'http=' + str(os.environ.get('HTTP_PROXY')), flush=True)
http.server.HTTPServer(('127.0.0.1', {PORT}), http.server.SimpleHTTPRequestHandler).serve_forever()
"""

CALL = (
    "cat > /dev/null; tr '\\0' '\\n' < /proc/$$/environ | grep -c '^LD_PRELOAD=.*proxychains' "
    f"|| true; python3 -c \"import urllib.request as u; print(u.urlopen('http://127.0.0.1:{PORT}/'"
    ').status)"'
)
# urllib honours HTTP_PROXY: the call still reaches the daemon on loopback because NO_PROXY
# lists it.


@pytest.mark.asyncio
async def test_a_call_reaches_the_daemon_on_loopback_and_the_daemon_egresses_through_the_proxy(
    egress_proxychains,  # noqa: F811
):
    egress = egress_proxychains
    with _host_echo_server() as (_host_ip, port):
        info = await egress.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": egress.env_id,
                    "definition_hash": egress.image_hash,
                    "session_id": "svc-daemon-egress",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "internet_access": True,
                    "egress": {"kind": "allowlist", "entries": [f"{_HOST_NAME}:{port}"]},
                    "service": {
                        "max_concurrent_calls": 1,
                        "proxy_env": True,
                        "daemons": [
                            {
                                "name": "web",
                                "command": ["/usr/bin/python3", "-c", DAEMON_PY, str(port)],
                                "ready": {"port": PORT, "timeout_seconds": 30},
                            }
                        ],
                    },
                }
            )
        )
        sandbox_id = info.sandbox_id
        egress.sandboxes.append(sandbox_id)
        egress.service._run_commands["python"] = ("/bin/sh", "-c", CALL, "sh")  # noqa: SLF001
        response = await egress.service.call(
            sandbox_id,
            CallRequest.model_validate(
                {"payload": {"credential": "x"}, "timeout_seconds": 60, "runtime": "python"}
            ),
        )
        await egress.service.settle()
        # The call itself runs under proxychains, and still reaches the daemon on loopback.
        assert response.outcome == "completed", response
        assert response.stdout.split() == ["1", "200"], response
        # The daemon's own traffic: the listed destination answers, any other is refused. (A host
        # that cannot reach its own address shows FAILED for both: skip, as the sibling tests do.)
        async with asyncio.timeout(30):
            while True:
                (status,) = (await egress.service.list_daemons(sandbox_id)).daemons
                if "refused:" in status.log_tail:
                    break
                await asyncio.sleep(0.2)
        if "allowed: FAILED" in status.log_tail:
            pytest.skip(f"this host does not let a container reach its own address: {status}")
        assert "allowed: ECHO:hi" in status.log_tail, status.log_tail
        assert "refused: FAILED" in status.log_tail, status.log_tail
        # The daemon sees the egress proxy variables (an address on its sandbox network, port
        # 3128) and the loopback exemption.
        assert re.search(
            r"proxy env: http://\d+\.\d+\.\d+\.\d+:3128 "
            r"localhost,127\.0\.0\.1,::1,127\.0\.0\.0/8 http=None",
            status.log_tail,
        ), status.log_tail
