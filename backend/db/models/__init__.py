# Import all models so Alembic's autogenerate can discover them via Base.metadata.
from backend.db.models.automations import (  # noqa: F401
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.configuration import (  # noqa: F401
    McpServer,
    Skill,
    SkillTool,
    ToolAskSetting,
    UserToolAskGrant,
)
from backend.db.models.conversations import (  # noqa: F401
    Conversation,
    ConversationPersona,
    Message,
    MessageAnswerCheck,
)
from backend.db.models.credentials import (  # noqa: F401
    LlmProviderCredential,
    OauthToken,
    UserMcpToolView,
)
from backend.db.models.environments import (  # noqa: F401
    DefinitionSettingNotice,
    DefinitionSettingValue,
    EnvironmentBuild,
    EnvironmentHelper,
    EnvironmentSecret,
    EnvironmentSession,
    EnvironmentSessionFile,
    EnvironmentSessionHelperSync,
    EnvironmentTest,
    EnvironmentTool,
    ExecutionEnvironment,
)
from backend.db.models.governance import AdminAction, AgentTraceEvent, AuditEvent  # noqa: F401
from backend.db.models.groups import Group, GroupMember, GroupPersona  # noqa: F401
from backend.db.models.identity import User  # noqa: F401
from backend.db.models.model_settings import (  # noqa: F401
    PersonaCheckModelEntry,
    PersonaModelEntry,
    SkillModelEntry,
    SystemModelEntry,
)
from backend.db.models.personas import (  # noqa: F401
    Persona,
    PersonaAutomation,
    PersonaServer,
    PersonaSkill,
    UserPersona,
)
from backend.db.models.platform import BusPayload, ChatRunnerRow, SystemConfig  # noqa: F401
from backend.db.models.providers import (  # noqa: F401 (no FK deps — must come first)
    LlmModel,
    LlmProvider,
    ModelChain,
    ModelChainMember,
)
from backend.db.models.push import PushSubscription, PushVapidKey  # noqa: F401
from backend.db.models.security_profiles import (  # noqa: F401
    SecurityProfile,
    SecurityProfileServer,
    SecurityProfileTool,
)
from backend.db.models.services import Service, ServiceContainer, ServiceRevision  # noqa: F401
from backend.db.models.tenant import TenantConfig  # noqa: F401
