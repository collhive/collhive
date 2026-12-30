"""Admin Control tool registry + read-only tools.

Importing this package registers every built-in Admin Control tool with the
module-level registry in ``registry.py`` (the ``@admin_tool`` decorator's
import-time side effect on ``automation_blocks``) — mirrors how
``backend.db.models`` submodules register themselves on ``Base.metadata``
simply by being imported.

NOT wired to ``backend.admin_agent.agent.AdminAgent`` yet — that integration
(adapting these into native tool-calling constructs behind a
``system_config`` toggle) comes later. This package is engine-agnostic and
directly callable/testable on its own; it must never depend on the LLM
tool-calling library used elsewhere in this codebase.
"""

from backend.admin_agent.tools import api_wrappers as api_wrappers  # noqa: F401
from backend.admin_agent.tools import automation_blocks as automation_blocks  # noqa: F401
from backend.admin_agent.tools import (
    automation_blocks_write as automation_blocks_write,  # noqa: F401
)
from backend.admin_agent.tools import automation_blueprints as automation_blueprints  # noqa: F401
from backend.admin_agent.tools import (
    automation_blueprints_write as automation_blueprints_write,  # noqa: F401
)
from backend.admin_agent.tools import automation_runs as automation_runs  # noqa: F401
from backend.admin_agent.tools import builtin_tools as builtin_tools  # noqa: F401
from backend.admin_agent.tools import (
    builtin_tools_write as builtin_tools_write,  # noqa: F401
)
from backend.admin_agent.tools import chat_runners as chat_runners  # noqa: F401
from backend.admin_agent.tools import (
    definition_settings as definition_settings,  # noqa: F401
)
from backend.admin_agent.tools import (
    definition_sources as definition_sources,  # noqa: F401
)
from backend.admin_agent.tools import (
    definition_sources_write as definition_sources_write,  # noqa: F401
)
from backend.admin_agent.tools import definitions as definitions  # noqa: F401
from backend.admin_agent.tools import definitions_write as definitions_write  # noqa: F401
from backend.admin_agent.tools import (
    environment_daemons as environment_daemons,  # noqa: F401
)
from backend.admin_agent.tools import (
    environment_helpers as environment_helpers,  # noqa: F401
)
from backend.admin_agent.tools import (
    environment_sessions as environment_sessions,  # noqa: F401
)
from backend.admin_agent.tools import (
    execution_environments as execution_environments,  # noqa: F401
)
from backend.admin_agent.tools import (
    execution_environments_write as execution_environments_write,  # noqa: F401
)
from backend.admin_agent.tools import groups as groups  # noqa: F401
from backend.admin_agent.tools import groups_write as groups_write  # noqa: F401
from backend.admin_agent.tools import helper_files as helper_files  # noqa: F401
from backend.admin_agent.tools import llm_models as llm_models  # noqa: F401
from backend.admin_agent.tools import llm_models_write as llm_models_write  # noqa: F401
from backend.admin_agent.tools import local_mcp_servers as local_mcp_servers  # noqa: F401
from backend.admin_agent.tools import (
    local_mcp_servers_write as local_mcp_servers_write,  # noqa: F401
)
from backend.admin_agent.tools import mcp_servers as mcp_servers  # noqa: F401
from backend.admin_agent.tools import mcp_servers_write as mcp_servers_write  # noqa: F401
from backend.admin_agent.tools import model_chains as model_chains  # noqa: F401
from backend.admin_agent.tools import model_chains_write as model_chains_write  # noqa: F401
from backend.admin_agent.tools import (
    model_settings_write as model_settings_write,  # noqa: F401
)
from backend.admin_agent.tools import navigation as navigation  # noqa: F401
from backend.admin_agent.tools import personas as personas  # noqa: F401
from backend.admin_agent.tools import personas_write as personas_write  # noqa: F401
from backend.admin_agent.tools import platform_activity as platform_activity  # noqa: F401
from backend.admin_agent.tools import release_info as release_info  # noqa: F401
from backend.admin_agent.tools import sandbox_runners as sandbox_runners  # noqa: F401
from backend.admin_agent.tools import (
    sandbox_runners_write as sandbox_runners_write,  # noqa: F401
)
from backend.admin_agent.tools import security_profiles as security_profiles  # noqa: F401
from backend.admin_agent.tools import (
    security_profiles_write as security_profiles_write,  # noqa: F401
)
from backend.admin_agent.tools import services as services  # noqa: F401
from backend.admin_agent.tools import services_write as services_write  # noqa: F401
from backend.admin_agent.tools import skills as skills  # noqa: F401
from backend.admin_agent.tools import skills_write as skills_write  # noqa: F401
from backend.admin_agent.tools import system_config as system_config  # noqa: F401
from backend.admin_agent.tools import (
    system_config_write as system_config_write,  # noqa: F401
)
from backend.admin_agent.tools import tenant_config as tenant_config  # noqa: F401
from backend.admin_agent.tools import (
    tenant_config_write as tenant_config_write,  # noqa: F401
)
from backend.admin_agent.tools import tool_ask_write as tool_ask_write  # noqa: F401
from backend.admin_agent.tools import user_personas as user_personas  # noqa: F401
from backend.admin_agent.tools import user_personas_write as user_personas_write  # noqa: F401
from backend.admin_agent.tools import users as users  # noqa: F401
from backend.admin_agent.tools import users_write as users_write  # noqa: F401
from backend.admin_agent.tools.registry import (
    AdminTool,
    Ref,
    UiEffect,
    admin_tool,
    get_admin_tool,
    list_admin_tools,
)
from backend.admin_agent.tools.results import AdminToolResult, AdminToolResultStatus
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, ConfirmCallback, run_admin_tool

__all__ = [
    "AdminTool",
    "Ref",
    "UiEffect",
    "admin_tool",
    "get_admin_tool",
    "list_admin_tools",
    "AdminToolResult",
    "AdminToolResultStatus",
    "AdminToolAuditCtx",
    "ConfirmCallback",
    "run_admin_tool",
]
