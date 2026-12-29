"""Definition settings reach a REAL sandbox: a declared tool sees an ordinary setting as its
``COLLHIVE_SETTING_<NAME>`` environment variable (the default, then a changed value on the next
call), reads a secret setting from the ``secrets`` of its stdin document, and the secret is in
neither its environment nor its command line.

Skips cleanly without a reachable daemon (the check of ``test_environment_jobs_docker``); CI runs
it. The images it builds are removed at the end.
"""

from __future__ import annotations

import json
import uuid

import pytest

import backend.services.execution_environments as svc
from backend.environments import dispatch
from backend.environments.context import SessionOwner, session_owner
from backend.schemas.definition_settings import SettingsPatch
from backend.schemas.execution_environments import EnvironmentToolSpec, ExecutionEnvironmentCreate
from backend.services import definition_settings as settings_svc
from backend.tests.fixtures.environment_sessions import make_conversation
from backend.tests.fixtures.runners import use_fake_runner
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_jobs_docker import (  # noqa: F401 - fixtures
    _run_jobs,
    cleanup,
    db,
    docker,
    runner,
)
from backend.tests.integration.test_user_personas_service import make_user

SECRET = "docker-secret-value-8812"
# Prints the setting, the size of the secret read from stdin (not the value), and whether the value
# is anywhere in the process's environment: the document's own "secrets" key is read with sed.
SCRIPT = (
    'doc="$(cat)"; '
    'echo "retries=$COLLHIVE_SETTING_RETRIES"; '
    'echo "stdin-has-secret=$(printf %s "$doc" | grep -c "\\"API_KEY\\":\\"[^\\"]\\{4,\\}\\"")"; '
    f'echo "env-has-secret=$(env | grep -c {SECRET})"'
)


def tool() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="report",
        description="Report what the tool was given",
        input_schema={"type": "object", "properties": {}},
        argv_template=["sh", "-c", SCRIPT],
        timeout_seconds=30,
    )


@pytest.mark.asyncio
async def test_a_tool_gets_its_settings_in_a_real_sandbox(
    db,  # noqa: F811 - the module's fixtures, imported above
    runner,  # noqa: F811
    docker,  # noqa: F811
    cleanup,  # noqa: F811
):
    admin = make_actor(await make_user(db, is_admin=True))
    environment = await svc.create_execution_environment(
        admin,
        ExecutionEnvironmentCreate(
            display_name=f"real {uuid.uuid4().hex[:6]}",
            packages=[],
            exec_tool_enabled=False,
            tools=[tool()],
            settings=[
                {"name": "RETRIES", "label": "Retries", "type": "integer", "default": 3},
                {"name": "API_KEY", "label": "API key", "type": "secret", "required": True},
            ],
        ),
    )
    cleanup.append(str(environment.id))
    assert await _run_jobs(runner) == 1
    await settings_svc.set_secret(admin, environment.id, "API_KEY", SECRET, kind="environment")
    user = await make_user(db)
    conversation = await make_conversation(db, user.id)

    async def call() -> dict:
        with use_fake_runner(runner), session_owner(SessionOwner(conversation_id=conversation.id)):
            return await dispatch.dispatch_environment_tool(
                environment.id,
                "report",
                {},
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                seq_ref=[0],
            )

    first = await call()
    assert first["exit_code"] == 0, first
    assert "retries=3" in first["stdout"]
    assert "stdin-has-secret=1" in first["stdout"]
    assert "env-has-secret=0" in first["stdout"]
    assert SECRET not in json.dumps(first)

    await settings_svc.update_settings(admin, environment.id, SettingsPatch(values={"RETRIES": 9}))
    assert "retries=9" in (await call())["stdout"]
