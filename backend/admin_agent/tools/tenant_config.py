"""Read-only Admin Control tool over the Tenant Config domain.

Mirrors ``backend/admin_agent/tools/system_config.py`` — this domain's read
tool. Calls the shared service layer (``backend/services/tenant_config.py``)
— never reimplements admin logic — and is ``mutating=False``, so the
confirm-gate in ``wrapper.run_admin_tool`` is a no-op for it in practice.

``tenant_config`` is a singleton row — there is no id parameter, unlike the
collection-shaped domains (``llm_models``/``skills``/``rbac``). The read
tool returns the FULL admin response (including OIDC/deployment fields and
``auth_sources``, so the assistant can accurately describe current auth
configuration if asked) — only the WRITE tools' input schemas are narrowed
(see ``tenant_config_write.py``'s module docstring for why; ``auth_sources``
itself is changed through the separate ``set_auth_sources`` tool, not through
``update_tenant_config``).
"""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.tenant import TenantConfigAdminResponse
from backend.services.actor import Actor
from backend.services.tenant_config import get_tenant_config as _get_tenant_config_service


class GetTenantConfigInput(BaseModel):
    """No parameters — there is exactly one tenant_config row."""


@admin_tool(
    name="get_tenant_config",
    mutating=False,
    input_model=GetTenantConfigInput,
    description=(
        "Get the tenant's configuration: branding (app display name, logo, "
        "primary color, welcome message, support email), operational "
        "settings (conversation retention days, detailed-view mode), "
        "deployment/auth settings (OIDC issuer/client id/scopes/audience, "
        "public URL, frontend URL), and which login method(s) this tenant "
        "accepts (auth_sources: local | oidc | both). Read-only — use "
        "update_tenant_config to change the branding/operational fields, "
        "or set_auth_sources to change auth_sources; deployment/OIDC "
        "fields themselves are not chat-editable."
    ),
)
async def get_tenant_config(
    args: GetTenantConfigInput, *, actor: Actor
) -> TenantConfigAdminResponse:
    return await _get_tenant_config_service()
