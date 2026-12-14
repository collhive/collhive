"""Sandbox runners: CRUD, the write-only token, the certificate authority, the default and the
refusals of a runner in use. The database and the services are real; no
runner is called (health has its own file)."""

from __future__ import annotations

import logging
import uuid

import pytest
from backend.constants import SANDBOX_RUNNERS_MAX
from backend.db.constants import AdminActionType
from backend.db.models.environments import SandboxRunner
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.schemas.tool_services import ServiceCreate
from backend.services import execution_environments as environments_svc
from backend.services import tool_services as services_svc
from backend.tests.fixtures.definition_source_app import client_for, make_app
from backend.tests.fixtures.self_signed_tls import write_self_signed_pair
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user
from sqlalchemy import select, text

pytestmark = pytest.mark.asyncio

RUNNERS = "/api/admin/system/sandbox-runners"
URL = "http://localhost:8100"


async def _create(client, name="Render box", url=URL, **extra):
    return await client.post(RUNNERS, json={"display_name": name, "base_url": url, **extra})


async def _env(db, admin, name, runner_id=None):
    return await environments_svc.create_execution_environment(
        make_actor(admin, is_admin=True),
        ExecutionEnvironmentCreate(display_name=name, runner_id=runner_id),
    )


async def _service(db, admin, name, runner_id=None):
    return await services_svc.create_service(
        make_actor(admin, is_admin=True),
        ServiceCreate(display_name=name, runtime="python", source="x = 1\n", runner_id=runner_id),
    )


async def test_every_route_is_admin_only(db):
    user = await make_user(db)
    rid = uuid.uuid4()
    async with client_for(make_app(user, admin=False)) as client:
        calls = [
            client.get(RUNNERS),
            client.post(RUNNERS, json={"display_name": "a", "base_url": URL}),
            client.patch(f"{RUNNERS}/{rid}", json={"enabled": False}),
            client.delete(f"{RUNNERS}/{rid}"),
            client.put(f"{RUNNERS}/{rid}/token", json={"token": "t"}),
            client.delete(f"{RUNNERS}/{rid}/token"),
            client.post(f"{RUNNERS}/{rid}/check"),
            client.post(f"{RUNNERS}/{rid}/default"),
        ]
        for call in calls:
            assert (await call).status_code == 403


async def test_create_list_the_first_is_the_default_and_nothing_carries_the_token(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        created = await _create(client, url=URL + "/")
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["display_name"] == "Render box"
        assert body["base_url"] == URL  # the trailing slash is normalised away
        assert body["enabled"] is True and body["is_default"] is True
        assert body["has_token"] is False and "token" not in body
        assert body["check_ok"] is None and body["checked_at"] is None
        assert body["in_use"] == {
            "environments": 0,
            "services": 0,
            "live_sessions": 0,
            "live_containers": 0,
        }
        second = (await _create(client, name="Other")).json()
        assert second["is_default"] is False
        listed = (await client.get(RUNNERS)).json()
    assert [r["id"] for r in listed["runners"]] == [body["id"], second["id"]]  # default first
    assert listed["implicit_default"] is None
    first, other = audit.of(AdminActionType.SANDBOX_RUNNER_CREATED)
    assert first.runner_id == body["id"] and first.base_url == URL and first.is_default is True
    assert other.is_default is False


async def test_the_first_runner_is_the_default_and_cannot_start_disabled(db, admin):
    async with client_for(make_app(admin)) as client:
        refused = await _create(client, enabled=False)
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "default_must_be_enabled"
        assert (await _create(client)).status_code == 201
        assert (await _create(client, name="Off", enabled=False)).status_code == 201


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://runner.example.com", "url_invalid"),
        ("", "url_invalid"),
        ("http://runner.example.com:8100", "url_invalid"),  # plain http to a remote host
        ("https://u:pw@runner.example.com", "url_invalid"),
        ("https://runner.example.com/?token=abc", "url_invalid"),
        ("https://runner.example.com/#frag", "url_invalid"),
        ("https://" + "a" * 2048 + ".example.com", "url_too_long"),
    ],
)
async def test_an_address_is_https_unless_the_host_is_internal(db, admin, url, code):
    async with client_for(make_app(admin)) as client:
        refused = await _create(client, url=url)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == code
        assert refused.json()["detail"]["field"] == "base_url"
        assert "pw" not in refused.text and "abc" not in refused.text


@pytest.mark.parametrize(
    "url",
    [
        "https://runner.example.com",
        "http://sandbox-runner:8100",
        "http://localhost:8100",
        "http://127.0.0.1:8100",
        "http://[::1]:8100",
    ],
)
async def test_the_accepted_addresses(db, admin, url):
    async with client_for(make_app(admin)) as client:
        assert (await _create(client, url=url)).status_code == 201


async def test_name_rules_and_a_taken_name_is_a_409(db, admin):
    async with client_for(make_app(admin)) as client:
        assert (await _create(client)).status_code == 201
        taken = await _create(client, name="RENDER BOX", url="http://localhost:8200")
        assert taken.status_code == 409
        assert taken.json()["detail"]["code"] == "display_name_taken"

        blank = await _create(client, name="   ")
        assert blank.status_code == 422 and blank.json()["detail"]["code"] == "name_required"
        too_long = await _create(client, name="x" * 101)
        assert too_long.json()["detail"]["code"] == "name_too_long"
        extra = await client.post(RUNNERS, json={"display_name": "q", "base_url": URL, "slug": "q"})
        assert extra.status_code == 422

        other = (await _create(client, name="Other")).json()
        rename = await client.patch(f"{RUNNERS}/{other['id']}", json={"display_name": "render BOX"})
        assert rename.status_code == 409
        assert rename.json()["detail"]["code"] == "display_name_taken"


async def test_at_most_twenty_runners(db, admin):
    async with client_for(make_app(admin)) as client:
        for n in range(SANDBOX_RUNNERS_MAX):
            assert (await _create(client, name=f"R{n}")).status_code == 201
        over = await _create(client, name="One more")
        assert over.status_code == 422
        assert over.json()["detail"]["code"] == "too_many_runners"


async def test_the_token_is_write_only_encrypted_and_never_audited_or_logged(
    db, admin, audit, caplog
):
    caplog.set_level(logging.DEBUG)
    secret = "s3cret-runner-token-xyz"
    async with client_for(make_app(admin)) as client:
        rid = (await _create(client)).json()["id"]
        stored = await client.put(f"{RUNNERS}/{rid}/token", json={"token": secret})
        assert stored.status_code == 200, stored.text
        assert stored.json()["has_token"] is True
        assert secret not in stored.text
        assert secret not in (await client.get(RUNNERS)).text
        assert secret not in (await client.get(RUNNERS)).text

        # A refused token is not echoed, and the body of the failed request is not logged.
        refused = await client.put(f"{RUNNERS}/{rid}/token", json={"token": "has space"})
        assert refused.status_code == 422
        assert "has space" not in refused.text

        cleared = await client.delete(f"{RUNNERS}/{rid}/token")
        assert cleared.status_code == 200 and cleared.json()["has_token"] is False

    row = (
        await db.execute(select(SandboxRunner).where(SandboxRunner.id == uuid.UUID(rid)))
    ).scalar_one()
    assert row.token is None
    async with client_for(make_app(admin)) as client:
        await client.put(f"{RUNNERS}/{rid}/token", json={"token": secret})
    await db.refresh(row)
    assert secret.encode() not in bytes(row.token)  # ciphertext, not the value
    decrypted = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(token, :k) FROM sandbox_runners WHERE id = :i"),
            {"k": _key(), "i": row.id},
        )
    ).scalar_one()
    assert decrypted == secret

    assert secret not in audit.text()
    assert "has space" not in audit.text()
    assert secret not in caplog.text and "has space" not in caplog.text
    assert audit.of(AdminActionType.SANDBOX_RUNNER_TOKEN_SET)[0].runner_id == rid
    assert audit.of(AdminActionType.SANDBOX_RUNNER_TOKEN_CLEARED)[0].runner_id == rid


def _key() -> str:
    from backend.services.credential_crypto import credential_key

    return credential_key()


@pytest.mark.parametrize("token", ["", "  ", "a b", "tab\tx", "é" * 3, "x" * 5000])
async def test_a_refused_token_is_a_422(db, admin, token):
    async with client_for(make_app(admin)) as client:
        rid = (await _create(client)).json()["id"]
        refused = await client.put(f"{RUNNERS}/{rid}/token", json={"token": token})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["field"] == "token"


async def test_a_new_address_on_another_origin_clears_the_token_the_same_origin_keeps_it(
    db, admin, audit
):
    async with client_for(make_app(admin)) as client:
        rid = (await _create(client, url="https://runner-a.example.com")).json()["id"]
        await client.put(f"{RUNNERS}/{rid}/token", json={"token": "tok-1"})

        same = await client.patch(
            f"{RUNNERS}/{rid}", json={"base_url": "https://runner-a.example.com/v2"}
        )
        assert same.json()["has_token"] is True

        moved = await client.patch(
            f"{RUNNERS}/{rid}", json={"base_url": "https://runner-b.example.com"}
        )
        assert moved.status_code == 200
        assert moved.json()["has_token"] is False
        # Another port is another origin too.
        await client.put(f"{RUNNERS}/{rid}/token", json={"token": "tok-2"})
        ported = await client.patch(
            f"{RUNNERS}/{rid}", json={"base_url": "https://runner-b.example.com:8443"}
        )
        assert ported.json()["has_token"] is False
    updates = audit.of(AdminActionType.SANDBOX_RUNNER_UPDATED)
    assert [u.__dict__.get("token_cleared") for u in updates] == [None, True, True]
    assert "tok-1" not in audit.text() and "tok-2" not in audit.text()


def _pem(tmp_path) -> str:
    cert, _key_file = write_self_signed_pair(tmp_path)
    return cert.read_text()


async def test_a_certificate_authority_is_validated_as_certificates(db, admin, tmp_path):
    good = _pem(tmp_path)
    key_pem = (tmp_path / "key.pem").read_text()
    async with client_for(make_app(admin)) as client:
        created = await _create(client, url="https://runner.example.com", tls_ca=good)
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        assert created.json()["tls_ca"].strip() == good.strip()

        for bad, code in (
            ("not a certificate", "tls_ca_invalid"),
            (good + "\n" + key_pem, "tls_ca_not_certificates"),
            (key_pem, "tls_ca_not_certificates"),
            ("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----", "tls_ca_invalid"),
            ("-----BEGIN CERTIFICATE-----" + "A" * 70000, "tls_ca_too_large"),
        ):
            refused = await client.patch(f"{RUNNERS}/{rid}", json={"tls_ca": bad})
            assert refused.status_code == 422, (code, refused.text)
            assert refused.json()["detail"]["code"] == code
            assert refused.json()["detail"]["field"] == "tls_ca"
            assert "PRIVATE KEY" not in refused.text

        # Null clears it (the system trust store applies again).
        cleared = await client.patch(f"{RUNNERS}/{rid}", json={"tls_ca": None})
        assert cleared.status_code == 200 and cleared.json()["tls_ca"] is None
        # Not sending it leaves it alone.
        await client.patch(f"{RUNNERS}/{rid}", json={"tls_ca": good})
        kept = await client.patch(f"{RUNNERS}/{rid}", json={"display_name": "Renamed"})
        assert kept.json()["tls_ca"].strip() == good.strip()


async def test_the_default_cannot_be_disabled_or_deleted_until_another_is(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        first = (await _create(client)).json()
        second = (await _create(client, name="Second", url="http://localhost:8200")).json()

        off = await client.patch(f"{RUNNERS}/{first['id']}", json={"enabled": False})
        assert off.status_code == 409
        assert off.json()["detail"]["code"] == "runner_is_default"
        assert "Make another runner the default first" in off.json()["detail"]["message"]
        gone = await client.delete(f"{RUNNERS}/{first['id']}")
        assert gone.status_code == 409
        assert gone.json()["detail"]["code"] == "runner_is_default"

        # A disabled runner cannot become the default.
        await client.patch(f"{RUNNERS}/{second['id']}", json={"enabled": False})
        refused = await client.post(f"{RUNNERS}/{second['id']}/default")
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "runner_disabled"

        await client.patch(f"{RUNNERS}/{second['id']}", json={"enabled": True})
        made = await client.post(f"{RUNNERS}/{second['id']}/default")
        assert made.status_code == 200 and made.json()["is_default"] is True
        listed = {r["id"]: r for r in (await client.get(RUNNERS)).json()["runners"]}
        assert listed[first["id"]]["is_default"] is False
        assert sum(r["is_default"] for r in listed.values()) == 1

        # Now the old one is an ordinary runner: it can be disabled and deleted.
        assert (
            await client.patch(f"{RUNNERS}/{first['id']}", json={"enabled": False})
        ).status_code == 200
        assert (await client.delete(f"{RUNNERS}/{first['id']}")).status_code == 204
        # Making the default the default again is a no-op.
        assert (await client.post(f"{RUNNERS}/{second['id']}/default")).status_code == 200
    (changed,) = audit.of(AdminActionType.SANDBOX_RUNNER_DEFAULT_CHANGED)
    assert changed.runner_id == second["id"] and changed.previous_runner_id == first["id"]
    assert audit.of(AdminActionType.SANDBOX_RUNNER_DELETED)[0].runner_id == first["id"]


async def test_a_runner_in_use_cannot_be_disabled_or_deleted_and_the_refusal_names_the_records(
    db, admin
):
    async with client_for(make_app(admin)) as client:
        await _create(client)  # the default
        other = (await _create(client, name="Render box 2", url="http://localhost:8200")).json()
        rid = uuid.UUID(other["id"])
        env = await _env(db, admin, "Blender", rid)
        svc = await _service(db, admin, "Pages", rid)

        listed = {r["id"]: r for r in (await client.get(RUNNERS)).json()["runners"]}
        assert listed[other["id"]]["in_use"]["environments"] == 1
        assert listed[other["id"]]["in_use"]["services"] == 1

        for call in (
            client.patch(f"{RUNNERS}/{other['id']}", json={"enabled": False}),
            client.delete(f"{RUNNERS}/{other['id']}"),
        ):
            refused = await call
            assert refused.status_code == 409, refused.text
            detail = refused.json()["detail"]
            assert detail["code"] == "runner_in_use"
            assert {(r["kind"], r["display_name"]) for r in detail["records"]} == {
                ("environment", "Blender"),
                ("service", "Pages"),
            }
            assert "«Blender» (environment)" in detail["message"]
            assert "Move them to another runner first" in detail["message"]
        # Nothing changed.
        assert (await client.get(RUNNERS)).json()["runners"][1]["enabled"] is True

        # Move them off: the runner can go.
        await environments_svc.update_execution_environment(
            make_actor(admin, is_admin=True), env.id, _patch_runner(None)
        )
        await services_svc.update_service(
            make_actor(admin, is_admin=True), svc.id, _service_patch_runner(None)
        )
        assert (await client.delete(f"{RUNNERS}/{other['id']}")).status_code == 204


def _patch_runner(runner_id):
    from backend.schemas.execution_environments import ExecutionEnvironmentPatch

    return ExecutionEnvironmentPatch(runner_id=runner_id)


def _service_patch_runner(runner_id):
    from backend.schemas.tool_services import ServicePatch

    return ServicePatch(runner_id=runner_id)


async def test_the_refusal_names_at_most_ten_records_and_counts_the_rest(db, admin):
    async with client_for(make_app(admin)) as client:
        await _create(client)
        other = (await _create(client, name="Other", url="http://localhost:8200")).json()
        for n in range(12):
            await _env(db, admin, f"Env {n:02d}", uuid.UUID(other["id"]))
        refused = await client.delete(f"{RUNNERS}/{other['id']}")
    detail = refused.json()["detail"]
    assert refused.status_code == 409 and len(detail["records"]) == 10 and detail["more"] == 2
    assert "and 2 more" in detail["message"]


async def test_a_runner_with_a_live_sandbox_cannot_be_disabled_or_deleted(db, admin):
    from backend.tests.fixtures.environment_sessions import make_conversation

    async with client_for(make_app(admin)) as client:
        await _create(client)
        other = (await _create(client, name="Other", url="http://localhost:8200")).json()
        env = await _env(db, admin, "Idle env")  # on the default: no record on `other`
        conversation = await make_conversation(db, admin.id)
        await db.execute(
            text(
                "INSERT INTO environment_sessions (id, environment_id, conversation_id, user_id, "
                "definition_hash, status, runner_id) "
                "VALUES (gen_random_uuid(), :e, :c, :u, :h, 'starting', :r)"
            ),
            {"e": env.id, "c": conversation.id, "u": admin.id, "h": "a" * 64, "r": other["id"]},
        )
        refused = await client.patch(f"{RUNNERS}/{other['id']}", json={"enabled": False})
        assert refused.status_code == 409
        detail = refused.json()["detail"]
        assert detail["code"] == "runner_in_use" and detail["live_sessions"] == 1
        assert detail["records"] == []
        assert "1 sandbox(es) not yet released" in detail["message"]
        await db.execute(
            text(
                "UPDATE environment_sessions SET status = 'ended', "
                "ended_reason = 'gone', ended_at = now()"
            )
        )
        assert (await client.delete(f"{RUNNERS}/{other['id']}")).status_code == 204


async def test_the_default_counts_the_records_that_follow_it(db, admin):
    async with client_for(make_app(admin)) as client:
        first = (await _create(client)).json()
        await _env(db, admin, "Follower")  # no runner of its own
        await _service(db, admin, "Follower service")
        listed = {r["id"]: r for r in (await client.get(RUNNERS)).json()["runners"]}
        assert listed[first["id"]]["in_use"]["environments"] == 1
        assert listed[first["id"]]["in_use"]["services"] == 1


async def test_an_unknown_runner_is_a_404(db, admin):
    rid = uuid.uuid4()
    async with client_for(make_app(admin)) as client:
        for call in (
            client.patch(f"{RUNNERS}/{rid}", json={"enabled": False}),
            client.delete(f"{RUNNERS}/{rid}"),
            client.put(f"{RUNNERS}/{rid}/token", json={"token": "t"}),
            client.delete(f"{RUNNERS}/{rid}/token"),
            client.post(f"{RUNNERS}/{rid}/check"),
            client.post(f"{RUNNERS}/{rid}/default"),
        ):
            assert (await call).status_code == 404


async def test_the_implicit_dev_runner_is_listed_only_while_there_is_no_row(db, admin, monkeypatch):
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    async with client_for(make_app(admin)) as client:
        implicit = (await client.get(RUNNERS)).json()["implicit_default"]
        assert implicit["display_name"] == "Development (in-process)"
        assert implicit["base_url"].startswith("http://127.0.0.1:")
        await _create(client)
        assert (await client.get(RUNNERS)).json()["implicit_default"] is None
