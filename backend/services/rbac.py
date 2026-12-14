"""Employee-facing accessible-skill reads — NOT admin-gated.

These back ``backend/api/employee.py``. The access rules themselves live in
``backend/rbac/enforce.py`` (persona connections filtered by the security
profile); this service delegates to it inside its own
session so the router imports no SQLAlchemy and no ORM rows cross the
boundary.

The admin roles/grants/per-role chat policy functions that used to live
here went with the ``roles`` table.
"""

from __future__ import annotations

from uuid import UUID

from backend.db.models.configuration import Skill
from backend.rbac.enforce import get_accessible_offers
from backend.schemas.employee import EmployeeSkill
from backend.services._session import session
from backend.services.employee_skill_view import skills_to_employee_skills


async def list_accessible_skills(user_id: UUID) -> list[EmployeeSkill]:
    """Return the skills the user can reach — one of their connected,
    enabled personas offers each (``enforce.get_accessible_offers``)
    — so listing is exactly the set the same user would
    pass at dispatch. Each row's ``persona_ids`` lists every
    connected persona offering it, in picker order.

    each row's ``tools``/``personal`` are resolved via
    ``backend.services.employee_skill_view.skills_to_employee_skills`` —
    the caller's own personal skills (``skills.owner_user_id``)
    come back with ``personal=True`` and every OTHER user's
    personal skills are absent to begin with.
    """
    async with session() as db:
        persona_ids_by_skill: dict[UUID, list[UUID]] = {}
        skills_by_id: dict[UUID, Skill] = {}
        for skill, persona in await get_accessible_offers(user_id, db):
            skills_by_id.setdefault(skill.id, skill)
            persona_ids_by_skill.setdefault(skill.id, []).append(persona.id)
        rows = await skills_to_employee_skills(db, list(skills_by_id.values()), user_id)
        return [
            row.model_copy(update={"persona_ids": persona_ids_by_skill.get(row.id, [])})
            for row in rows
        ]
