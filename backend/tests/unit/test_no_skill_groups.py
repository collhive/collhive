"""Skill groups were removed: personas are the
routing container. A cheap guard against a stale branch reintroducing them
— the `.importlinter` contract 4 catches an IMPORT of a skill-groups module;
this pins the modules' absence, the model and the table."""

from __future__ import annotations

import importlib.util

import pytest

import backend.db.models  # noqa: F401 — registers every model on Base.metadata
from backend.db.base import Base
from backend.db.models import configuration


@pytest.mark.parametrize(
    "module",
    [
        "backend.db.models.skill_groups",
        "backend.services.skill_groups",
        "backend.schemas.skill_groups",
        "backend.api.admin.skill_groups",
        "backend.admin_agent.tools.skill_groups",
        "backend.admin_agent.tools.skill_groups_write",
    ],
)
def test_skill_groups_module_does_not_exist(module: str) -> None:
    assert importlib.util.find_spec(module) is None, f"{module} was removed with the skill groups"


def test_no_skill_group_model_or_table() -> None:
    assert not hasattr(configuration, "SkillGroup")
    assert "skill_groups" not in Base.metadata.tables
    skill_columns = set(Base.metadata.tables["skills"].columns.keys())
    assert not skill_columns & {"group_id", "role_grant_opt_in"}
    assert "skill_group_id" not in Base.metadata.tables["personas"].columns
