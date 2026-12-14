"""The Admin Assistant's GPU fields: the runner tools take and show ``dedicated`` and
the reported GPUs, with the warning on the confirm card; the environment tools take ``gpu``, show it
on their cards and pass a refusal's reason to the model; importing a definition shows what it asks
for. All behind the confirm gate."""

from __future__ import annotations

import json

import pytest
import yaml
from backend.admin_agent.tools.registry import get_admin_tool
from backend.environments.sandbox_gpu import DEDICATED_WARNING
from backend.services import admin_chat_files
from backend.tests.fixtures.assistant_tools import Asked, run_tool
from backend.tests.fixtures.definitions import fixture_files, zip_files
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.sandbox_runners.test_gpus import _gpu_runner
from backend.tests.integration.sandbox_runners.test_health import HealthFake

pytestmark = pytest.mark.asyncio


def _actor(admin):
    return make_actor(admin, is_admin=True)


def _card(asked: Asked) -> str:
    return json.dumps([asked.cards[0].rows, asked.cards[0].notes])


async def test_the_runner_tools_set_dedicated_with_the_warning_and_list_the_gpus(db, admin, audit):
    ask = Asked()
    made = await run_tool(
        "create_sandbox_runner",
        {"display_name": "Render box", "base_url": "http://localhost:8100", "dedicated": True},
        _actor(admin),
        confirm_cb=ask,
    )
    assert made.status == "success", made.error
    assert made.data["dedicated"] is True
    assert "Dedicated to GPU sandboxes" in _card(ask) and "yes" in _card(ask)
    assert DEDICATED_WARNING in _card(ask)

    # An update that clears it shows before and after and says where it is refused.
    ask = Asked()
    cleared = await run_tool(
        "update_sandbox_runner",
        {"runner_id": made.data["id"], "dedicated": False},
        _actor(admin),
        confirm_cb=ask,
    )
    assert cleared.status == "success", cleared.error
    assert cleared.data["dedicated"] is False
    rows = ask.cards[0].rows
    assert ["Dedicated to GPU sandboxes", "yes", "no"] in rows
    # Setting it again carries the warning.
    ask = Asked()
    again = await run_tool(
        "update_sandbox_runner",
        {"runner_id": made.data["id"], "dedicated": True},
        _actor(admin),
        confirm_cb=ask,
    )
    assert again.status == "success" and DEDICATED_WARNING in _card(ask)
    # A plain create has none of it.
    ask = Asked()
    plain = await run_tool(
        "create_sandbox_runner",
        {"display_name": "Plain box", "base_url": "http://localhost:8200"},
        _actor(admin),
        confirm_cb=ask,
    )
    assert plain.data["dedicated"] is False and DEDICATED_WARNING not in _card(ask)


async def test_listing_the_runners_shows_dedicated_and_the_gpus(db, admin):
    with RunnerWorld(db) as world:
        await _gpu_runner(db, world, "Render box")
        listed = await run_tool("list_sandbox_runners", {}, _actor(admin), confirm_cb=Asked())
    (runner,) = listed.data["runners"]
    assert runner["dedicated"] is True
    assert runner["gpus"][0]["id"] == "nvidia:0" and runner["gpus"][0]["in_use_by"] is None
    description = get_admin_tool("list_sandbox_runners").description
    assert "dedicated" in description and "gpus" in description


async def test_clearing_dedicated_while_environments_need_it_reaches_the_model(db, admin):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box")
        made = await run_tool(
            "create_environment",
            {"display_name": "Render env", "gpu": "nvidia", "runner_id": str(row.id)},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert made.status == "success", made.error
        refused = await run_tool(
            "update_sandbox_runner",
            {"runner_id": str(row.id), "dedicated": False},
            _actor(admin),
            confirm_cb=Asked(),
        )
    assert refused.status == "error"
    assert "«Render box» cannot stop being dedicated to GPU sandboxes." in refused.error
    assert "«Render env»" in refused.error


async def test_the_environment_tools_take_a_gpu_and_the_cards_label_it(db, admin):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box")
        ask = Asked()
        made = await run_tool(
            "create_environment",
            {"display_name": "Render env", "gpu": "nvidia"},
            _actor(admin),
            confirm_cb=ask,
        )
        assert made.status == "success", made.error
        assert made.data["gpu"] == "nvidia"
        assert ["GPU", "nvidia"] in ask.cards[0].rows
        assert "dedicated to GPU sandboxes" in _card(ask)

        ask = Asked()
        changed = await run_tool(
            "update_environment",
            {"environment_id": made.data["id"], "gpu": "any"},
            _actor(admin),
            confirm_cb=ask,
        )
        assert changed.status == "success" and changed.data["gpu"] == "any"
        assert ["GPU", "nvidia", "any"] in ask.cards[0].rows

        # A GPU the runner lacks reaches the model with its reason.
        refused = await run_tool(
            "update_environment",
            {"environment_id": made.data["id"], "gpu": "amd"},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert refused.status == "error"
        assert "«Render box» reports no AMD GPU." in refused.error
        refused_intel = await run_tool(
            "update_environment",
            {"environment_id": made.data["id"], "gpu": "intel"},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert refused_intel.status == "error"
        assert "«Render box» reports no Intel GPU." in refused_intel.error
        # null is unchanged.
        kept = await run_tool(
            "update_environment",
            {"environment_id": made.data["id"], "gpu": None, "max_instances": 2},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert kept.data["gpu"] == "any"


async def test_the_card_of_an_environment_without_a_gpu_has_no_gpu_row(db, admin):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        ask = Asked()
        await run_tool(
            "create_environment", {"display_name": "Plain"}, _actor(admin), confirm_cb=ask
        )
        assert all(row[0] != "GPU" for row in ask.cards[0].rows)


async def test_importing_a_definition_file_shows_the_gpu_it_asks_for(db, admin):
    me = _actor(admin)
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    document.update(gpu="nvidia")
    zipped = zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})
    attached = await admin_chat_files.store_upload(me.id, "text.zip", zipped, "application/zip")
    with RunnerWorld(db) as world:
        await world.add("Shared", HealthFake())
        _fake, row = await _gpu_runner(db, world, "Render box")
        ask = Asked()
        refused = await run_tool(
            "import_definition_file", {"file": attached.token}, me, confirm_cb=ask
        )
        assert refused.status == "error" and "not dedicated" in refused.error
        assert "Asks for" in _card(ask) and "a GPU (NVIDIA)" in _card(ask)
        ok = await run_tool(
            "import_definition_file",
            {"file": attached.token, "runner_id": str(row.id), "display_name": "Text"},
            me,
            confirm_cb=Asked(),
        )
        assert ok.status == "success", ok.error


async def test_every_gpu_field_of_the_tools_is_in_the_schema_the_model_reads(db):
    for name, fields in (
        ("create_sandbox_runner", {"dedicated"}),
        ("update_sandbox_runner", {"dedicated"}),
        ("create_environment", {"gpu"}),
        ("update_environment", {"gpu"}),
    ):
        schema = get_admin_tool(name).input_model.model_json_schema()
        assert fields <= schema["properties"].keys(), name
    # A service gets no GPU.
    for name in ("create_service", "update_service"):
        assert "gpu" not in get_admin_tool(name).input_model.model_json_schema()["properties"]


async def test_the_environment_tools_offer_intel_and_say_when_oneapi_needs_it(db, admin):
    for name in ("create_environment", "update_environment"):
        tool = get_admin_tool(name)
        schema = tool.input_model.model_json_schema()
        text = json.dumps(schema)
        assert '"intel"' in text, name
        assert "oneAPI needs Intel" in (tool.description or "") + text, name
