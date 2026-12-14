"""Admin credential-maintenance endpoints (thinned to a pure REST
adapter).

Both handlers are thin wrappers over ``backend.services.credentials``: the
bulk OAuth-token revocation and the pgcrypto rekey (including its dual-key
``PGCRYPTO_KEY_NEW`` gate, the re-encrypt SQL, the ``clear_model_cache()``
invalidation, and the ``audit_admin_actions`` writes) all live in the
service. For the known rekey/decrypt restart caveat, tracked
in the service module.
"""

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.services.credentials import rekey_credentials as _rekey_credentials_service
from backend.services.credentials import rotate_oauth_tokens as _rotate_oauth_tokens_service
from backend.services.errors import ValidationError

router = APIRouter(prefix="/api/admin/credentials", tags=["admin-credentials"])


@router.post("/rotate-oauth", status_code=status.HTTP_204_NO_CONTENT)
async def rotate_oauth_tokens(
    admin: AdminActor,
) -> None:
    """Delete all OAuth tokens, forcing every user to re-authenticate at next launch."""
    await _rotate_oauth_tokens_service(admin)


@router.post("/rekey", status_code=status.HTTP_204_NO_CONTENT)
async def rekey_credentials(
    admin: AdminActor,
) -> None:
    """Re-encrypt all credentials under PGCRYPTO_KEY_NEW. Backend must be in dual-key mode."""
    try:
        await _rekey_credentials_service(admin)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
