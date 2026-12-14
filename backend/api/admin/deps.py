from typing import Annotated

from fastapi import Depends, HTTPException, status

from backend.auth.jwt import get_current_user
from backend.db.constants import UserRole
from backend.services.actor import Actor


async def get_admin_user(actor: Annotated[Actor, Depends(get_current_user)]) -> Actor:
    """The authenticated caller, 403 unless ``users.role`` is ``admin``
    (``UserRole``; the roles table is gone).

    The auth boundary (``get_current_user``) returns a
    frozen ``Actor`` carrying the user's role, so this is a pure check —
    no ``Depends(get_db)``, no session, no query. That is what makes
    one-connection-per-request true for admin routes (pinned by
    ``test_connection_per_request.py``).
    """
    if actor.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return actor


AdminUser = Annotated[Actor, Depends(get_admin_user)]


async def get_admin_actor(actor: Annotated[Actor, Depends(get_admin_user)]) -> Actor:
    """The admin caller as a plain identity, for passing into the service layer.

    Now a passthrough: ``get_admin_user`` already yields the ``Actor`` built at
    the auth boundary. The name (and the ``AdminActor`` alias) is kept so the
    routes and tests that adopted it during the DB-access migration keep working —
    and so there is still exactly ONE admin check: tests that override
    ``get_admin_user`` to inject a caller are honoured here too, because this
    depends on it rather than re-checking the role.
    """
    return actor


AdminActor = Annotated[Actor, Depends(get_admin_actor)]
