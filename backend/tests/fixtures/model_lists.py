"""Test helpers for the model lists.

A model setting is ONE ordered list (``persona_model_entries`` /
``skill_model_entries`` / ``system_model_entries``); entry 1 is the first
choice. A persona's lives in ``persona_access.set_persona_models``; these are
the skill and system ones. They write the rows straight through the ORM — no validation, no
audit — for tests that need a setting in a given state. A test of the
validation itself calls ``backend.services.model_settings`` or the API.

Each takes the test's open ``db`` session and flushes (never commits).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete

from backend.db.constants import SystemModelSetting
from backend.db.models.model_settings import SkillModelEntry, SystemModelEntry
from backend.db.models.platform import SystemConfig

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: An entry: a model id, or ``("chain", chain_id)`` for a chain.
Entry = UUID | tuple[str, UUID]


def _fields(entry: Entry) -> dict[str, UUID | None]:
    if isinstance(entry, tuple):
        return {"model_id": None, "chain_id": entry[1]}
    return {"model_id": entry, "chain_id": None}


def chain(chain_id: UUID) -> tuple[str, UUID]:
    """A chain entry for the helpers below."""
    return ("chain", chain_id)


async def ensure_system_config(db: AsyncSession) -> SystemConfig:
    """The ``system_config`` singleton, created when the test has none."""
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="0.0.0")
        db.add(config)
        await db.flush()
    return config


async def set_skill_models(db: AsyncSession, skill_id: UUID, *entries: Entry) -> None:
    """Replace a skill's model-override list with *entries*, in order."""
    await db.execute(delete(SkillModelEntry).where(SkillModelEntry.skill_id == skill_id))
    db.add_all(
        SkillModelEntry(skill_id=skill_id, position=i, **_fields(e)) for i, e in enumerate(entries)
    )
    await db.flush()


async def set_system_models(
    db: AsyncSession, setting: SystemModelSetting | str, *entries: Entry
) -> None:
    """Replace one ``system_config`` setting's model list with *entries*
    (creating the singleton row when the test has none)."""
    await ensure_system_config(db)
    key = SystemModelSetting(setting)
    await db.execute(delete(SystemModelEntry).where(SystemModelEntry.setting == key))
    db.add_all(
        SystemModelEntry(setting=key, position=i, **_fields(e)) for i, e in enumerate(entries)
    )
    await db.flush()
