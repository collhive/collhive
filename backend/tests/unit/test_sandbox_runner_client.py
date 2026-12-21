"""The callers' sandbox runner client: configuration, error mapping, TLS.

The transport is the only fake: `httpx2.MockTransport` for each failure
shape, and an `httpx2.ASGITransport` over the REAL runner app for the
round trip (token sent, health parsed).
"""

from __future__ import annotations

import ssl

import httpx2
import pytest

from backend.constants import DEFAULT_SANDBOX_RUNNER_TOKEN, SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import (
    RunnerEndpoint,
    SandboxRunnerAuthError,
    SandboxRunnerClient,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
    SandboxRunnerRequestError,
    SandboxRunnerUnavailableError,
    get_runner_client,
)
from backend.sandbox_runner.sandboxes import SandboxService
from backend.services import sandbox_runners
from backend.tests.fixtures.self_signed_tls import write_self_signed_pair
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle


def _endpoint(token: str = DEFAULT_SANDBOX_RUNNER_TOKEN, name: str = "Default") -> RunnerEndpoint:
    return RunnerEndpoint(None, name, "http://sandbox-runner:8100", token)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "ENVIRONMENT",
        "SANDBOX_RUNNER_TOKEN",
        "SANDBOX_RUNNER_BIND",
        "SANDBOX_RUNNER_URL",
        "SANDBOX_RUNNER_TLS_CA",
        "ENVIRONMENTS_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)


def _app(tmp_path, token: str):
    service = SandboxService(
        EmulatedHandle(EmulatedDocker(tmp_path)), runtime="runc", max_output_bytes=1024
    )
    return create_runner_app(token=token, service=service)


def _client(handler) -> SandboxRunnerClient:
    return SandboxRunnerClient(
        "http://sandbox-runner:8100", "tok", transport=httpx2.MockTransport(handler)
    )


# --- configuration ------------------------------------------------------------


def test_not_configured_is_a_clean_typed_error():
    error = SandboxRunnerNotConfiguredError()
    assert str(error) == SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE
    assert isinstance(error, SandboxRunnerError)


def test_a_client_needs_a_runner():
    """No caller gets "the" runner: the endpoint is a required argument."""
    with pytest.raises(TypeError):
        get_runner_client()  # type: ignore[call-arg]


def test_an_endpoint_builds_a_client():
    assert isinstance(get_runner_client(_endpoint()), SandboxRunnerClient)


def test_the_client_is_cached_per_runner_and_its_updated_at():
    from datetime import UTC, datetime
    from uuid import uuid4

    runner = uuid4()
    first = RunnerEndpoint(runner, "R", "http://localhost:8100", "t", updated_at=datetime.now(UTC))
    assert get_runner_client(first) is get_runner_client(first)
    edited = RunnerEndpoint(
        runner, "R", "http://localhost:8100", "new", updated_at=datetime(2030, 1, 1, tzinfo=UTC)
    )
    assert get_runner_client(edited) is not get_runner_client(first)


def test_the_in_process_dev_runner_is_the_implicit_default(monkeypatch):
    """With ENVIRONMENTS_ENABLED the backend's own runner on loopback is the implicit default (no
    row); without it there is none."""
    assert sandbox_runners.implicit_endpoint() is None
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    endpoint = sandbox_runners.implicit_endpoint()
    assert endpoint is not None and endpoint.runner_id is None
    assert get_runner_client(endpoint)._base_url == "http://127.0.0.1:8100"


# --- the round trip against the real app ---------------------------------------


@pytest.mark.asyncio
async def test_health_round_trip_sends_the_token(monkeypatch, tmp_path):
    app = _app(tmp_path, DEFAULT_SANDBOX_RUNNER_TOKEN)
    client = get_runner_client(_endpoint(), transport=httpx2.ASGITransport(app=app))
    health = await client.health()
    assert (health.status, health.docker) == ("ok", "reachable")


@pytest.mark.asyncio
async def test_token_mismatch_against_the_real_app_is_an_auth_error(monkeypatch, tmp_path):
    app = _app(tmp_path, "runner-side")
    client = get_runner_client(
        _endpoint("backend-side", "Render box"), transport=httpx2.ASGITransport(app=app)
    )
    # The message names the runner and says what differs (not an env var of this process).
    with pytest.raises(SandboxRunnerAuthError, match="Render box runner refused"):
        await client.health()


@pytest.mark.asyncio
async def test_the_bearer_header_is_sent():
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx2.Response(200, json={"status": "ok", "docker": "reachable"})

    await _client(handler).health()
    assert seen == ["Bearer tok"]


# --- error mapping --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        httpx2.ConnectError("refused"),
        httpx2.ReadError("reset"),
        httpx2.RemoteProtocolError("peer closed"),
    ],
)
async def test_transport_failures_are_unavailable(exc):
    def handler(request):
        raise exc

    with pytest.raises(SandboxRunnerUnavailableError, match="is not reachable"):
        await _client(handler).health()


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx2.ConnectTimeout("slow"), httpx2.ReadTimeout("slow")])
async def test_timeouts_are_unavailable(exc):
    def handler(request):
        raise exc

    with pytest.raises(SandboxRunnerUnavailableError, match="in time"):
        await _client(handler).health()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_auth_refusals_are_auth_errors(status):
    with pytest.raises(SandboxRunnerAuthError):
        await _client(lambda r: httpx2.Response(status, json={"detail": "unauthorized"})).health()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_server_errors_are_unavailable(status):
    with pytest.raises(SandboxRunnerUnavailableError, match=str(status)):
        await _client(lambda r: httpx2.Response(status, json={"detail": "boom"})).health()


@pytest.mark.asyncio
async def test_other_client_errors_carry_the_detail():
    with pytest.raises(SandboxRunnerRequestError) as exc_info:
        await _client(lambda r: httpx2.Response(409, json={"detail": "ceiling reached"})).health()
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "ceiling reached"


@pytest.mark.asyncio
async def test_a_non_json_body_is_unavailable():
    with pytest.raises(SandboxRunnerUnavailableError, match="not JSON"):
        await _client(lambda r: httpx2.Response(200, text="<html>")).health()


@pytest.mark.asyncio
async def test_an_unexpected_health_shape_is_unavailable():
    with pytest.raises(SandboxRunnerUnavailableError, match="not understood"):
        await _client(lambda r: httpx2.Response(200, json={"status": "on fire"})).health()


@pytest.mark.asyncio
async def test_a_tls_verification_failure_is_named():
    def handler(request):
        try:
            raise ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED]")
        except ssl.SSLError as exc:
            raise httpx2.ConnectError("handshake failed") from exc

    with pytest.raises(SandboxRunnerUnavailableError, match="certificate authority"):
        await _client(handler).health()


def test_a_ca_bundle_becomes_the_verification_context(tmp_path):
    cert, _key = write_self_signed_pair(tmp_path)
    client = SandboxRunnerClient("https://runner.example.com", "tok", ca_file=str(cert))
    assert isinstance(client._verify, ssl.SSLContext)
    assert client._verify.verify_mode == ssl.CERT_REQUIRED
    assert SandboxRunnerClient("https://runner.example.com", "tok")._verify is True


def test_a_runner_rows_ca_pem_becomes_the_verification_context(tmp_path):
    """The CA is the PEM TEXT of the runner's row, not a file path."""
    cert, _key = write_self_signed_pair(tmp_path)
    endpoint = RunnerEndpoint(
        None, "Remote", "https://runner.example.com", "t", ca_pem=cert.read_text()
    )
    client = get_runner_client(endpoint)
    assert isinstance(client._verify, ssl.SSLContext)
    assert client._verify.verify_mode == ssl.CERT_REQUIRED
    assert client._verify.cert_store_stats()["x509_ca"] == 1


@pytest.mark.asyncio
async def test_a_failure_names_the_runner_and_what_the_last_check_said():
    def handler(request):
        raise httpx2.ConnectError("refused")

    endpoint = RunnerEndpoint(
        None,
        "Render box",
        "http://sandbox-runner:8100",
        "tok",
        check_note=" (last checked 2 minutes ago: connection refused)",
    )
    client = get_runner_client(endpoint, transport=httpx2.MockTransport(handler))
    with pytest.raises(SandboxRunnerUnavailableError) as exc_info:
        await client.health()
    assert str(exc_info.value) == (
        "The Render box runner is not reachable (ConnectError)."
        " (last checked 2 minutes ago: connection refused)"
    )


# --- the job calls ------------------------------------


def _build_request():
    from backend.environments.image import image_hash
    from backend.sandbox_runner.schemas import BuildImageRequest

    return BuildImageRequest(
        environment_id="env-1",
        image_hash=image_hash("debian:trixie-slim", ["jq"]),
        base_image="debian:trixie-slim",
        packages=["jq"],
    )


@pytest.mark.asyncio
async def test_build_image_posts_the_request_and_parses_the_outcome():
    seen = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        seen["body"] = request.read()
        seen["timeout"] = request.extensions["timeout"]["read"]
        return httpx2.Response(
            200,
            json={
                "outcome": "failed",
                "image": "collhive-env/env-1:x",
                "log_tail": "E: x\n",
                "error": "Docker: x",
            },
        )

    result = await _client(handler).build_image(_build_request())
    assert (seen["method"], seen["path"]) == ("POST", "/images/build")
    assert b'"packages":["jq"]' in seen["body"].replace(b" ", b"")
    from backend.constants import (
        ENVIRONMENT_BUILD_TIMEOUT_SECONDS,
        SANDBOX_RUNNER_BUILD_TIMEOUT_MARGIN_SECONDS,
    )

    assert seen["timeout"] == (
        ENVIRONMENT_BUILD_TIMEOUT_SECONDS + SANDBOX_RUNNER_BUILD_TIMEOUT_MARGIN_SECONDS
    )
    assert result.outcome == "failed" and result.error == "Docker: x"


@pytest.mark.asyncio
async def test_a_build_answer_that_is_not_the_api_shape_is_unavailable():
    result = _client(lambda request: httpx2.Response(200, json={"what": 1}))
    with pytest.raises(SandboxRunnerUnavailableError):
        await result.build_image(_build_request())


@pytest.mark.asyncio
async def test_remove_image_quotes_the_tag_and_maps_404_and_409():
    paths = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.raw_path.decode())
        status = {"collhive-env/a:1": 204, "collhive-env/b:2": 404}.get(
            request.url.path.removeprefix("/images/"), 409
        )
        return httpx2.Response(status, json={"detail": "x"} if status != 204 else None)

    client = _client(handler)
    await client.remove_image("collhive-env/a:1")
    assert paths == ["/images/collhive-env/a:1"]
    with pytest.raises(SandboxRunnerRequestError) as missing:
        await client.remove_image("collhive-env/b:2")
    assert missing.value.status_code == 404
    with pytest.raises(SandboxRunnerRequestError) as in_use:
        await client.remove_image("collhive-env/c:3")
    assert in_use.value.status_code == 409


@pytest.mark.asyncio
async def test_remove_environment_images_round_trip_against_the_real_app(monkeypatch, tmp_path):
    """The client's path and answer are the real app's."""
    import uuid

    docker = EmulatedDocker(tmp_path)
    environment_id = uuid.uuid4()
    docker.images.add(
        f"collhive-env/{environment_id}:abcd1234",
        created=0,
        labels={"collhive.managed": "true", "collhive.environment_id": str(environment_id)},
    )
    service = SandboxService(EmulatedHandle(docker), runtime="runc", max_output_bytes=1024)
    app = create_runner_app(token=DEFAULT_SANDBOX_RUNNER_TOKEN, service=service)
    client = get_runner_client(_endpoint(), transport=httpx2.ASGITransport(app=app))
    first = await client.remove_environment_images(environment_id)
    assert (first.removed, first.in_use) == (1, 0)
    again = await client.remove_environment_images(environment_id)
    assert (again.removed, again.in_use) == (0, 0)


@pytest.mark.asyncio
async def test_a_gone_sandbox_is_its_own_error():
    from backend.sandbox_runner.client import SandboxGoneClientError

    client = _client(lambda request: httpx2.Response(410, json={"detail": "sandbox gone"}))
    with pytest.raises(SandboxGoneClientError):
        await client.remove_sandbox("a" * 64)


@pytest.mark.asyncio
async def test_list_files_sends_the_path_and_parses_the_listing():
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200,
            json={
                "path": "/work/out",
                "entries": [{"name": "a b.txt", "size": 3, "mtime": 1760000000}],
                "truncated": True,
            },
        )

    listing = await _client(handler).list_files("a" * 64, "/work/out")
    assert seen[0].method == "GET"
    assert seen[0].url.path == f"/sandboxes/{'a' * 64}/files/list"
    assert seen[0].url.params["path"] == "/work/out"
    assert [(e.name, e.size, e.mtime) for e in listing.entries] == [("a b.txt", 3, 1760000000)]
    assert listing.truncated is True


@pytest.mark.asyncio
async def test_list_files_maps_a_missing_directory_and_a_gone_sandbox():
    from backend.sandbox_runner.client import SandboxGoneClientError, SandboxRunnerRequestError

    missing = _client(lambda request: httpx2.Response(404, json={"detail": "no such file"}))
    with pytest.raises(SandboxRunnerRequestError) as caught:
        await missing.list_files("a" * 64, "/work/out")
    assert caught.value.status_code == 404
    gone = _client(lambda request: httpx2.Response(410, json={"detail": "sandbox gone"}))
    with pytest.raises(SandboxGoneClientError):
        await gone.list_files("a" * 64, "/work/out")


@pytest.mark.asyncio
async def test_stats_and_processes_call_their_routes_and_parse_the_answers():
    from backend.sandbox_runner.client import SandboxGoneClientError

    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path.endswith("/stats"):
            return httpx2.Response(
                200,
                json={
                    "cpu_percent": 12.5,
                    "cpu_limit_cores": 1.0,
                    "memory_used_bytes": 10,
                    "memory_limit_bytes": 20,
                    "disk_used_bytes": None,
                    "disk_limit_bytes": None,
                },
            )
        return httpx2.Response(
            200,
            json={
                "processes": [
                    {
                        "pid": 7,
                        "name": "python",
                        "running_seconds": 3.0,
                        "cpu_percent": 1.0,
                        "memory_bytes": 4096,
                    }
                ],
                "truncated": False,
            },
        )

    client = _client(handler)
    stats = await client.sandbox_stats("a" * 64)
    processes = await client.sandbox_processes("a" * 64)
    assert [r.url.path for r in seen] == [
        f"/sandboxes/{'a' * 64}/stats",
        f"/sandboxes/{'a' * 64}/processes",
    ]
    assert stats.cpu_percent == 12.5 and stats.disk_used_bytes is None
    assert [(p.pid, p.name) for p in processes.processes] == [(7, "python")]
    gone = _client(lambda request: httpx2.Response(410, json={"detail": "sandbox gone"}))
    with pytest.raises(SandboxGoneClientError):
        await gone.sandbox_stats("a" * 64)
    with pytest.raises(SandboxGoneClientError):
        await gone.sandbox_processes("a" * 64)


def _create_request():
    from backend.sandbox_runner.schemas import CreateSandboxRequest

    return CreateSandboxRequest(
        environment_id="env-1",
        definition_hash="a" * 64,
        session_id="test-1",
        idle_ttl=120,
        max_lifetime=600,
    )


@pytest.mark.asyncio
async def test_only_the_image_missing_code_means_image_missing():
    """A bare 404 (a wrong URL prefix, an older runner) is a
    request error, never a reason to rebuild."""
    from backend.sandbox_runner.client import SandboxImageMissingClientError

    coded = _client(
        lambda request: httpx2.Response(
            404, json={"detail": {"code": "image_missing", "message": "not on the host"}}
        )
    )
    with pytest.raises(SandboxImageMissingClientError) as missing:
        await coded.create_sandbox(_create_request())
    assert "not on the host" in str(missing.value)

    for body in ({"detail": "Not Found"}, {"detail": {"code": "other"}}, None):
        bare = _client(
            lambda request, body=body: (
                httpx2.Response(404, json=body)
                if body is not None
                else httpx2.Response(404, text="404 page not found")
            )
        )
        with pytest.raises(SandboxRunnerRequestError) as refused:
            await bare.create_sandbox(_create_request())
        assert not isinstance(refused.value, SandboxImageMissingClientError)
        assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_the_real_runner_answers_image_missing_with_its_code(tmp_path):
    """The real app over the emulated daemon, through the real client."""
    from backend.sandbox_runner.client import SandboxImageMissingClientError

    service = SandboxService(
        EmulatedHandle(EmulatedDocker(tmp_path, require_images=True)),
        runtime="runc",
        max_output_bytes=1024,
    )
    app = create_runner_app(token="tok", service=service)
    client = SandboxRunnerClient(
        "http://sandbox-runner:8100", "tok", transport=httpx2.ASGITransport(app=app)
    )
    with pytest.raises(SandboxImageMissingClientError):
        await client.create_sandbox(_create_request())


def test_an_endpoints_repr_never_shows_its_token():
    endpoint = RunnerEndpoint(None, "Remote", "https://runner.example.com", "s3cret-token")
    assert "s3cret-token" not in repr(endpoint) and "s3cret-token" not in str(endpoint)


def test_the_proxy_env_flag_is_sent_only_when_true_so_an_older_runner_still_serves_the_rest():
    from backend.sandbox_runner.client import _create_body
    from backend.sandbox_runner.schemas import CreateSandboxRequest

    base = {
        "environment_id": "3f0c6a7e-1b2c-4d5e-8f90-123456789abc",
        "definition_hash": "deadbeefcafe0123",
        "session_id": "svc-1",
        "idle_ttl": 600,
        "max_lifetime": 1200,
        "service": {"max_concurrent_calls": 1},
    }
    assert "proxy_env" not in _create_body(CreateSandboxRequest.model_validate(base))["service"]
    flagged = {**base, "service": {"max_concurrent_calls": 1, "proxy_env": True}}
    assert (
        _create_body(CreateSandboxRequest.model_validate(flagged))["service"]["proxy_env"] is True
    )


def test_a_runner_that_predates_the_proxy_env_is_named():
    from backend.sandbox_runner.client import (
        SandboxRunnerPredatesProxyEnvClientError,
        _names_proxy_env,
    )

    body = {"detail": [{"type": "extra_forbidden", "loc": ["body", "service", "proxy_env"]}]}
    assert _names_proxy_env(body)
    assert not _names_proxy_env(
        {"detail": [{"type": "extra_forbidden", "loc": ["body", "service", "daemons"]}]}
    )
    assert not _names_proxy_env({"detail": [{"type": "missing", "loc": ["proxy_env"]}]})
    assert not _names_proxy_env({"detail": "x"})
    error = SandboxRunnerPredatesProxyEnvClientError("r1", body)
    assert "«r1» predates the egress proxy variables of services" in str(error)
    assert error.status_code == 422


@pytest.mark.asyncio
async def test_create_sandbox_maps_a_422_naming_proxy_env_to_the_version_error(monkeypatch):
    from backend.sandbox_runner.client import (
        SandboxRunnerClient,
        SandboxRunnerPredatesProxyEnvClientError,
        SandboxRunnerRequestError,
    )
    from backend.sandbox_runner.schemas import CreateSandboxRequest

    body = {"detail": [{"type": "extra_forbidden", "loc": ["body", "service", "proxy_env"]}]}

    async def refuse(self, *_a, **_k):
        raise SandboxRunnerRequestError(422, "bad", body)

    monkeypatch.setattr(SandboxRunnerClient, "_model", refuse)
    client = SandboxRunnerClient("http://runner", "t", name="r1")
    request = CreateSandboxRequest.model_validate(
        {
            "environment_id": "3f0c6a7e-1b2c-4d5e-8f90-123456789abc",
            "definition_hash": "deadbeefcafe0123",
            "session_id": "svc-1",
            "idle_ttl": 600,
            "max_lifetime": 1200,
            "service": {"max_concurrent_calls": 1, "proxy_env": True},
        }
    )
    with pytest.raises(SandboxRunnerPredatesProxyEnvClientError):
        await client.create_sandbox(request)
