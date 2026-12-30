// Adapter interface, context, and hook — re-exported from @collhive/chat-core
// Types — re-exported from @collhive/chat-core
// Local settings — re-exported from @collhive/chat-core
export type {
  ConsentStatus,
  CredentialStatus,
  DeclinedConsents,
  GrantedLocalConsent,
  LocalUserSettings,
  PlatformAdapter,
  Transport,
  Turn,
} from "@collhive/chat-core";
export {
  clearSetting,
  copyText,
  getSetting,
  newId,
  PlatformAdapterProvider,
  setSetting,
  useAdapter,
  useMessages,
} from "@collhive/chat-core";
export type { BoardColumnId } from "./automationBoardLogic";
// Components
export { default as AttachButton } from "./components/AttachButton";
export { default as AttachmentThumbnail } from "./components/AttachmentThumbnail";
export { default as AttachmentThumbnailRow } from "./components/AttachmentThumbnailRow";
export type { ComposerStatus } from "./components/AutomationComposerToolbar";
// The shared automation graph composer ("one composer component, shared... each host supplies its own data
// source... and toolbar copy"). `AutomationGraphComposer` is the ONE
// top-level export a host needs (the employee `AutomationsScreen`, and now
// the admin blueprint composer, both consume it directly) — its internal
// pieces (Board/Canvas/step panel/block picker/issues panel) stay
// unexported on purpose, so there is exactly one supported way to host a
// composer. `useAutomationBlockCatalog` is the block-catalog-fetching half
// a host needs alongside it (see that hook's own docstring for why
// `AutomationsScreen` keeps its own, separate, pre-existing fetch).
export type { AutomationGraphComposerProps } from "./components/AutomationGraphComposer";
export { default as AutomationGraphComposer } from "./components/AutomationGraphComposer";
export { default as ChatScreen } from "./components/ChatScreen";
export type { ConfirmModalProps } from "./components/ConfirmModal";
export { default as ConfirmModal } from "./components/ConfirmModal";
export { default as ConsentPopupStatus } from "./components/ConsentPopupStatus";
export { default as ConversationListItem } from "./components/ConversationListItem";
export { default as ConversationsSidebar } from "./components/ConversationsSidebar";
export { default as CredentialForm } from "./components/CredentialForm";
export { default as DeleteGroupConfirmModal } from "./components/DeleteGroupConfirmModal";
export { eyeGlyph } from "./components/eyeGlyph";
export { default as ImprovePromptButton } from "./components/ImprovePromptButton";
export { default as ImprovePromptPanel } from "./components/ImprovePromptPanel";
export { default as ImprovePromptUndo } from "./components/ImprovePromptUndo";
export { default as InlineConsentMessage } from "./components/InlineConsentMessage";
export { default as LocalToolsTab } from "./components/LocalToolsTab";
export { default as LoginScreen } from "./components/LoginScreen";
export { default as MarkdownBody } from "./components/MarkdownBody";
export { default as MessageBubble } from "./components/MessageBubble";
export { default as PasswordInput } from "./components/PasswordInput";
export { default as PersonaAvatar } from "./components/PersonaAvatar";
export type { Persona } from "./components/PersonaIndicator";
export { default as PersonaIndicator } from "./components/PersonaIndicator";
export { default as PersonaSelector } from "./components/PersonaSelector";
export type { SettingsMenuItem } from "./components/SettingsMenu";
export { default as SettingsMenu } from "./components/SettingsMenu";
export { default as TokensPanel } from "./components/TokensPanel";
export type { OpenLiveView } from "./components/ToolLiveView";
export { default as ToolLiveView } from "./components/ToolLiveView";
export { default as TracePanel } from "./components/TracePanel";
export { default as UserBadge } from "./components/UserBadge";
export { defaultMarkdownParser, setMarkdownWorkerFactory } from "./defaultMarkdownParser";
// Hooks
export { useChatSession } from "./hooks/useChatSession";
export { useConversation } from "./hooks/useConversation";
export { useConversations } from "./hooks/useConversations";
export { useImprovePrompt } from "./hooks/useImprovePrompt";
export { useMyTokens } from "./hooks/useMyTokens";
export { usePersonas } from "./hooks/usePersonas";
export type { EmployeeSkill } from "./hooks/useSkills";
export { useSkills } from "./hooks/useSkills";
export type { UseThemePreferenceResult } from "./hooks/useThemePreference";
export { useThemePreference } from "./hooks/useThemePreference";
export { useTraceEvents } from "./hooks/useTraceEvents";
export type { MarkdownParser, WorkerLike } from "./markdownParser";
export { createMarkdownParser, MARKDOWN_WORKER_TIMEOUT_MS } from "./markdownParser";
export { THEME_SWITCH_OPTIONS } from "./themeOptions";
export type {
  AutomationBlockCatalogClient,
  UseAutomationBlockCatalogResult,
} from "./useAutomationBlockCatalog";
export { useAutomationBlockCatalog } from "./useAutomationBlockCatalog";
export type { AutomationDraftClient, DraftSaveError } from "./useAutomationDraft";
