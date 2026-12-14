"""``users.role`` has two spellings that must agree:
the ``UserRole`` StrEnum (``backend.db.constants``, which builds the
``ck_users_role`` CHECK — see ``test_enum_check_parity.py``) and the
``UserRoleLiteral`` the API schemas use so OpenAPI/TypeScript get a closed
enum. A value added to one and not the other would be accepted by the API
and refused by the database, or vice versa."""

from typing import get_args

from backend.db.constants import UserRole
from backend.schemas.users import UserRoleLiteral


def test_user_role_literal_matches_enum() -> None:
    assert set(get_args(UserRoleLiteral)) == {r.value for r in UserRole}
    assert {r.value for r in UserRole} == {"admin", "user"}
