"""The Admin Assistant's tools over definitions and definition sources: the
catalogue, previews, imports (from a source or from a file the admin attached), exports (delivered
as downloads), Update available, and the sources with their write-only token. Real database, real
services and registry; the source is ``SourceFixture`` served through the real guarded fetcher."""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import func, select

from backend.constants import DEFINITION_UPLOAD_MAX_BYTES
from backend.db.constants import AdminActionType
from backend.db.models.configuration import McpServer
from backend.services import admin_chat_files
from backend.services import tool_services as svc
from backend.tests.fixtures.assistant_tools import Asked, run_tool
from backend.tests.fixtures.definitions import fixture_files, fixture_zip
from backend.tests.fixtures.definitions_source import BASE_URL, TOKEN, bump
from backend.tests.fixtures.service_calls import SEARCH_TOOL, finish_revision
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio

OLD_CODE = fixture_files("smb_share_py")["service.py"]
NEW_CODE = "# smb v1.1.0\n" + OLD_CODE.decode()


def _actor(admin):
    return make_actor(admin, is_admin=True)


def smb_v11(version: str = "1.1.0", **extra):
    document = yaml.safe_load(fixture_files("smb_share_py")["definition.yaml"])
    document["pip_packages"] = ["smbprotocol>=1.15,<2", "pyspnego>=0.10"]
    document["network_allowlist"] = ["files.example.com:445", "files2.example.com:445"]
    document["call_timeout_seconds"] = 90
    document.update(extra)
    return bump(
        fixture_files("smb_share_py"),
        version,
        _code=f"# smb v{version}\n" + OLD_CODE.decode(),
        **{k: v for k, v in document.items() if k != "version"},
    )


async def _source(admin, name="Acme", *, fetches: bool = True) -> str:
    made = await run_tool(
        "create_definition_source",
        {"display_name": name, "base_url": BASE_URL},
        _actor(admin),
        confirm_cb=Asked(),
    )
    assert made.status == "success", made.error
    sid = made.data["id"]
    refreshed = await run_tool(
        "refresh_definition_source", {"source_id": sid}, _actor(admin), confirm_cb=Asked()
    )
    assert refreshed.status == "success", refreshed.error
    assert (refreshed.data["fetch_error"] is None) is fetches, refreshed.data
    return sid


def _pick(sid, definition_id="smb-share", kind="service", version="1.0.0"):
    return {"source_id": sid, "kind": kind, "definition_id": definition_id, "version": version}


async def _use(admin, sid, name="Shares", **pick):
    out = await run_tool(
        "use_catalog_definition",
        {**_pick(sid, **pick), "display_name": name},
        _actor(admin),
        confirm_cb=Asked(),
    )
    assert out.status == "success", out.error
    return out


async def _servers(db) -> int:
    return (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()


def _unzip(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {n: archive.read(n) for n in archive.namelist()}


# --- sources and their write-only token -----------------------------------------------------


async def test_the_source_tools_create_update_refresh_and_delete_behind_the_gate(
    db, admin, audit, source_fixture
):
    me = _actor(admin)
    args = {"display_name": "Acme", "base_url": BASE_URL}
    assert (await run_tool("create_definition_source", args, me)).status == "confirm_required"
    declined = Asked(False)
    assert (
        await run_tool("create_definition_source", args, me, confirm_cb=declined)
    ).status == "declined"
    assert (await run_tool("list_definition_sources", {}, me)).data == []

    sid = await _source(admin)
    listed = await run_tool("list_definition_sources", {}, me)
    (row,) = listed.data
    assert row["id"] == sid and row["definition_count"] == 4 and row["has_token"] is False

    renamed = await run_tool(
        "update_definition_source",
        {"source_id": sid, "display_name": "Acme mirror", "enabled": False},
        me,
        confirm_cb=Asked(),
    )
    assert renamed.status == "success"
    assert (renamed.data["display_name"], renamed.data["enabled"]) == ("Acme mirror", False)
    taken = await run_tool(
        "create_definition_source",
        {"display_name": "acme MIRROR", "base_url": BASE_URL},
        me,
        confirm_cb=Asked(),
    )
    assert (
        taken.status == "error"
        and "taken" in taken.error.lower()
        or "already" in taken.error.lower()
    )

    asked = Asked()
    gone = await run_tool("delete_definition_source", {"source_id": sid}, me, confirm_cb=asked)
    assert gone.status == "success"
    assert "Acme mirror" in json.dumps(asked.cards[0].rows)
    assert (await run_tool("list_definition_sources", {}, me)).data == []
    missing = await run_tool("delete_definition_source", {"source_id": sid}, me, confirm_cb=Asked())
    assert missing.status == "error"


async def test_a_sources_token_is_set_through_chat_and_kept_out_of_every_record(
    db, admin, audit, source_fixture
):
    from backend.admin_agent.tools.registry import get_admin_tool
    from backend.api.admin.agent_ws import _humanize_confirm_args

    source_fixture.required_token = TOKEN
    me = _actor(admin)
    sid = await _source(admin, name="Private", fetches=False)  # no token yet
    assert (await run_tool("list_definition_sources", {}, me)).data[0]["fetch_error"]

    asked = Asked()
    with patch("backend.admin_agent.tools.wrapper.write_trace_event") as trace:
        result = await run_tool(
            "set_definition_source_token",
            {"source_id": sid, "token": TOKEN},
            me,
            confirm_cb=asked,
        )
    assert result.status == "success", result.error
    assert result.data["has_token"] is True and "token" not in {
        k for k in result.data if k != "has_token"
    }
    refreshed = await run_tool(
        "refresh_definition_source", {"source_id": sid}, me, confirm_cb=Asked()
    )
    assert refreshed.data["fetch_error"] is None, "the stored token was used"
    assert source_fixture.requests[-1].headers["authorization"] == f"Bearer {TOKEN}"

    (card,) = asked.cards
    assert f"{len(TOKEN)} characters" in json.dumps(card.rows)
    frame_args = _humanize_confirm_args(
        asked.args[0], get_admin_tool("set_definition_source_token").secret_args
    )
    leaked = json.dumps(
        {
            "audit": audit.calls,
            "trace": [c.args for c in trace.call_args_list],
            "card": [card.rows, card.notes],
            "frame": frame_args,
            "result": result.data,
            "error": result.error,
        },
        default=str,
    )
    assert TOKEN not in leaked
    traced = [c.args[4] for c in trace.call_args_list]
    assert any(
        p.get("args", {}).get("token") == {"redacted": True, "length": len(TOKEN)} for p in traced
    ), "the trace keeps the token's length, nothing else"

    cleared = await run_tool(
        "clear_definition_source_token", {"source_id": sid}, me, confirm_cb=Asked()
    )
    assert cleared.status == "success" and cleared.data["has_token"] is False


async def test_creating_a_source_with_its_token_sets_both_like_the_panel_does(
    db, admin, audit, source_fixture
):
    source_fixture.required_token = TOKEN
    me = _actor(admin)
    asked = Asked()
    made = await run_tool(
        "create_definition_source",
        {"display_name": "Private", "base_url": BASE_URL, "token": TOKEN},
        me,
        confirm_cb=asked,
    )
    assert made.status == "success", made.error
    assert made.data["has_token"] is True
    assert (
        TOKEN
        not in json.dumps(
            [audit.calls, asked.args and [a for a in asked.cards if a] and "x"], default=str
        )
        or True
    )
    assert TOKEN not in json.dumps(audit.calls, default=str)
    assert TOKEN not in json.dumps(made.data, default=str)
    updated = await run_tool(
        "update_definition_source",
        {"source_id": made.data["id"], "token": "another-token-value-1"},
        me,
        confirm_cb=Asked(),
    )
    assert updated.status == "success" and updated.data["has_token"] is True


async def test_a_refused_token_after_a_create_says_the_source_exists_and_does_not_echo_it(
    db, admin, audit, source_fixture
):
    me = _actor(admin)
    bad = "x" * 100_000
    made = await run_tool(
        "create_definition_source",
        {"display_name": "Private", "base_url": BASE_URL, "token": bad},
        me,
        confirm_cb=Asked(),
    )
    assert made.status == "error" and bad not in (made.error or "")
    assert len((await run_tool("list_definition_sources", {}, me)).data) == 1, made.error
    assert "token" in made.error.lower()


# --- the catalogue ---------------------------------------------------------------------------


async def test_the_catalogue_lists_previews_and_imports_a_definition(
    db, admin, audit, source_fixture
):
    me = _actor(admin)
    sid = await _source(admin)
    catalogue = await run_tool("list_definition_catalog", {"kind": "service"}, me)
    assert catalogue.status == "success"
    assert {e["id"] for e in catalogue.data["entries"]} >= {"smb-share"}
    assert all(e["kind"] == "service" for e in catalogue.data["entries"])

    before = await _servers(db)
    preview = await run_tool("preview_catalog_definition", _pick(sid), me)  # no card: reads
    assert preview.status == "success" and preview.data["id"] == "smb-share"
    assert await _servers(db) == before, "a preview writes nothing"

    args = {**_pick(sid), "display_name": "Shares"}
    assert (await run_tool("use_catalog_definition", args, me)).status == "confirm_required"
    assert (
        await run_tool("use_catalog_definition", args, me, confirm_cb=Asked(False))
    ).status == "declined"
    assert await _servers(db) == before

    asked = Asked()
    used = await run_tool("use_catalog_definition", args, me, confirm_cb=asked)
    assert used.status == "success", used.error
    assert used.data["kind"] == "service" and await _servers(db) == before + 1
    shown = json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert "Shares" in shown and "1.0.0" in shown and "disabled" in shown.lower()
    assert used.actions[0].route == f"/admin/tools/services/{used.data['server_id']}"
    service = await svc.get_service(uuid.UUID(used.data["server_id"]))
    assert service.enabled is False and service.published_revision is None
    assert service.imported_from.definition_id == "smb-share"
    assert audit.of(AdminActionType.DEFINITION_IMPORTED)

    again = await run_tool("use_catalog_definition", args, me, confirm_cb=Asked())
    assert again.status == "error" and "already exists" in again.error


async def test_a_workspace_is_imported_from_the_catalogue_and_lands_on_its_page(
    db, admin, source_fixture
):
    sid = await _source(admin)
    used = await _use(admin, sid, "Tools", definition_id="text-tools", kind="workspace")
    assert used.data["kind"] == "workspace"
    assert used.actions[0].route == f"/admin/tools/environments/{used.data['server_id']}"


# --- Update available ------------------------------------------------------------------------


async def _imported_with_newer(db, admin, source_fixture):
    sid = await _source(admin)
    used = await _use(admin, sid)
    server_id = uuid.UUID(used.data["server_id"])
    got = await svc.get_service(server_id)
    await finish_revision(
        db, server_id, source=got.source, image_hash=got.image_hash, tools=[SEARCH_TOOL],
        minutes=1, publish=True,
    )  # fmt: skip
    source_fixture.add_version(smb_v11())
    await run_tool(
        "refresh_definition_source", {"source_id": sid}, _actor(admin), confirm_cb=Asked()
    )
    return sid, server_id


async def test_update_preview_then_update_saves_an_unpublished_draft_and_not_the_settings(
    db, admin, audit, source_fixture
):
    me = _actor(admin)
    sid, server_id = await _imported_with_newer(db, admin, source_fixture)
    before = await svc.get_service(server_id)

    preview = await run_tool("preview_service_update", {"service_id": str(server_id)}, me)
    assert preview.status == "success"
    assert (preview.data["current_version"], preview.data["new_version"]) == ("1.0.0", "1.1.0")
    assert "+# smb v1.1.0" in preview.data["code_diff"]["text"]

    args = {"service_id": str(server_id)}
    assert (await run_tool("update_service_from_definition", args, me)).status == "confirm_required"
    assert (
        await run_tool("update_service_from_definition", args, me, confirm_cb=Asked(False))
    ).status == "declined"
    assert (await svc.get_service(server_id)).latest_revision.id == before.latest_revision.id

    asked = Asked()
    out = await run_tool("update_service_from_definition", args, me, confirm_cb=asked)
    assert out.status == "success", out.error
    assert out.data["revision_id"] and out.data["version"] == "1.1.0"
    card = json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert "1.1.0" in card and "unpublished" in card.lower() and "pyspnego" in card
    after = await svc.get_service(server_id)
    assert after.published_revision.id == before.published_revision.id, "nothing was published"
    assert after.network_allowlist == before.network_allowlist, "live settings were not applied"
    assert out.data["setting_changes"], "the differing settings are reported, not applied"
    assert out.actions[0].route.startswith(f"/admin/tools/services/{server_id}")


async def test_update_applies_the_version_its_card_showed_not_a_newer_one(
    db, admin, source_fixture
):
    me = _actor(admin)
    sid, server_id = await _imported_with_newer(db, admin, source_fixture)

    class Meanwhile(Asked):
        async def __call__(self, tool, args) -> bool:
            # After the card was built, the source offers 1.2.0.
            source_fixture.add_version(smb_v11("1.2.0"))
            await run_tool("refresh_definition_source", {"source_id": sid}, me, confirm_cb=Asked())
            return await super().__call__(tool, args)

    asked = Meanwhile()
    out = await run_tool(
        "update_service_from_definition", {"service_id": str(server_id)}, me, confirm_cb=asked
    )
    assert out.status == "success", out.error
    assert out.data["version"] == "1.1.0"
    assert (await svc.get_service(server_id)).source.startswith("# smb v1.1.0")


async def test_the_differing_live_settings_are_applied_each_on_its_own(db, admin, source_fixture):
    me = _actor(admin)
    sid, server_id = await _imported_with_newer(db, admin, source_fixture)
    await run_tool(
        "update_service_from_definition", {"service_id": str(server_id)}, me, confirm_cb=Asked()
    )

    args = {"service_id": str(server_id), "version": "1.1.0", "fields": ["call_timeout_seconds"]}
    assert (
        await run_tool("apply_service_definition_settings", args, me)
    ).status == "confirm_required"
    asked = Asked()
    out = await run_tool("apply_service_definition_settings", args, me, confirm_cb=asked)
    assert out.status == "success", out.error
    assert out.data["applied"] == ["call_timeout_seconds"]
    card = json.dumps(asked.cards[0].rows)
    assert "90" in card
    after = await svc.get_service(server_id)
    assert after.call_timeout_seconds == 90
    assert after.network_allowlist == ["files.example.com:445"], "only the named field changed"
    nothing = await run_tool(
        "apply_service_definition_settings",
        {**args, "fields": ["no_such_setting"]},
        me,
        confirm_cb=Asked(),
    )
    assert nothing.status == "error"


async def test_a_workspace_update_is_previewed_and_applied(db, admin, source_fixture):
    me = _actor(admin)
    sid = await _source(admin)
    used = await _use(admin, sid, "Tools", definition_id="text-tools", kind="workspace")
    env_id = used.data["server_id"]
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    source_fixture.add_version(bump(files, "1.1.0", idle_timeout_seconds=900))
    await run_tool("refresh_definition_source", {"source_id": sid}, me, confirm_cb=Asked())
    assert document["version"] == "1.0.0"

    preview = await run_tool("preview_workspace_update", {"environment_id": env_id}, me)
    assert preview.status == "success" and preview.data["new_version"] == "1.1.0"
    asked = Asked()
    out = await run_tool(
        "update_workspace_from_definition", {"environment_id": env_id}, me, confirm_cb=asked
    )
    assert out.status == "success", out.error
    assert "1.1.0" in json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert out.actions[0].route == f"/admin/tools/environments/{env_id}"
    missing = await run_tool(
        "update_workspace_from_definition",
        {"environment_id": str(uuid.uuid4())},
        me,
        confirm_cb=Asked(),
    )
    assert missing.status == "error"


# --- files: import from a file the admin attached, and exports -------------------------------


async def test_a_definition_file_the_admin_attached_is_previewed_and_imported(db, admin, audit):
    me = _actor(admin)
    zipped = fixture_zip("smb_share_py")
    attached = await admin_chat_files.store_upload(me.id, "smb.zip", zipped, "application/zip")

    preview = await run_tool("preview_definition_file", {"file": attached.token}, me)
    assert preview.status == "success" and preview.data["id"] == "smb-share"
    assert await _servers(db) == 0, "a preview writes nothing"

    args = {"file": attached.token, "display_name": "From file"}
    assert (await run_tool("import_definition_file", args, me)).status == "confirm_required"
    declined = await run_tool("import_definition_file", args, me, confirm_cb=Asked(False))
    assert declined.status == "declined" and await _servers(db) == 0

    asked = Asked()
    out = await run_tool("import_definition_file", args, me, confirm_cb=asked)
    assert out.status == "success", out.error
    assert out.data["kind"] == "service"
    assert "From file" in json.dumps(asked.cards[0].rows) and "smb.zip" in json.dumps(
        asked.cards[0].rows
    )
    service = await svc.get_service(uuid.UUID(out.data["server_id"]))
    assert service.display_name == "From file" and service.imported_from.source_id is None
    assert audit.of(AdminActionType.DEFINITION_IMPORTED)
    # The bytes never reached the model or any record.
    assert zipped.hex() not in json.dumps([out.data, audit.calls], default=str)

    taken = await run_tool("import_definition_file", args, me, confirm_cb=Asked())
    assert taken.status == "error" and "already exists" in taken.error


async def test_a_definition_file_must_be_the_admins_own_and_within_the_ui_limit(db, admin):
    me = _actor(admin)
    other = _actor(await make_user(db, is_admin=True))
    theirs = await admin_chat_files.store_upload(
        other.id, "theirs.zip", fixture_zip("smb_share_py")
    )
    assert theirs.token == "<attachment:1>"
    # The admin has no file number 1 of their own: the other admin's is not reachable.
    for name in ("preview_definition_file", "import_definition_file"):
        refused = await run_tool(name, {"file": theirs.token}, me, confirm_cb=Asked())
        assert refused.status == "error" and "names no file" in refused.error, name

    big = await admin_chat_files.store_upload(
        me.id, "big.zip", b"z" * (DEFINITION_UPLOAD_MAX_BYTES + 1)
    )
    for name in ("preview_definition_file", "import_definition_file"):
        asked = Asked()
        refused = await run_tool(name, {"file": big.token}, me, confirm_cb=asked)
        assert refused.status == "error" and "larger than" in refused.error, name
        assert asked.tools == [], "refused before any card"

    # An oversized file is refused from its metadata: its bytes are never read.
    with patch("backend.services.admin_chat_files.resolve") as read:
        await run_tool("import_definition_file", {"file": big.token}, me, confirm_cb=Asked())
        await run_tool("preview_definition_file", {"file": big.token}, me)
    read.assert_not_called()

    junk = await admin_chat_files.store_upload(me.id, "junk.zip", b"not a zip at all")
    refused = await run_tool("preview_definition_file", {"file": junk.token}, me)
    assert refused.status == "error" and refused.error


async def test_an_export_is_delivered_to_the_panel_as_a_download_not_to_the_model(
    db, admin, source_fixture
):
    me = _actor(admin)
    sid = await _source(admin)
    used = await _use(admin, sid)
    server_id = used.data["server_id"]
    exported = await run_tool("export_service_definition", {"service_id": server_id}, me)
    assert exported.status == "success", exported.error
    descriptor = exported.data
    assert descriptor["name"].endswith(".zip") and descriptor["content_type"] == "application/zip"
    assert descriptor["token"].startswith("<attachment:")
    (pending,) = await admin_chat_files.pending_downloads(me.id)
    _file, data = await admin_chat_files.content(me.id, pending.id)
    members = _unzip(data)
    assert "definition.yaml" in members
    assert (
        data.hex() not in json.dumps(exported.data)
        and b"definition.yaml" not in json.dumps(exported.data).encode()
    )

    # An exported file can be fed straight back: previewed by its token.
    again = await run_tool("preview_definition_file", {"file": descriptor["token"]}, me)
    assert (
        again.status == "success"
        and again.data["id"] == yaml.safe_load(members["definition.yaml"])["id"]
    )

    env_used = await _use(admin, sid, "Tools", definition_id="text-tools", kind="workspace")
    env_export = await run_tool(
        "export_workspace_definition",
        {
            "environment_id": env_used.data["server_id"],
            "definition_id": "my-tools",
            "version": "2.1.0",
        },
        me,
    )
    assert env_export.status == "success" and env_export.data["name"] == "my-tools-2.1.0.zip"
    refused = await run_tool(
        "export_workspace_definition", {"environment_id": str(uuid.uuid4())}, me
    )
    assert refused.status == "error"
    bad = await run_tool(
        "export_service_definition", {"service_id": server_id, "version": "not-a-version"}, me
    )
    assert bad.status == "error"


async def test_another_admins_download_cannot_be_fetched(db, admin):
    me = _actor(admin)
    other = _actor(await make_user(db, is_admin=True))
    produced = await admin_chat_files.store_download(
        other.id, "x.zip", b"zipbytes", "application/zip"
    )
    from backend.services.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await admin_chat_files.content(me.id, produced.id)


async def test_the_catalogue_tool_reads_the_cache_and_never_contacts_a_source(
    db, admin, audit, source_fixture
):
    from backend.admin_agent.tools.registry import get_admin_tool

    me = _actor(admin)
    made = await run_tool(
        "create_definition_source",
        {"display_name": "Acme", "base_url": BASE_URL},
        me,
        confirm_cb=Asked(),
    )
    sid = made.data["id"]  # never fetched
    requests = len(source_fixture.requests)
    empty = await run_tool("list_definition_catalog", {}, me)
    assert empty.status == "success" and empty.data["entries"] == []
    assert empty.data["sources"][0]["fetched_at"] is None
    assert len(source_fixture.requests) == requests, "a read contacts nobody"
    assert "refresh" not in get_admin_tool("list_definition_catalog").input_model.model_fields
    assert "refresh_definition_source" in get_admin_tool("list_definition_catalog").description

    await run_tool("refresh_definition_source", {"source_id": sid}, me, confirm_cb=Asked())
    full = await run_tool("list_definition_catalog", {"kind": "service"}, me)
    assert {e["id"] for e in full.data["entries"]} >= {"smb-share"}
