"""Auth dep that accepts Bearer token (Electron) or session cookie (web).

get_current_user in jwt.py already implements this dual path:
Bearer first, session cookie fallback. Re-export it under a descriptive
name for call sites that explicitly want both auth paths.

Like get_current_user, this returns a frozen ``Actor``
(backend/services/actor.py), never an ORM ``User``.
"""

from backend.auth.jwt import get_current_user as get_current_user_dual

__all__ = ["get_current_user_dual"]
