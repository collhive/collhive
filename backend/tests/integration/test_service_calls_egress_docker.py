"""A service sandbox WITH an allowlist, on a real daemon: the proxychains config is written with
the egress proxy as an IP
literal, and a call runs through `prlimit` + `proxychains4` to a destination
the rule allows - and only that one.

Reuses the egress world of `test_sandbox_egress_docker.py` (the real egress
proxy container, the rules file, an image with proxychains4 and python3 built
through apt; skipped offline). The shim's run command is a stand-in script.
"""

from __future__ import annotations

import pytest

from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest
from backend.tests.integration.test_sandbox_egress_docker import (  # noqa: F401
    _HOST_NAME,
    _host_echo_server,
    egress_proxychains,
)

_CONNECT = (
    'cat > /dev/null; python3 -c "\n'
    "import socket, sys\n"
    "try:\n"
    "    s = socket.create_connection(('{host}', {port}), 8)\n"
    "    s.sendall(b'hi\\\\n'); print(s.recv(100).decode().strip())\n"
    "except OSError as e:\n"
    "    print('FAILED', type(e).__name__)\n"
    '"'
)


# A client that talks to the egress proxy itself, as one with its own resolver does: the address
# comes from $HTTPS_PROXY, and `CONNECT <host>:<port>` is its first line.
_DIRECT = (
    'cat > /dev/null; python3 -c "\n'
    "import os, socket, sys\n"
    "from urllib.parse import urlsplit\n"
    "u = urlsplit(os.environ['HTTPS_PROXY'])\n"
    "s = socket.create_connection((u.hostname, u.port), 8)\n"
    "s.sendall(b'CONNECT {host}:{port} HTTP/1.1\\\\r\\\\nHost: x\\\\r\\\\n\\\\r\\\\n')\n"
    "head = b''\n"
    "while not head.endswith(b'\\\\r\\\\n\\\\r\\\\n'):\n"
    "    c = s.recv(1)\n"
    "    if not c:\n"
    "        print('CLOSED'); sys.exit(0)\n"
    "    head += c\n"
    "status = head.split()[1].decode()\n"
    "if status == '200':\n"
    "    s.sendall(b'hi\\\\n'); print(status, s.recv(100).decode().strip())\n"
    "else:\n"
    "    print(status)\n"
    '"'
)

_ENV = (
    "cat > /dev/null; "
    'echo "[$HTTPS_PROXY] [$https_proxy] [$HTTP_PROXY] [$http_proxy] [$NO_PROXY] [$no_proxy]"'
)


async def _call(egress, sandbox_id: str, script: str):
    egress.service._run_commands["python"] = ("/bin/sh", "-c", script, "sh")  # noqa: SLF001
    response = await egress.service.call(
        sandbox_id,
        CallRequest.model_validate(
            {"payload": {"credential": "x"}, "timeout_seconds": 30, "runtime": "python"}
        ),
    )
    await egress.service.settle()
    return response


@pytest.mark.asyncio
async def test_a_call_reaches_only_its_allowlisted_destination_through_proxychains(
    egress_proxychains,  # noqa: F811
):
    egress = egress_proxychains
    with _host_echo_server() as (_host_ip, port):
        info = await egress.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": egress.env_id,
                    "definition_hash": egress.image_hash,
                    "session_id": "svc-egress",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "internet_access": True,
                    "egress": {"kind": "allowlist", "entries": [f"{_HOST_NAME}:{port}"]},
                    "service": {"max_concurrent_calls": 1},
                }
            )
        )
        sandbox_id = info.sandbox_id
        egress.sandboxes.append(sandbox_id)

        # The config: the proxy's address on THIS sandbox's network, as a
        # literal; owned by the sandbox user, readable but not writable by a call.
        inspected = await egress.inspect(sandbox_id)
        network = inspected["HostConfig"]["NetworkMode"]
        proxy_ip = await egress.ip_on(egress.proxy_name, network)
        conf = await egress.service.exec(
            sandbox_id,
            [
                "/bin/sh",
                "-c",
                "cat /tmp/collhive-proxychains.conf; stat -c '%a %u' $0",
                "/tmp/collhive-proxychains.conf",
            ],
            10,
        )
        assert f"http {proxy_ip} 3128" in conf.stdout, conf
        assert conf.stdout.splitlines()[-1] == "644 65534"
        assert not any("PROXY" in e.upper() for e in inspected["Config"]["Env"])

        listed = await _call(egress, sandbox_id, _CONNECT.format(host=_HOST_NAME, port=port))
        if listed.stdout.strip().startswith("FAILED"):
            pytest.skip(f"this host does not let a container reach its own address: {listed}")
        assert listed.outcome == "completed" and listed.stdout.strip() == "ECHO:hi", listed
        for host, other_port in ((_HOST_NAME, port + 1), ("elsewhere.test", port)):
            refused = await _call(egress, sandbox_id, _CONNECT.format(host=host, port=other_port))
            assert refused.stdout.strip().startswith("FAILED"), (host, other_port, refused)


@pytest.mark.asyncio
async def test_a_call_that_connects_to_the_proxy_directly_gets_the_same_allowlist(
    egress_proxychains,  # noqa: F811
):
    egress = egress_proxychains
    with _host_echo_server() as (_host_ip, port):
        info = await egress.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": egress.env_id,
                    "definition_hash": egress.image_hash,
                    "session_id": "svc-egress-direct",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "internet_access": True,
                    "egress": {"kind": "allowlist", "entries": [f"{_HOST_NAME}:{port}"]},
                    "service": {"max_concurrent_calls": 1, "proxy_env": True},
                }
            )
        )
        sandbox_id = info.sandbox_id
        egress.sandboxes.append(sandbox_id)
        network = (await egress.inspect(sandbox_id))["HostConfig"]["NetworkMode"]
        proxy_ip = await egress.ip_on(egress.proxy_name, network)

        # A service of context API 3: HTTPS_PROXY (and no HTTP_PROXY: plain http stays on
        # proxychains) and the loopback bypass.
        seen = await _call(egress, sandbox_id, _ENV)
        proxy = f"http://{proxy_ip}:3128"
        bypass = "localhost,127.0.0.1,::1,127.0.0.0/8"
        assert seen.stdout.strip() == f"[{proxy}] [{proxy}] [] [] [{bypass}] [{bypass}]", seen

        allowed = await _call(egress, sandbox_id, _DIRECT.format(host=_HOST_NAME, port=port))
        if allowed.stdout.strip() in ("", "502", "504"):
            pytest.skip(f"this host does not let a container reach its own address: {allowed}")
        assert allowed.stdout.strip() == "200 ECHO:hi", allowed
        for host, other_port in ((_HOST_NAME, port + 1), ("elsewhere.test", port)):
            refused = await _call(egress, sandbox_id, _DIRECT.format(host=host, port=other_port))
            assert refused.stdout.strip() == "403", (host, other_port, refused)


@pytest.mark.asyncio
async def test_a_service_of_an_older_context_api_gets_no_proxy_variable(
    egress_proxychains,  # noqa: F811
):
    egress = egress_proxychains
    info = await egress.service.create(
        CreateSandboxRequest.model_validate(
            {
                "environment_id": egress.env_id,
                "definition_hash": egress.image_hash,
                "session_id": "svc-egress-older-api",
                "idle_ttl": 600,
                "max_lifetime": 1200,
                "internet_access": True,
                "egress": {"kind": "allowlist", "entries": ["example.test:443"]},
                "service": {"max_concurrent_calls": 1},
            }
        )
    )
    egress.sandboxes.append(info.sandbox_id)
    seen = await _call(egress, info.sandbox_id, _ENV)
    assert seen.stdout.strip() == "[] [] [] [] [] []", seen
