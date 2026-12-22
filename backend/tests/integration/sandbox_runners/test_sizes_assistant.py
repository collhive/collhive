"""The Admin Assistant's sandbox-size fields: the runner tools take and
show the six sizes, the environment and service tools take CPUs (and an environment's memory and
work space) with 0 clearing them, the cards label every one of them, a refusal reaches the model
with its numbers, and importing a definition takes a runner. All behind the confirm gate."""

from __future__ import annotations

import json

import pytest
import yaml
from backend.admin_agent.tools.registry import get_admin_tool
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import admin_chat_files, sandbox_runners
from backend.services import execution_environments as environments_svc
from backend.services import tool_services as services_svc
from backend.tests.fixtures.assistant_tools import Asked, run_tool
from backend.tests.fixtures.definitions import fixture_files, zip_files
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.sandbox_runners.test_health import HealthFake

pytestmark = pytest.mark.asyncio

BIG = {"max_cpus": 8, "max_memory_mib": 16384, "max_work_mib": 4096}


def _actor(admin):
    return make_actor(admin, is_admin=True)


def _card(asked: Asked) -> str:
    return json.dumps([asked.cards[0].rows, asked.cards[0].notes])


async def test_the_runner_tools_create_change_and_list_the_sizes(db, admin):
    ask = Asked()
    made = await run_tool(
        "create_sandbox_runner",
        {
            "display_name": "Big box",
            "base_url": "http://localhost:8100",
            "default_cpus": 2,
            "default_memory_mib": 4096,
            "max_cpus": 8,
            "max_memory_mib": 16384,
            "max_work_mib": 4096,
        },
        _actor(admin),
        confirm_cb=ask,
    )
    assert made.status == "success", made.error
    assert (made.data["default_cpus"], made.data["max_memory_mib"]) == (2, 16384)
    card = _card(ask)
    for label in (
        "Default CPUs",
        "Default memory (MiB)",
        "Maximum CPUs",
        "Maximum work space (MiB)",
    ):
        assert label in card, label

    ask = Asked()
    changed = await run_tool(
        "update_sandbox_runner",
        {"runner_id": made.data["id"], "max_cpus": 16, "default_work_mib": 2048},
        _actor(admin),
        confirm_cb=ask,
    )
    assert changed.status == "success", changed.error
    assert changed.data["max_cpus"] == 16 and changed.data["default_work_mib"] == 2048
    assert "Maximum CPUs" in _card(ask) and "16" in _card(ask)

    listed = await run_tool("list_sandbox_runners", {}, _actor(admin), confirm_cb=Asked())
    (runner,) = listed.data["runners"]
    assert runner["max_cpus"] == 16 and "host_cpus" in runner


async def test_a_refused_size_reaches_the_model_with_the_numbers(db, admin):
    with RunnerWorld(db) as world:
        row = await world.add("Big box", HealthFake(), **BIG)
        env = await environments_svc.create_execution_environment(
            _actor(admin), ExecutionEnvironmentCreate(display_name="Render env", cpus=8)
        )
        refused = await run_tool(
            "update_sandbox_runner",
            {"runner_id": str(row.id), "max_cpus": 4},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert refused.status == "error"
        assert "«Big box» sandbox runner allows at most 4 CPUs" in refused.error
        assert "«Render env» asks for 8 CPUs" in refused.error
        assert env.cpus == 8


async def test_the_environment_tools_take_a_size_and_zero_clears_it(db, admin):
    with RunnerWorld(db) as world:
        await world.add("Big box", HealthFake(), **BIG)
        ask = Asked()
        made = await run_tool(
            "create_environment",
            {"display_name": "Render env", "cpus": 4, "memory_mib": 8192, "work_mib": 2048},
            _actor(admin),
            confirm_cb=ask,
        )
        assert made.status == "success", made.error
        assert (made.data["cpus"], made.data["memory_mib"], made.data["work_mib"]) == (
            4,
            8192,
            2048,
        )
        for label in ("CPUs", "Memory (MiB)", "Work space (MiB)"):
            assert label in _card(ask), label

        env_id = made.data["id"]
        # null / absent is unchanged, like every other field of every tool.
        ask = Asked()
        kept = await run_tool(
            "update_environment",
            {"environment_id": env_id, "cpus": None, "max_instances": 2},
            _actor(admin),
            confirm_cb=ask,
        )
        assert kept.status == "success", kept.error
        assert kept.data["cpus"] == 4
        # 0 clears one size back to the runner's default.
        ask = Asked()
        cleared = await run_tool(
            "update_environment",
            {"environment_id": env_id, "cpus": 0, "memory_mib": 4096},
            _actor(admin),
            confirm_cb=ask,
        )
        assert cleared.status == "success", cleared.error
        assert cleared.data["cpus"] is None and cleared.data["memory_mib"] == 4096
        assert "runner default" in _card(ask) and "CPUs" in _card(ask)

        refused = await run_tool(
            "update_environment",
            {"environment_id": env_id, "cpus": 16},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert refused.status == "error"
        assert (
            "«Render env» asks for 16 CPUs; "
            "the «Big box» sandbox runner allows at most 8 CPUs per sandbox" in (refused.error)
        )


async def test_the_service_tools_take_cpus_and_zero_clears_them(db, admin):
    with RunnerWorld(db) as world:
        await world.add("Big box", HealthFake(), **BIG)
        ask = Asked()
        made = await run_tool(
            "create_service",
            {"display_name": "Pages", "runtime": "python", "source": "x = 1\n", "cpus": 4},
            _actor(admin),
            confirm_cb=ask,
        )
        assert made.status == "success", made.error
        assert made.data["cpus"] == 4
        service_id = made.data["id"]
        ask = Asked()
        changed = await run_tool(
            "update_service",
            {"service_id": service_id, "cpus": 6},
            _actor(admin),
            confirm_cb=ask,
        )
        assert changed.status == "success" and changed.data["cpus"] == 6
        assert "CPUs" in _card(ask) and "4" in _card(ask) and "6" in _card(ask)
        cleared = await run_tool(
            "update_service",
            {"service_id": service_id, "cpus": 0},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert cleared.data["cpus"] is None
        refused = await run_tool(
            "update_service",
            {"service_id": service_id, "cpus": 9},
            _actor(admin),
            confirm_cb=Asked(),
        )
        assert refused.status == "error" and "«Pages» asks for 9 CPUs" in refused.error


async def test_importing_a_definition_file_takes_a_runner_and_the_card_says_what_it_asks_for(
    db, admin
):
    me = _actor(admin)
    files = fixture_files("text_tools")
    document = yaml.safe_load(files["definition.yaml"])
    document.update(cpus=4, memory_mib=8192)
    zipped = zip_files({**files, "definition.yaml": yaml.safe_dump(document).encode()})
    attached = await admin_chat_files.store_upload(me.id, "text.zip", zipped, "application/zip")
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        big = await world.add("Big box", HealthFake(), **BIG)
        ask = Asked()
        refused = await run_tool(
            "import_definition_file", {"file": attached.token}, me, confirm_cb=ask
        )
        assert refused.status == "error" and "asks for 4 CPUs" in refused.error
        assert "Asks for" in _card(ask) and "4 CPUs" in _card(ask) and "8 GiB memory" in _card(ask)
        assert "Default (Alpha)" in _card(ask)

        ask = Asked()
        ok = await run_tool(
            "import_definition_file",
            {"file": attached.token, "runner_id": str(big.id), "display_name": "Text"},
            me,
            confirm_cb=ask,
        )
        assert ok.status == "success", ok.error
        assert "Big box" in _card(ask)
        env = await environments_svc.get_execution_environment(ok.data["server_id"])
        assert env.runner_id == big.id and env.cpus == 4


async def test_every_size_field_of_the_tools_is_in_the_schema_the_model_reads(db):
    for name, fields in (
        (
            "create_sandbox_runner",
            {"default_cpus", "default_memory_mib", "default_work_mib", "max_cpus",
             "max_memory_mib", "max_work_mib"},
        ),
        (
            "update_sandbox_runner",
            {"default_cpus", "default_memory_mib", "default_work_mib", "max_cpus",
             "max_memory_mib", "max_work_mib"},
        ),
        ("create_environment", {"cpus", "memory_mib", "work_mib"}),
        ("update_environment", {"cpus", "memory_mib", "work_mib"}),
        ("create_service", {"cpus"}),
        ("update_service", {"cpus"}),
        ("import_definition_file", {"runner_id"}),
        ("use_catalog_definition", {"runner_id"}),
    ):  # fmt: skip
        schema = get_admin_tool(name).input_model.model_json_schema()
        assert fields <= schema["properties"].keys(), name


async def test_the_service_layer_is_untouched_by_the_assistants_zero(db, admin):
    # The REST patch clears with null; the Assistant's 0 is translated before the service.
    with RunnerWorld(db) as world:
        await world.add("Big box", HealthFake(), **BIG)
        env = await environments_svc.create_execution_environment(
            _actor(admin), ExecutionEnvironmentCreate(display_name="E", cpus=2)
        )
        with pytest.raises(Exception, match="between 1 and 64"):
            await environments_svc.update_execution_environment(
                _actor(admin), env.id, ExecutionEnvironmentPatch(cpus=0)
            )
    assert services_svc and sandbox_runners
