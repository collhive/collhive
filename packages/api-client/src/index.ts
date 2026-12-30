import type {
  AdminActionResponse,
  AdminChatFileOut,
  AdminFeatures,
  AdminGroupCreateRequest,
  AdminGroupDeletePreview,
  AdminGroupListItem,
  AdminGroupMembersResult,
  AdminGroupPersonasResult,
  AdminGroupResponse,
  AdminGroupUsageVisibilityRequest,
  AdminPromptImprovementRequest,
  AdminUserConversationsSummary,
  AnswerCheckOut,
  AuditEventPage,
  AuditEventResponse,
  AuthSourcesPatch,
  AutomationBlockOut,
  AutomationCreate,
  AutomationDeliveryOut,
  AutomationGraphSave,
  AutomationOut,
  AutomationPersonalSkillOption,
  AutomationRunOut,
  AutomationRunRequest,
  AutomationRunResponse,
  AutomationRunsSummary,
  AutomationUpdate,
  BackendApiEmployeeSkillResponse,
  BackendLlmDiscoverySchemasDiscoveryResult,
  BackendSchemasSkillsSkillResponse,
  BlockCreate,
  BlockedSitesResponse,
  BlockResponse,
  BlockUpdate,
  BlueprintAdminCreate,
  BlueprintAdminDetail,
  BlueprintAdminListItem,
  BlueprintAdminPatch,
  BlueprintEnableRequest,
  BlueprintGraphSave,
  BlueprintOut,
  BranchFromRunRequest,
  BranchFromRunResult,
  BuiltinToolsResponse,
  BulkSkillCreate,
  BulkSkillResult,
  CatalogPick,
  CatalogResponse,
  CatalogUse,
  ChatRunnersOverview,
  ConversationDetail,
  ConversationDraftOut,
  ConversationGroup,
  ConversationGroupPage,
  ConversationPatch,
  ConversationPersonasResult,
  ConversationSummary,
  ConversationSummaryTextOut,
  ConversationUsageOut,
  DashboardOut,
  DefinitionImportResponse,
  DefinitionPreviewResponse,
  DefinitionSettingsRequest,
  DefinitionSettingsResponse,
  DefinitionSourceCreate,
  DefinitionSourcePatch,
  DefinitionSourceResponse,
  DefinitionUpdatePreview,
  DefinitionUpdateResponse,
  DeleteAllResult,
  DeleteGroupResult,
  DetailLevelRequest,
  DiscoveredModel,
  DiscoveredOperation,
  DraftDescriptionRequest,
  EmployeePersona,
  EmployeePersonaHistory,
  EnvironmentBuildResponse,
  EnvironmentBuildSummary,
  EnvironmentEndedSessionPage,
  EnvironmentHelperDetail,
  EnvironmentHelperSummary,
  EnvironmentSessionDaemonList,
  EnvironmentSessionDaemonsRestarted,
  EnvironmentSessionDetail,
  EnvironmentSessionStopResponse,
  EnvironmentSessionSummary,
  EnvironmentTestResponse,
  EnvironmentTestSummary,
  ExecutionEnvironmentCreate,
  ExecutionEnvironmentPatch,
  ExecutionEnvironmentResponse,
  GraphValidateResponse,
  HealthResponse,
  HelperFileCreate,
  HelperFileRead,
  HelperFilesResponse,
  HelperFileWrite,
  InstanceUpdateRequest,
  LocalMcpServerCreate,
  LocalMcpServerPatch,
  LocalMcpServerResponse,
  ManifestRefreshResult,
  McpOAuthConnectStart,
  McpServerCreate,
  McpServerManifest,
  McpServerPatch,
  McpServerResponse,
  McpTestResult,
  MemberCandidate,
  MeResponse,
  MeTokenOut,
  ModelChainCreate,
  ModelChainResponse,
  ModelCreate,
  ModelDeleteChainImpact,
  ModelPatch,
  ModelRefreshPreview,
  ModelRefreshResult,
  ModelRefreshSelection,
  ModelResponse,
  NativeLogoutResponse,
  OAuthConsentClaimResponse,
  OAuthRediscoverResult,
  OauthEventResponse,
  OpenApiImportResult,
  PersonaAttachableServer,
  PersonaAttachableSkill,
  PersonaAttachSkillRequest,
  PersonaAutomationSummary,
  PersonaCreate,
  PersonaListItem,
  PersonalSkillCreate,
  PersonalSkillUpdate,
  PersonaPatch,
  PersonaResponse,
  PersonaServerItem,
  PersonaServerSetRequest,
  PersonaSkillSummary,
  PlatformActivity,
  PromptHistoryOut,
  PromptImprovementOut,
  PromptImprovementRequest,
  ProviderAssignment,
  ProviderCreate,
  ProviderDeleteBlockers,
  ProviderKind,
  ProviderKindInfo,
  ProviderPatch,
  ProviderResponse,
  ProviderRotateKey,
  ProviderTestResult,
  PushConfigOut,
  PushSettingsOut,
  PushSettingsPatch,
  PushSubscribeRequest,
  RefreshSpecDiff,
  SandboxRunnerCreate,
  SandboxRunnerPatch,
  SandboxRunnerResponse,
  SandboxRunnersResponse,
  SchedulePreviewRequest,
  SchedulePreviewResponse,
  SecretValueOut,
  SecurityProfileCreate,
  SecurityProfileListItem,
  SecurityProfileResponse,
  SecurityProfileUpdate,
  ServiceBuildResponse,
  ServiceBuildSummary,
  ServiceContainerStopResponse,
  ServiceContainerSummary,
  ServiceCreate,
  ServiceDaemonsResponse,
  ServiceDaemonsRestartResponse,
  ServicePatch,
  ServiceReadToolsResponse,
  ServiceResponse,
  ServiceRevisionResponse,
  ServiceRevisionSummary,
  ServiceSecretStatus,
  ServiceSecretsResponse,
  ServiceSessionEndResponse,
  ServiceSessionSummary,
  ServiceStorageDeleteResponse,
  ServiceToolSettingBody,
  ServiceToolSettingResponse,
  ServiceTryLive,
  ServiceTryRequest,
  ServiceTryResponse,
  SettingSecretStatus,
  SettingsPatch,
  SettingsResponse,
  SetupLinkResult,
  SingleOpDiscoverRequest,
  SkillCreate,
  SkillDescriptionDraft,
  SkillUpdate,
  SourceDefinitionsResponse,
  StatsQuery,
  StatsResult,
  StepToolApprovalsIn,
  StepToolAsksOut,
  SystemConfigPatch,
  SystemConfigResponse,
  TeachableServer,
  TenantConfigAdminResponse,
  TenantConfigPatch,
  TenantConfigResponse,
  ToolAskGrantOut,
  ToolAskModeIn,
  ToolAskModeOut,
  ToolOut,
  TraceEventResponse,
  UploadedAttachment,
  UserAdminResponse,
  UserChangeRoleRequest,
  UserCreateRequest,
  UserCreateResult,
  UserDebugRequest,
  UserListResponse,
  UserPersonaConnection,
  UserProfileWarning,
  UserUsageVisibilityRequest,
  VersionInfo,
  WrapperCreate,
  WrapperDiscoverRequest,
  WrapperDiscoverResult,
  WrapperPatch,
  WrapperResponse,
  WrapperTestRunResponse,
} from "@collhive/types";

import { connectAdminAgent } from "./agent-ws";
import { connectChat } from "./chat";
import { filenameFromDisposition, makeHttp } from "./http";
import type {
  AdminAgentConnection,
  AdminAgentConnectionHandlers,
  ChatConnection,
  ChatHandlers,
  ClientConfig,
} from "./types";
import { ApiError, AutomationGraphValidationError } from "./types";

export type { OAuthConsentOutcome, OAuthPopupOptions, OAuthPopupResult } from "./oauth-consent";
export {
  claimHandleFromUrl,
  finishOAuthConsent,
  OAUTH_CALLBACK_MESSAGE_TYPE,
  OAUTH_CLAIM_PARAM,
  oauthCallbackOrigin,
  oauthServerIdFromAuthorizeUrl,
  openOAuthPopupAndAwaitHandle,
  readOAuthCallbackMessage,
} from "./oauth-consent";
export type {
  AdminAgentConnection,
  AdminAgentConnectionHandlers,
  AdminAgentFileFrame,
  AgentStreamHandlers,
  AgentTraceEvent,
  ChatConnection,
  ChatHandlers,
  ChatSendOptions,
  ClientConfig,
  Transport,
} from "./types";
export { ApiError, AutomationGraphValidationError } from "./types";
export type { ProviderAssignment, ProviderDeleteBlockers, ProviderKind, ProviderKindInfo };

/** A 422 whose body is a `GraphValidationIssue[]` (graph save, and a blueprint's publish) re-thrown as
 * the typed `AutomationGraphValidationError`; anything else unchanged. */
async function withGraphIssues<T>(call: () => Promise<T>): Promise<T> {
  try {
    return await call();
  } catch (e) {
    if (e instanceof ApiError && e.status === 422 && Array.isArray(e.detail)) {
      throw new AutomationGraphValidationError(e.detail);
    }
    throw e;
  }
}

/** A helper file's path for a URL: `/` stays a separator, each segment is encoded. */
function helperPath(path: string): string {
  return path.split("/").map(encodeURIComponent).join("/");
}

export function createClient(config: ClientConfig) {
  const http = makeHttp(config);

  return {
    // -------------------------------------------------------------------------
    // Public — no auth required
    // -------------------------------------------------------------------------

    getTenantConfig: (): Promise<TenantConfigResponse> =>
      http("GET", "/api/tenant/config", { noAuth: true }),

    getHealth: (): Promise<HealthResponse> => http("GET", "/api/health", { noAuth: true }),

    // -------------------------------------------------------------------------
    // Authenticated employee routes
    // -------------------------------------------------------------------------

    getMe: (): Promise<MeResponse> => http("GET", "/api/me"),

    getWebMe: (): Promise<MeResponse> => http("GET", "/api/auth/web/me"),

    // Revokes the caller's native bearer session server-side. Never call this with the dev-bypass literal token
    // ("dev") — it isn't a real session id and the backend 401s.
    nativeLogout: (): Promise<NativeLogoutResponse> => http("POST", "/api/auth/native/logout"),

    // -------------------------------------------------------------------------
    // Self-service tokens (OAuth integrations)
    // -------------------------------------------------------------------------

    listMyTokens: (): Promise<MeTokenOut[]> => http("GET", "/api/me/tokens"),

    disconnectMyToken: (serverId: string): Promise<void> =>
      http("DELETE", `/api/me/tokens/${serverId}`),

    // -------------------------------------------------------------------------
    // "Tools I'm not asked about": the caller's own
    // "Approve and don't ask again" grants.
    // -------------------------------------------------------------------------

    listMyToolAskGrants: (): Promise<ToolAskGrantOut[]> => http("GET", "/api/me/tool-ask-grants"),

    revokeMyToolAskGrant: (grantId: string): Promise<void> =>
      http("DELETE", `/api/me/tool-ask-grants/${encodeURIComponent(grantId)}`),

    revokeAllMyToolAskGrants: (): Promise<void> => http("DELETE", "/api/me/tool-ask-grants"),

    // Per-user static credential — stores/replaces the
    // caller's own credential for a `credential_scope=per_user` MCP
    // server. Body-only, never the URL.
    setMyCredential: (serverId: string, credential: string): Promise<void> =>
      http("PUT", `/api/me/tokens/${serverId}`, { body: { credential } }),

    // -------------------------------------------------------------------------
    // Conversations
    // -------------------------------------------------------------------------

    listConversations: (params?: {
      limit?: number;
      before?: string;
    }): Promise<ConversationSummary[]> => http("GET", "/api/conversations", { query: params }),

    getConversation: (id: string): Promise<ConversationDetail> =>
      http("GET", `/api/conversations/${id}`),

    deleteConversation: (id: string): Promise<void> => http("DELETE", `/api/conversations/${id}`),

    // The conversation's rolling summary text, for "Show summary".
    // 404 when it has none.
    getConversationSummary: (id: string): Promise<ConversationSummaryTextOut> =>
      http("GET", `/api/conversations/${id}/summary`),

    // The conversation's total tokens and estimated cost, by model.
    // 403 for a user who may be shown no usage; no cost field for "tokens only".
    getConversationUsage: (id: string): Promise<ConversationUsageOut> =>
      http("GET", `/api/conversations/${id}/usage`),

    // The owner has seen the conversation's latest reply:
    // clears its sidebar dot on every device. The socket's `conversation_seen`
    // frame does the same; this is for a client whose socket is down.
    markConversationSeen: (id: string): Promise<void> =>
      http("POST", `/api/conversations/${id}/seen`),

    // The composer's saved draft (part 2): one per conversation;
    // saving replaces it, deleting a missing one is fine.
    saveConversationDraft: (id: string, text: string): Promise<ConversationDraftOut> =>
      http("PUT", `/api/conversations/${id}/draft`, { body: { text } }),

    deleteConversationDraft: (id: string): Promise<void> =>
      http("DELETE", `/api/conversations/${id}/draft`),

    // The reveal box under an answer: the value of one secret (owner only;
    // 404 once it was dismissed or passed its 24 hours), and dismissing it for good.
    revealMessageSecret: (
      conversationId: string,
      messageId: string,
      secretId: string
    ): Promise<SecretValueOut> =>
      http("GET", `/api/conversations/${conversationId}/messages/${messageId}/secrets/${secretId}`),

    dismissMessageSecret: (
      conversationId: string,
      messageId: string,
      secretId: string
    ): Promise<void> =>
      http(
        "DELETE",
        `/api/conversations/${conversationId}/messages/${messageId}/secrets/${secretId}`
      ),

    /** The x on the save-as chip - clears the answer's stored suggestion. */
    dismissSaveAsSuggestion: (conversationId: string, messageId: string): Promise<void> =>
      http("PATCH", `/api/conversations/${conversationId}/messages/${messageId}`, {
        body: { dismiss_save_as_suggestion: true },
      }),

    patchConversation: (id: string, body: ConversationPatch): Promise<ConversationSummary> =>
      http("PATCH", `/api/conversations/${id}`, { body }),

    deleteAllConversations: (): Promise<DeleteAllResult> => http("DELETE", "/api/conversations"),

    // The composer's prompt history: the caller's own sent prompts
    // that ran under any of `personaIds`, newest first, filtered by `q`.
    getPromptHistory: (params: {
      personaIds: string[];
      q?: string;
      limit?: number;
    }): Promise<PromptHistoryOut> =>
      http("GET", "/api/conversations/prompt-history", {
        query: { persona_ids: params.personaIds, q: params.q, limit: params.limit },
      }),

    // The sidebar's persona-partitioned conversation view.
    listConversationGroups: (params?: { limit?: number }): Promise<ConversationGroup[]> =>
      http("GET", "/api/conversations/groups", { query: params }),

    getConversationGroupPage: (
      key: string,
      params?: { cursor?: string | null; limit?: number }
    ): Promise<ConversationGroupPage> =>
      http("GET", `/api/conversations/groups/${encodeURIComponent(key)}`, {
        query: { cursor: params?.cursor ?? undefined, limit: params?.limit },
      }),

    // Deletes every conversation in the group except pinned ones and
    // automation run logs.
    // `expectedCount` is what the confirm showed: 409 (nothing deleted) when
    // the group now holds a different number to delete.
    deleteConversationGroup: (key: string, expectedCount?: number): Promise<DeleteGroupResult> =>
      http("DELETE", `/api/conversations/groups/${encodeURIComponent(key)}`, {
        query: { expected_count: expectedCount },
      }),

    // One attachment of a conversation, decrypted: an
    // upload of the caller's own, or a file an execution environment
    // delivered with a reply. Owner only (404 otherwise). The server serves
    // a raster image inline and everything else as a download, with
    // `nosniff` and a sandboxing CSP; the client gets the bytes, the type
    // the server sent and the name from `Content-Disposition` (its
    // `filename*`, else its `filename`).
    downloadAttachment: async (
      conversationId: string,
      attachmentId: string
    ): Promise<{ blob: Blob; contentType: string; filename: string | null; inline: boolean }> => {
      const res = await http.raw(
        "GET",
        `/api/conversations/${conversationId}/attachments/${attachmentId}`
      );
      const disposition = res.headers.get("Content-Disposition") ?? "";
      return {
        blob: await res.blob(),
        contentType: res.headers.get("Content-Type") ?? "application/octet-stream",
        filename: filenameFromDisposition(disposition),
        inline: disposition.trimStart().toLowerCase().startsWith("inline"),
      };
    },

    // The live view of a running tool call: the handle from its `tool_live`
    // frame goes in the body (never the URL), the answer is a
    // `multipart/x-mixed-replace` stream the caller reads until the call ends.
    // Throws `ApiError` 404 (not valid, not yours, or no longer running) or 429
    // (all the viewers are taken). `signal` ends the stream.
    openLiveView: (handle: string, signal?: AbortSignal): Promise<Response> =>
      http.raw("POST", "/api/live-view/stream", { body: { handle }, signal }),

    // A platform that downloaded a file itself (`attachmentDownloadRequest`)
    // reports a 401 here, so it goes through `onUnauthorized` like every
    // other request that sent credentials.
    notifyUnauthorized: (): void => config.onUnauthorized?.(),

    // What a platform needs to fetch one attachment ITSELF, to stream it to
    // disk instead of buffering it in JS (mobile's `FileSystem.downloadAsync`):
    // the route's URL and the auth headers `downloadAttachment` would send.
    attachmentDownloadRequest: async (
      conversationId: string,
      attachmentId: string
    ): Promise<{ url: string; headers: Record<string, string> }> => {
      await config.waitForAuth?.();
      const headers: Record<string, string> = {};
      const token = config.getToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      else {
        const csrf = config.getCsrfToken?.();
        if (csrf) headers["X-CollHive-Csrf"] = csrf;
      }
      if (config.appVersion) headers["X-CollHive-App-Version"] = config.appVersion;
      return {
        url: `${config.baseUrl.replace(/\/$/, "")}/api/conversations/${conversationId}/attachments/${attachmentId}`,
        headers,
      };
    },

    // Send ONE file to a conversation as the raw request
    // body: the server stores it as a pending upload and answers its id,
    // which the next chat frame names in `attachment_ids`. Use it for a file
    // no model reads (a drawing for an execution environment, up to 32 MiB);
    // the WebSocket frame keeps its default size. With no `conversationId`
    // (the first turn) pass the personas the first frame will select, so the
    // server can check the persona has an environment. 400 when the
    // conversation has no such persona, 413 over the type's size limit.
    uploadAttachment: (
      conversationId: string | null,
      file: Blob,
      options: {
        mediaType?: string;
        filename?: string;
        personaIds?: string[];
        signal?: AbortSignal;
      } = {}
    ): Promise<UploadedAttachment> =>
      http(
        "POST",
        conversationId
          ? `/api/conversations/${conversationId}/attachments`
          : "/api/conversations/attachments",
        {
          rawBody: file,
          signal: options.signal,
          query: options.personaIds?.length
            ? { persona_ids: options.personaIds.join(",") }
            : undefined,
          headers: {
            "Content-Type": options.mediaType || file.type || "application/octet-stream",
            ...(options.filename
              ? { "X-CollHive-Filename": encodeURIComponent(options.filename) }
              : {}),
          },
        }
      ),

    // Delete one of the caller's own PENDING uploads (a composer chip was
    // removed before its message was sent), freeing its place under the
    // per-user pending cap. 204; 404 for anything else (someone else's, one
    // already bound to a message, an unknown id) without saying which.
    deleteAttachment: (attachmentId: string): Promise<void> =>
      http("DELETE", `/api/conversations/attachments/${attachmentId}`),

    // Give a conversation with no reachable persona a new selection
    // — 409 while a selected persona is still usable, 422 for
    // a persona outside the caller's connected, enabled set.
    repickConversationPersonas: (
      id: string,
      personaIds: string[]
    ): Promise<ConversationPersonasResult> =>
      http("PUT", `/api/conversations/${id}/personas`, { body: { persona_ids: personaIds } }),

    // Copy one automation run's messages into a new, ordinary conversation
    // the caller owns. Returns enough to navigate there.
    branchFromRun: (body: BranchFromRunRequest): Promise<BranchFromRunResult> =>
      http("POST", "/api/conversations/branch-from-run", { body }),

    // Fork a conversation at one of its answers: a new conversation with every
    // message up to and including `messageId`, the same persona selection and
    // copies of the attachments. A refusal is a 409 whose `detail.code` is
    // `not_an_answer`, `answer_failed` or `answer_not_finished`.
    branchFromAnswer: (conversationId: string, messageId: string): Promise<BranchFromRunResult> =>
      http("POST", `/api/conversations/${conversationId}/branch`, {
        body: { message_id: messageId },
      }),

    // The Answer check of one answer: a second model reviews it, which takes a while
    // (the call returns the stored result). A refusal is a 409 whose `detail.code` is
    // `check_not_available`, `check_already_done`, `check_running` or `check_no_model`; a
    // review the model could not give is a 502 (`check_failed`) and stores nothing.
    checkAnswer: (conversationId: string, messageId: string): Promise<AnswerCheckOut> =>
      http("POST", `/api/conversations/${conversationId}/messages/${messageId}/answer-check`),

    // Improve my prompt: one model call that rewrites the draft in the composer, with the reasons.
    // Nothing is stored. 200 with `blocked` when the chat policy refuses the draft; a refusal is a
    // 409 whose `detail.code` is `prompt_improvement_off`, `improvement_running`,
    // `prompt_too_long` or `skill_not_invocable`; a model that gave nothing usable is a 502
    // (`prompt_improvement_failed`).
    improvePrompt: (body: PromptImprovementRequest): Promise<PromptImprovementOut> =>
      http("POST", "/api/prompt-improvement", { body }),

    // Phone and desktop notifications. A device is addressed by the SHA-256 (hex) of its push
    // endpoint, never by the endpoint. 404 for a device that is not the caller's; removing one is
    // idempotent (204).
    getPushConfig: (): Promise<PushConfigOut> => http("GET", "/api/push/config"),

    subscribePush: (body: PushSubscribeRequest): Promise<PushSettingsOut> =>
      http("POST", "/api/push/subscriptions", { body }),

    getPushSettings: (endpointHash: string): Promise<PushSettingsOut> =>
      http("GET", `/api/push/subscriptions/${encodeURIComponent(endpointHash)}`),

    updatePushSettings: (endpointHash: string, body: PushSettingsPatch): Promise<PushSettingsOut> =>
      http("PATCH", `/api/push/subscriptions/${encodeURIComponent(endpointHash)}`, { body }),

    deletePushSubscription: (endpointHash: string): Promise<void> =>
      http("DELETE", `/api/push/subscriptions/${encodeURIComponent(endpointHash)}`),

    // One answer's Answer check state (null when it offers none).
    readAnswerCheck: (conversationId: string, messageId: string): Promise<AnswerCheckOut | null> =>
      http("GET", `/api/conversations/${conversationId}/messages/${messageId}/answer-check`),

    listSkills: (params?: { limit?: number }): Promise<BackendApiEmployeeSkillResponse[]> =>
      http("GET", "/api/skills", { query: params }),

    // Personas the caller may select for conversation routing.
    listPersonas: (): Promise<EmployeePersona[]> => http("GET", "/api/personas"),

    // The persona track record — the
    // caller's own recent conversations with this persona and recent runs
    // of the caller's own instances of blueprints attached to it. Backs
    // the "Recent runs" list on the expanded Workforce persona card.
    getPersonaHistory: (
      personaId: string,
      params?: { limit?: number }
    ): Promise<EmployeePersonaHistory> =>
      http("GET", `/api/personas/${personaId}/history`, { query: params }),

    // Personal skills — "Teach a skill".
    // Owner-only CRUD over the caller's OWN personal skills; see
    // backend/api/employee.py for the accessibility rules each of these
    // reflects (403 naming the persona; 422 naming the offending tool; 404
    // for anyone but the owner on patch/delete).
    listTeachableServers: (personaId: string): Promise<TeachableServer[]> =>
      http("GET", "/api/skills/teachable-tools", { query: { persona_id: personaId } }),

    createPersonalSkill: (body: PersonalSkillCreate): Promise<BackendApiEmployeeSkillResponse> =>
      http("POST", "/api/skills", { body }),

    updatePersonalSkill: (
      skillId: string,
      body: PersonalSkillUpdate
    ): Promise<BackendApiEmployeeSkillResponse> =>
      http("PATCH", `/api/skills/${skillId}`, { body }),

    deletePersonalSkill: (skillId: string): Promise<void> =>
      http("DELETE", `/api/skills/${skillId}`),

    // -------------------------------------------------------------------------
    // Chat WebSocket
    // -------------------------------------------------------------------------

    connectChat: (handlers: ChatHandlers): ChatConnection => connectChat(config, handlers),

    // -------------------------------------------------------------------------
    // Admin
    // -------------------------------------------------------------------------

    admin: {
      // Skills
      listSkills: (params?: {
        persona_id?: string | null;
      }): Promise<BackendSchemasSkillsSkillResponse[]> =>
        http("GET", "/api/admin/skills", { query: params }),

      createSkill: (body: SkillCreate): Promise<BackendSchemasSkillsSkillResponse> =>
        http("POST", "/api/admin/skills", { body }),

      getSkill: (skillId: string): Promise<BackendSchemasSkillsSkillResponse> =>
        http("GET", `/api/admin/skills/${skillId}`),

      patchSkill: (
        skillId: string,
        body: SkillUpdate
      ): Promise<BackendSchemasSkillsSkillResponse> =>
        http("PATCH", `/api/admin/skills/${skillId}`, { body }),

      deleteSkill: (skillId: string): Promise<void> =>
        http("DELETE", `/api/admin/skills/${skillId}`),

      draftSkillDescription: (body: DraftDescriptionRequest): Promise<SkillDescriptionDraft> =>
        http("POST", "/api/admin/skills/draft-description", { body }),

      bulkCreateSkills: (body: BulkSkillCreate): Promise<BulkSkillResult> =>
        http("POST", "/api/admin/skills/bulk", { body }),

      // Personas
      listPersonas: (): Promise<PersonaListItem[]> => http("GET", "/api/admin/personas"),

      getPersona: (personaId: string): Promise<PersonaResponse> =>
        http("GET", `/api/admin/personas/${personaId}`),

      createPersona: (body: PersonaCreate): Promise<PersonaResponse> =>
        http("POST", "/api/admin/personas", { body }),

      patchPersona: (personaId: string, body: PersonaPatch): Promise<PersonaResponse> =>
        http("PATCH", `/api/admin/personas/${personaId}`, { body }),

      deletePersona: (personaId: string): Promise<void> =>
        http("DELETE", `/api/admin/personas/${personaId}`),

      attachSkillToPersona: (
        personaId: string,
        body: PersonaAttachSkillRequest
      ): Promise<PersonaSkillSummary> =>
        http("POST", `/api/admin/personas/${personaId}/skills`, { body }),

      detachSkillFromPersona: (personaId: string, skillId: string): Promise<void> =>
        http("DELETE", `/api/admin/personas/${personaId}/skills/${skillId}`),

      listAttachableSkills: (personaId: string): Promise<PersonaAttachableSkill[]> =>
        http("GET", `/api/admin/personas/${personaId}/attachable-skills`),

      // Attached MCP servers. `tool_names`
      // null = every tool, following the server's manifest.
      listPersonaServers: (personaId: string): Promise<PersonaServerItem[]> =>
        http("GET", `/api/admin/personas/${personaId}/servers`),

      listAttachableServers: (personaId: string): Promise<PersonaAttachableServer[]> =>
        http("GET", `/api/admin/personas/${personaId}/attachable-servers`),

      setPersonaServer: (
        personaId: string,
        serverId: string,
        body: PersonaServerSetRequest
      ): Promise<PersonaServerItem> =>
        http("PUT", `/api/admin/personas/${personaId}/servers/${serverId}`, { body }),

      detachPersonaServer: (personaId: string, serverId: string): Promise<void> =>
        http("DELETE", `/api/admin/personas/${personaId}/servers/${serverId}`),

      // Automation blueprint attachment
      attachAutomationToPersona: (
        personaId: string,
        blueprintId: string
      ): Promise<PersonaAutomationSummary> =>
        http("POST", `/api/admin/personas/${personaId}/automations/${blueprintId}`),

      detachAutomationFromPersona: (personaId: string, blueprintId: string): Promise<void> =>
        http("DELETE", `/api/admin/personas/${personaId}/automations/${blueprintId}`),

      // MCP servers
      listMcpServers: (): Promise<McpServerResponse[]> =>
        http("GET", "/api/admin/tools/mcp-servers"),

      createMcpServer: (body: McpServerCreate): Promise<McpServerResponse> =>
        http("POST", "/api/admin/tools/mcp-servers", { body }),

      getMcpServer: (serverId: string): Promise<McpServerResponse> =>
        http("GET", `/api/admin/tools/mcp-servers/${serverId}`),

      patchMcpServer: (serverId: string, body: McpServerPatch): Promise<McpServerResponse> =>
        http("PATCH", `/api/admin/tools/mcp-servers/${serverId}`, { body }),

      deleteMcpServer: (serverId: string): Promise<void> =>
        http("DELETE", `/api/admin/tools/mcp-servers/${serverId}`),

      enableMcpServer: (serverId: string): Promise<McpServerResponse> =>
        http("POST", `/api/admin/tools/mcp-servers/${serverId}/enable`),

      disableMcpServer: (serverId: string): Promise<McpServerResponse> =>
        http("POST", `/api/admin/tools/mcp-servers/${serverId}/disable`),

      refreshManifest: (serverId: string): Promise<ManifestRefreshResult> =>
        http("POST", `/api/admin/tools/mcp-servers/${serverId}/refresh`),

      testMcpServer: (serverId: string): Promise<McpTestResult> =>
        http("POST", `/api/admin/tools/mcp-servers/${serverId}/test`),

      // Start the calling admin's OWN OAuth consent for an OAuth
      // server — the authorize URL to open in a popup (the same consent flow
      // and callback the chat's `needs_consent` uses).
      connectMyMcpAccount: (serverId: string): Promise<McpOAuthConnectStart> =>
        http("POST", `/api/admin/tools/mcp-servers/${serverId}/connect-my-account`),

      // Re-run OAuth discovery for an OAuth server. Updates only
      // the values discovery (or dynamic client registration) supplied and
      // returns what changed; 422 when the authorization server changed under
      // a typed client (re-enter it), 502 when discovery fails.
      rediscoverMcpServerOAuth: (serverId: string): Promise<OAuthRediscoverResult> =>
        http("POST", `/api/admin/tools/mcp-servers/${serverId}/rediscover-oauth`),

      listMcpServerTools: (serverId: string): Promise<ToolOut[]> =>
        http("GET", `/api/admin/tools/mcp-servers/${serverId}/tools`),

      // Set one tool's own "Ask before running" (default | ask |
      // dont_ask) - any kind of server. 404 for a tool the server does not list now.
      setToolAskMode: (
        serverId: string,
        toolName: string,
        mode: ToolAskModeIn["mode"]
      ): Promise<ToolAskModeOut> =>
        http(
          "PUT",
          `/api/admin/tools/mcp-servers/${serverId}/tools/${encodeURIComponent(toolName)}/ask`,
          { body: { mode } }
        ),

      // The manifest as stored plus its refresh time — native:
      // the cached manifest; wrapper: synthesised from its operations; local:
      // the declared manifest. `manifest` is null when there is none.
      getMcpServerManifest: (serverId: string): Promise<McpServerManifest> =>
        http("GET", `/api/admin/tools/mcp-servers/${serverId}/manifest`),

      // Local MCP servers
      listLocalMcpServers: (): Promise<LocalMcpServerResponse[]> =>
        http("GET", "/api/admin/tools/local-mcp-servers"),

      createLocalMcpServer: (body: LocalMcpServerCreate): Promise<LocalMcpServerResponse> =>
        http("POST", "/api/admin/tools/local-mcp-servers", { body }),

      getLocalMcpServer: (localServerId: string): Promise<LocalMcpServerResponse> =>
        http("GET", `/api/admin/tools/local-mcp-servers/${localServerId}`),

      patchLocalMcpServer: (
        localServerId: string,
        body: LocalMcpServerPatch
      ): Promise<LocalMcpServerResponse> =>
        http("PATCH", `/api/admin/tools/local-mcp-servers/${localServerId}`, { body }),

      deleteLocalMcpServer: (localServerId: string): Promise<void> =>
        http("DELETE", `/api/admin/tools/local-mcp-servers/${localServerId}`),

      promoteLocalMcpServerDiscovered: (localServerId: string): Promise<LocalMcpServerResponse> =>
        http("POST", `/api/admin/tools/local-mcp-servers/${localServerId}/promote-discovered`),

      // Built-in tools: the code-defined tool library, one
      // server row (its id is `server_id`: enable/disable with the generic
      // MCP-server routes, attach through the persona routes). Settings are
      // written whole; a value out of range is a 422 whose `detail` is text.
      getBuiltinTools: (): Promise<BuiltinToolsResponse> =>
        http("GET", "/api/admin/tools/built-in"),

      updateBuiltinToolSettings: (
        tool: string,
        settings: Record<string, unknown>
      ): Promise<BuiltinToolsResponse> =>
        http("PUT", `/api/admin/tools/built-in/${encodeURIComponent(tool)}/settings`, {
          body: { settings },
        }),

      // Execution environments. The id is the
      // environment's `mcp_servers` id. PATCH's `tools` replaces the whole
      // declared-tool list; a refused definition is a 422 whose `detail` is
      // the structured `ExecutionEnvironmentRefusal {code, field, message}`.
      listExecutionEnvironments: (): Promise<ExecutionEnvironmentResponse[]> =>
        http("GET", "/api/admin/tools/environments"),

      createExecutionEnvironment: (
        body: ExecutionEnvironmentCreate
      ): Promise<ExecutionEnvironmentResponse> =>
        http("POST", "/api/admin/tools/environments", { body }),

      getExecutionEnvironment: (environmentId: string): Promise<ExecutionEnvironmentResponse> =>
        http("GET", `/api/admin/tools/environments/${environmentId}`),

      patchExecutionEnvironment: (
        environmentId: string,
        body: ExecutionEnvironmentPatch
      ): Promise<ExecutionEnvironmentResponse> =>
        http("PATCH", `/api/admin/tools/environments/${environmentId}`, { body }),

      deleteExecutionEnvironment: (environmentId: string): Promise<void> =>
        http("DELETE", `/api/admin/tools/environments/${environmentId}`),

      // Image builds and tests. POST answers 202 with
      // the active job — a new one, or the one already queued or running,
      // so a second click never queues a duplicate. The lists are newest
      // first; a single build carries its `log_tail`, a single test its
      // per-check `results`.
      buildExecutionEnvironment: (environmentId: string): Promise<EnvironmentBuildResponse> =>
        http("POST", `/api/admin/tools/environments/${environmentId}/build`),

      listExecutionEnvironmentBuilds: (environmentId: string): Promise<EnvironmentBuildSummary[]> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/builds`),

      getExecutionEnvironmentBuild: (
        environmentId: string,
        buildId: string
      ): Promise<EnvironmentBuildResponse> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/builds/${buildId}`),

      // The hosts a workspace's site list refused, newest first (the "Blocked sites" card).
      getEnvironmentBlockedSites: (environmentId: string): Promise<BlockedSitesResponse> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/blocked-sites`),

      testExecutionEnvironment: (environmentId: string): Promise<EnvironmentTestResponse> =>
        http("POST", `/api/admin/tools/environments/${environmentId}/test`),

      listExecutionEnvironmentTests: (environmentId: string): Promise<EnvironmentTestSummary[]> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/tests`),

      getExecutionEnvironmentTest: (
        environmentId: string,
        testId: string
      ): Promise<EnvironmentTestResponse> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/tests/${testId}`),

      // Running sandboxes: the live sessions, optionally one
      // environment's (no conversation content), and Stop. Stopping a session
      // that already ended is a 200 with `stopped: false`; an unknown id is 404.
      listEnvironmentSessions: (params?: {
        environment_id?: string;
      }): Promise<EnvironmentSessionSummary[]> =>
        http("GET", "/api/admin/tools/environments/sessions", { query: params }),

      // The sandbox View page and "Recently ended": one sandbox,
      // live or ended (404 when unknown), and the sandboxes that ended in the
      // last 7 days, newest first, offset-paged.
      getEnvironmentSession: (sessionId: string): Promise<EnvironmentSessionDetail> =>
        http("GET", `/api/admin/tools/environments/sessions/${sessionId}`),

      listEndedEnvironmentSessions: (params?: {
        limit?: number;
        offset?: number;
      }): Promise<EnvironmentEndedSessionPage> =>
        http("GET", "/api/admin/tools/environments/sessions/ended", { query: params }),

      stopEnvironmentSession: (sessionId: string): Promise<EnvironmentSessionStopResponse> =>
        http("POST", `/api/admin/tools/environments/sessions/${sessionId}/stop`),

      // A running sandbox's background processes (daemons), read from its runner now.
      getEnvironmentSessionDaemons: (sessionId: string): Promise<EnvironmentSessionDaemonList> =>
        http("GET", `/api/admin/tools/environments/sessions/${sessionId}/daemons`),

      // Restart them: the sandbox, its /work and the commands running stay.
      restartEnvironmentSessionDaemons: (
        sessionId: string
      ): Promise<EnvironmentSessionDaemonsRestarted> =>
        http("POST", `/api/admin/tools/environments/sessions/${sessionId}/daemons/restart`),

      // The helper library: every user's saved helpers of an
      // environment (no code), one with its code, and delete (204; 404 when
      // the helper is not that environment's).
      listEnvironmentHelpers: (environmentId: string): Promise<EnvironmentHelperSummary[]> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/helpers`),

      getEnvironmentHelper: (
        environmentId: string,
        helperId: string
      ): Promise<EnvironmentHelperDetail> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/helpers/${helperId}`),

      deleteEnvironmentHelper: (environmentId: string, helperId: string): Promise<void> =>
        http("DELETE", `/api/admin/tools/environments/${environmentId}/helpers/${helperId}`),

      // Helper files: the text files a workspace (baked into its image) or a service draft (written
      // beside its entry file) carries. The path is `/`-separated and goes in the URL as is (each
      // segment encoded); a write creates or replaces the file and `rename_to` moves it.
      listEnvironmentHelperFiles: (environmentId: string): Promise<HelperFilesResponse> =>
        http("GET", `/api/admin/tools/environments/${environmentId}/helper-files`),

      readEnvironmentHelperFile: (environmentId: string, path: string): Promise<HelperFileRead> =>
        http(
          "GET",
          `/api/admin/tools/environments/${environmentId}/helper-files/${helperPath(path)}`
        ),

      createEnvironmentHelperFile: (
        environmentId: string,
        body: HelperFileCreate
      ): Promise<HelperFilesResponse> =>
        http("POST", `/api/admin/tools/environments/${environmentId}/helper-files`, { body }),

      writeEnvironmentHelperFile: (
        environmentId: string,
        path: string,
        body: HelperFileWrite
      ): Promise<HelperFilesResponse> =>
        http(
          "PUT",
          `/api/admin/tools/environments/${environmentId}/helper-files/${helperPath(path)}`,
          {
            body,
          }
        ),

      deleteEnvironmentHelperFile: (
        environmentId: string,
        path: string
      ): Promise<HelperFilesResponse> =>
        http(
          "DELETE",
          `/api/admin/tools/environments/${environmentId}/helper-files/${helperPath(path)}`
        ),

      listServiceHelperFiles: (serviceId: string): Promise<HelperFilesResponse> =>
        http("GET", `/api/admin/tools/services/${serviceId}/helper-files`),

      readServiceHelperFile: (serviceId: string, path: string): Promise<HelperFileRead> =>
        http("GET", `/api/admin/tools/services/${serviceId}/helper-files/${helperPath(path)}`),

      createServiceHelperFile: (
        serviceId: string,
        body: HelperFileCreate
      ): Promise<HelperFilesResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/helper-files`, { body }),

      writeServiceHelperFile: (
        serviceId: string,
        path: string,
        body: HelperFileWrite
      ): Promise<HelperFilesResponse> =>
        http("PUT", `/api/admin/tools/services/${serviceId}/helper-files/${helperPath(path)}`, {
          body,
        }),

      deleteServiceHelperFile: (serviceId: string, path: string): Promise<HelperFilesResponse> =>
        http("DELETE", `/api/admin/tools/services/${serviceId}/helper-files/${helperPath(path)}`),

      // Services: admin-written tool functions. A save of the
      // code or packages writes a new unpublished revision; publishing one
      // (also a rollback) is what employees then call. A refused definition
      // is a 422 whose `detail` is the structured `ServiceRefusal {code,
      // field, message}`. Secrets are write-only: a value is sent, never read.
      listServices: (): Promise<ServiceResponse[]> => http("GET", "/api/admin/tools/services"),

      getService: (serviceId: string): Promise<ServiceResponse> =>
        http("GET", `/api/admin/tools/services/${serviceId}`),

      createService: (body: ServiceCreate): Promise<ServiceResponse> =>
        http("POST", "/api/admin/tools/services", { body }),

      patchService: (serviceId: string, body: ServicePatch): Promise<ServiceResponse> =>
        http("PATCH", `/api/admin/tools/services/${serviceId}`, { body }),

      deleteService: (serviceId: string): Promise<void> =>
        http("DELETE", `/api/admin/tools/services/${serviceId}`),

      // Delete the service's stored data (its data folder): its warm containers stop first
      // and the next call starts with an empty folder. 409 when the runner cannot do it now.
      deleteServiceStorage: (serviceId: string): Promise<ServiceStorageDeleteResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/storage/delete`),

      buildService: (serviceId: string): Promise<ServiceBuildResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/build`),

      listServiceBuilds: (serviceId: string): Promise<ServiceBuildSummary[]> =>
        http("GET", `/api/admin/tools/services/${serviceId}/builds`),

      getServiceBuild: (serviceId: string, buildId: string): Promise<ServiceBuildResponse> =>
        http("GET", `/api/admin/tools/services/${serviceId}/builds/${buildId}`),

      listServiceRevisions: (serviceId: string): Promise<ServiceRevisionSummary[]> =>
        http("GET", `/api/admin/tools/services/${serviceId}/revisions`),

      getServiceRevision: (
        serviceId: string,
        revisionId: string
      ): Promise<ServiceRevisionResponse> =>
        http("GET", `/api/admin/tools/services/${serviceId}/revisions/${revisionId}`),

      // Runs tool extraction again on the current definition (202).
      requestServiceRevision: (serviceId: string): Promise<ServiceRevisionSummary> =>
        http("POST", `/api/admin/tools/services/${serviceId}/revisions`),

      publishServiceRevision: (serviceId: string, revisionId: string): Promise<ServiceResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/revisions/${revisionId}/publish`),

      listServiceSecrets: (serviceId: string): Promise<ServiceSecretsResponse> =>
        http("GET", `/api/admin/tools/services/${serviceId}/secrets`),

      setServiceSecret: (
        serviceId: string,
        name: string,
        value: string
      ): Promise<ServiceSecretStatus> =>
        http("PUT", `/api/admin/tools/services/${serviceId}/secrets/${encodeURIComponent(name)}`, {
          body: { value },
        }),

      clearServiceSecret: (serviceId: string, name: string): Promise<void> =>
        http(
          "DELETE",
          `/api/admin/tools/services/${serviceId}/secrets/${encodeURIComponent(name)}`
        ),

      // The settings a workspace ("environments") or a service ("services") declares: each
      // value and state. A secret is only ever "set" or not; its value is never returned.
      getDefinitionSettings: (
        kind: "environments" | "services",
        id: string
      ): Promise<SettingsResponse> => http("GET", `/api/admin/tools/${kind}/${id}/settings`),

      // Sets ordinary settings (a null value resets one to its default) and dismisses the
      // notices of an update's resets.
      patchDefinitionSettings: (
        kind: "environments" | "services",
        id: string,
        body: SettingsPatch
      ): Promise<SettingsResponse> =>
        http("PATCH", `/api/admin/tools/${kind}/${id}/settings`, { body }),

      setDefinitionSecret: (
        kind: "environments" | "services",
        id: string,
        name: string,
        value: string
      ): Promise<SettingSecretStatus> =>
        http("PUT", `/api/admin/tools/${kind}/${id}/settings/secrets/${encodeURIComponent(name)}`, {
          body: { value },
        }),

      clearDefinitionSecret: (
        kind: "environments" | "services",
        id: string,
        name: string
      ): Promise<void> =>
        http(
          "DELETE",
          `/api/admin/tools/${kind}/${id}/settings/secrets/${encodeURIComponent(name)}`
        ),

      // Try it's live view: mint the call id and access handle BEFORE the run (which
      // answers only when it ends); the run takes the id as `live_call_id` and the page
      // opens the view with `openLiveView(handle)` while it goes.
      tryServiceLive: (serviceId: string): Promise<ServiceTryLive> =>
        http("POST", `/api/admin/tools/services/${serviceId}/try/live`),

      // Try it: always 200; a failed call is an `outcome`, not an HTTP error.
      tryService: (serviceId: string, body: ServiceTryRequest): Promise<ServiceTryResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/try`, { body }),

      // A stdio MCP service's per-tool settings: live, not versioned. A tool
      // with no row is on, with the server's own classification; PUT sets the whole setting
      // (null overrides = the server's annotation) and the all-default setting removes the row.
      listServiceToolSettings: (serviceId: string): Promise<ServiceToolSettingResponse[]> =>
        http("GET", `/api/admin/tools/services/${serviceId}/tool-settings`),

      setServiceToolSetting: (
        serviceId: string,
        toolName: string,
        body: ServiceToolSettingBody
      ): Promise<ServiceToolSettingResponse> =>
        http(
          "PUT",
          `/api/admin/tools/services/${serviceId}/tool-settings/${encodeURIComponent(toolName)}`,
          { body }
        ),

      // "Read tools as me": lists a stdio MCP service's tools with the admin's own credential
      // and stores them as that version's. Always 200; the `outcome` says what happened.
      readServiceToolsAsMe: (
        serviceId: string,
        revisionId?: string
      ): Promise<ServiceReadToolsResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/read-tools`, {
          query: revisionId ? { revision_id: revisionId } : undefined,
        }),

      listServiceContainers: (serviceId?: string): Promise<ServiceContainerSummary[]> =>
        http("GET", "/api/admin/tools/services/containers", {
          query: serviceId ? { service_id: serviceId } : undefined,
        }),

      stopServiceContainer: (containerId: string): Promise<ServiceContainerStopResponse> =>
        http("POST", `/api/admin/tools/services/containers/${containerId}/stop`),

      // The kept-open processes of a per-user service: the employee, the
      // version, when each started and was last used - never a credential. Ending one waits
      // for the request it is running; `ended: false` when it had already ended.
      listServiceSessions: (serviceId: string): Promise<ServiceSessionSummary[]> =>
        http("GET", `/api/admin/tools/services/${serviceId}/sessions`),

      endServiceSession: (
        serviceId: string,
        sessionId: string
      ): Promise<ServiceSessionEndResponse> =>
        http("DELETE", `/api/admin/tools/services/${serviceId}/sessions/${sessionId}`),

      // The published version's daemons with their live state (state, restarts, last exit code,
      // the end of their output, scrubbed) and what CollHive gave up on; the draft's when they
      // differ. A runner that cannot be asked is a partial answer (`live_error`), not an error.
      getServiceDaemons: (serviceId: string): Promise<ServiceDaemonsResponse> =>
        http("GET", `/api/admin/tools/services/${serviceId}/daemons`),

      // Forgets what CollHive gave up on and ends the live containers (a call running in one is
      // lost): the next call starts a fresh one with every daemon.
      restartServiceDaemons: (serviceId: string): Promise<ServiceDaemonsRestartResponse> =>
        http("POST", `/api/admin/tools/services/${serviceId}/daemons/restart`),

      // Definitions: an importable workspace or service, a zip of
      // definition.yaml, a service's entry file and an optional README (a workspace
      // may be a bare definition.yaml). Preview writes nothing; import creates the
      // record disabled (a service also unpublished). A refusal is a 422 whose
      // `detail` is the structured `DefinitionRefusal {code, field, message}` (the
      // object survives on `ApiError.detail`); a taken display name is a 409 whose
      // `detail` is `{code: "display_name_taken", message}`.
      previewDefinition: (file: Blob): Promise<DefinitionPreviewResponse> => {
        const form = new FormData();
        form.append("file", file);
        return http("POST", "/api/admin/tools/definitions/preview", { rawBody: form });
      },

      // `runnerId`: the runner the record is created on; a size the
      // definition asks for is checked against its maximum. Omitted: the default runner.
      importDefinition: (
        file: Blob,
        displayName?: string,
        runnerId?: string
      ): Promise<DefinitionImportResponse> => {
        const form = new FormData();
        form.append("file", file);
        if (displayName) form.append("display_name", displayName);
        if (runnerId) form.append("runner_id", runnerId);
        return http("POST", "/api/admin/tools/definitions/import", { rawBody: form });
      },

      // Definition sources: an admin-configured https base URL serving
      // index.json and the definition files. The token is write-only (responses carry
      // `has_token`). Refusals are 422s with the structured `{code, field, message}` on
      // `ApiError.detail`; a taken name is a 409 `{code: "display_name_taken", message}`.
      listDefinitionSources: (): Promise<DefinitionSourceResponse[]> =>
        http("GET", "/api/admin/system/definition-sources"),

      createDefinitionSource: (body: DefinitionSourceCreate): Promise<DefinitionSourceResponse> =>
        http("POST", "/api/admin/system/definition-sources", { body }),

      updateDefinitionSource: (
        id: string,
        body: DefinitionSourcePatch
      ): Promise<DefinitionSourceResponse> =>
        http("PATCH", `/api/admin/system/definition-sources/${id}`, { body }),

      deleteDefinitionSource: (id: string): Promise<void> =>
        http("DELETE", `/api/admin/system/definition-sources/${id}`),

      setDefinitionSourceToken: (id: string, token: string): Promise<DefinitionSourceResponse> =>
        http("PUT", `/api/admin/system/definition-sources/${id}/token`, { body: { token } }),

      clearDefinitionSourceToken: (id: string): Promise<DefinitionSourceResponse> =>
        http("DELETE", `/api/admin/system/definition-sources/${id}/token`),

      // Fetches the source's index.json now; a failed fetch is `fetch_error` on the answer.
      refreshDefinitionSource: (id: string): Promise<DefinitionSourceResponse> =>
        http("POST", `/api/admin/system/definition-sources/${id}/refresh`),

      // Sandbox runners: the machines that run environments and services.
      // The token is write-only (responses carry `has_token`). A refusal is a 422 with
      // `{code, field, message}` on `ApiError.detail`; a conflict (taken name, runner in use,
      // the default) is a 409 whose `detail` is `{code, message, records, unreleased, can_force}`.
      listSandboxRunners: (): Promise<SandboxRunnersResponse> =>
        http("GET", "/api/admin/system/sandbox-runners"),

      createSandboxRunner: (body: SandboxRunnerCreate): Promise<SandboxRunnerResponse> =>
        http("POST", "/api/admin/system/sandbox-runners", { body }),

      updateSandboxRunner: (id: string, body: SandboxRunnerPatch): Promise<SandboxRunnerResponse> =>
        http("PATCH", `/api/admin/system/sandbox-runners/${id}`, { body }),

      // `force` ends the sandboxes still recorded on a runner that is gone for good.
      deleteSandboxRunner: (id: string, options?: { force?: boolean }): Promise<void> =>
        http("DELETE", `/api/admin/system/sandbox-runners/${id}`, {
          query: options?.force ? { force: true } : undefined,
        }),

      setSandboxRunnerToken: (id: string, token: string): Promise<SandboxRunnerResponse> =>
        http("PUT", `/api/admin/system/sandbox-runners/${id}/token`, { body: { token } }),

      clearSandboxRunnerToken: (id: string): Promise<SandboxRunnerResponse> =>
        http("DELETE", `/api/admin/system/sandbox-runners/${id}/token`),

      checkSandboxRunner: (id: string): Promise<SandboxRunnerResponse> =>
        http("POST", `/api/admin/system/sandbox-runners/${id}/check`),

      makeSandboxRunnerDefault: (id: string): Promise<SandboxRunnerResponse> =>
        http("POST", `/api/admin/system/sandbox-runners/${id}/default`),

      // What one source offered at its last fetch, enabled or not. Reads the cache:
      // it never contacts the source.
      getSourceDefinitions: (id: string): Promise<SourceDefinitionsResponse> =>
        http("GET", `/api/admin/system/definition-sources/${id}/definitions`),

      // The catalogue across the enabled sources. A source never fetched, or fetched more than
      // 15 minutes ago, is refreshed first; `refresh: true` refreshes every enabled source.
      getDefinitionCatalog: (params?: {
        kind?: "workspace" | "service";
        refresh?: boolean;
      }): Promise<CatalogResponse> =>
        http("GET", "/api/admin/tools/definitions/catalog", { query: params }),

      previewCatalogDefinition: (pick: CatalogPick): Promise<DefinitionPreviewResponse> =>
        http("POST", "/api/admin/tools/definitions/catalog/preview", { body: pick }),

      createFromCatalogDefinition: (use: CatalogUse): Promise<DefinitionImportResponse> =>
        http("POST", "/api/admin/tools/definitions/catalog/use", { body: use }),

      // Update from definition: preview writes nothing; a service update saves an unpublished
      // draft and lists the live settings it did not apply; those are applied one group at a
      // time. A workspace update is one PATCH.
      previewServiceUpdate: (id: string, version?: string): Promise<DefinitionUpdatePreview> =>
        http("GET", `/api/admin/tools/services/${id}/update-preview`, {
          query: version ? { version } : undefined,
        }),

      updateServiceFromDefinition: (
        id: string,
        version?: string
      ): Promise<DefinitionUpdateResponse> =>
        http("POST", `/api/admin/tools/services/${id}/update`, {
          body: version ? { version } : {},
        }),

      applyServiceUpdateSettings: (
        id: string,
        body: DefinitionSettingsRequest
      ): Promise<DefinitionSettingsResponse> =>
        http("POST", `/api/admin/tools/services/${id}/update/settings`, { body }),

      previewEnvironmentUpdate: (id: string, version?: string): Promise<DefinitionUpdatePreview> =>
        http("GET", `/api/admin/tools/environments/${id}/update-preview`, {
          query: version ? { version } : undefined,
        }),

      updateEnvironmentFromDefinition: (
        id: string,
        version?: string
      ): Promise<DefinitionUpdateResponse> =>
        http("POST", `/api/admin/tools/environments/${id}/update`, {
          body: version ? { version } : {},
        }),

      // The zip of an environment's / service's live settings; `filename` is the
      // server's `Content-Disposition` name.
      exportEnvironmentDefinition: async (
        environmentId: string,
        params?: { definition_id?: string; version?: string }
      ): Promise<{ blob: Blob; filename: string | null }> => {
        const res = await http.raw("GET", `/api/admin/tools/environments/${environmentId}/export`, {
          query: params,
        });
        return {
          blob: await res.blob(),
          filename: filenameFromDisposition(res.headers.get("Content-Disposition") ?? ""),
        };
      },

      exportServiceDefinition: async (
        serviceId: string,
        params?: { definition_id?: string; version?: string; revision_id?: string }
      ): Promise<{ blob: Blob; filename: string | null }> => {
        const res = await http.raw("GET", `/api/admin/tools/services/${serviceId}/export`, {
          query: params,
        });
        return {
          blob: await res.blob(),
          filename: filenameFromDisposition(res.headers.get("Content-Disposition") ?? ""),
        };
      },

      // Users
      listUsers: (params?: {
        search?: string;
        auth_source?: string;
        role?: "admin" | "user";
        active?: boolean;
        limit?: number;
        offset?: number;
        // Order the whole list by this month's tokens or cost.
        sort?: "name" | "month_tokens" | "month_cost";
        order?: "asc" | "desc";
      }): Promise<UserListResponse> => http("GET", "/api/admin/users", { query: params }),

      createUser: (body: UserCreateRequest): Promise<UserCreateResult> =>
        http("POST", "/api/admin/users", { body }),
      getUser: (userId: string): Promise<UserAdminResponse> =>
        http("GET", `/api/admin/users/${userId}`),

      resetUserCredential: (userId: string): Promise<SetupLinkResult> =>
        http("POST", `/api/admin/users/${userId}/reset-credential`),

      deactivateUser: (userId: string): Promise<UserAdminResponse> =>
        http("POST", `/api/admin/users/${userId}/deactivate`),

      reactivateUser: (userId: string): Promise<UserAdminResponse> =>
        http("POST", `/api/admin/users/${userId}/reactivate`),

      changeUserRole: (userId: string, body: UserChangeRoleRequest): Promise<UserAdminResponse> =>
        http("PATCH", `/api/admin/users/${userId}/role`, { body }),

      // The per-user debug grant.
      setUserDebug: (userId: string, body: UserDebugRequest): Promise<UserAdminResponse> =>
        http("PATCH", `/api/admin/users/${userId}/debug`, { body }),

      // How technical the user's answers read (null clears it).
      setUserDetailLevel: (userId: string, body: DetailLevelRequest): Promise<UserAdminResponse> =>
        http("PATCH", `/api/admin/users/${userId}/detail-level`, { body }),

      // What the user is shown of their answers' tokens and cost.
      setUserUsageVisibility: (
        userId: string,
        body: UserUsageVisibilityRequest
      ): Promise<UserAdminResponse> =>
        http("PATCH", `/api/admin/users/${userId}/usage-visibility`, { body }),

      deleteUser: (userId: string): Promise<void> => http("DELETE", `/api/admin/users/${userId}`),

      // A user's "approve and don't ask again" grants.
      listUserToolAskGrants: (userId: string): Promise<ToolAskGrantOut[]> =>
        http("GET", `/api/admin/users/${userId}/tool-ask-grants`),

      revokeUserToolAskGrant: (userId: string, grantId: string): Promise<void> =>
        http("DELETE", `/api/admin/users/${userId}/tool-ask-grants/${grantId}`),

      // User <-> persona connections
      listUserPersonas: (userId: string): Promise<UserPersonaConnection[]> =>
        http("GET", `/api/admin/users/${userId}/personas`),

      connectUserPersona: (userId: string, personaId: string): Promise<UserPersonaConnection> =>
        http("POST", `/api/admin/users/${userId}/personas/${personaId}`),

      disconnectUserPersona: (userId: string, personaId: string): Promise<void> =>
        http("DELETE", `/api/admin/users/${userId}/personas/${personaId}`),

      // Security profiles
      listSecurityProfiles: (): Promise<SecurityProfileListItem[]> =>
        http("GET", "/api/admin/security-profiles"),

      getSecurityProfile: (profileId: string): Promise<SecurityProfileResponse> =>
        http("GET", `/api/admin/security-profiles/${profileId}`),

      createSecurityProfile: (body: SecurityProfileCreate): Promise<SecurityProfileResponse> =>
        http("POST", "/api/admin/security-profiles", { body }),

      patchSecurityProfile: (
        profileId: string,
        body: SecurityProfileUpdate
      ): Promise<SecurityProfileResponse> =>
        http("PATCH", `/api/admin/security-profiles/${profileId}`, { body }),

      deleteSecurityProfile: (profileId: string): Promise<void> =>
        http("DELETE", `/api/admin/security-profiles/${profileId}`),

      setUserSecurityProfile: (
        userId: string,
        securityProfileId: string | null
      ): Promise<UserAdminResponse> =>
        http("PUT", `/api/admin/users/${userId}/security-profile`, {
          body: { security_profile_id: securityProfileId },
        }),

      listUserProfileWarnings: (userId: string): Promise<UserProfileWarning[]> =>
        http("GET", `/api/admin/users/${userId}/profile-warnings`),

      // Groups: a named set of users an admin assigns access to.
      listGroups: (): Promise<AdminGroupListItem[]> => http("GET", "/api/admin/groups"),

      getGroup: (groupId: string): Promise<AdminGroupResponse> =>
        http("GET", `/api/admin/groups/${groupId}`),

      createGroup: (body: AdminGroupCreateRequest): Promise<AdminGroupResponse> =>
        http("POST", "/api/admin/groups", { body }),

      renameGroup: (groupId: string, name: string): Promise<AdminGroupResponse> =>
        http("PATCH", `/api/admin/groups/${groupId}`, { body: { name } }),

      // What deleting would take away from the members (for the confirm); writes nothing.
      getGroupDeletePreview: (groupId: string): Promise<AdminGroupDeletePreview> =>
        http("GET", `/api/admin/groups/${groupId}/delete-preview`),

      deleteGroup: (groupId: string): Promise<AdminGroupDeletePreview> =>
        http("DELETE", `/api/admin/groups/${groupId}`),

      listGroupMemberCandidates: (
        groupId: string,
        params: { search?: string; limit?: number } = {}
      ): Promise<MemberCandidate[]> =>
        http("GET", `/api/admin/groups/${groupId}/member-candidates`, {
          query: { search: params.search, limit: params.limit },
        }),

      addGroupMembers: (groupId: string, userIds: string[]): Promise<AdminGroupMembersResult> =>
        http("POST", `/api/admin/groups/${groupId}/members`, { body: { user_ids: userIds } }),

      removeGroupMembers: (groupId: string, userIds: string[]): Promise<AdminGroupMembersResult> =>
        http("POST", `/api/admin/groups/${groupId}/members/remove`, {
          body: { user_ids: userIds },
        }),

      removeGroupMember: (groupId: string, userId: string): Promise<AdminGroupMembersResult> =>
        http("DELETE", `/api/admin/groups/${groupId}/members/${userId}`),

      addGroupPersonas: (
        groupId: string,
        personaIds: string[]
      ): Promise<AdminGroupPersonasResult> =>
        http("POST", `/api/admin/groups/${groupId}/personas`, {
          body: { persona_ids: personaIds },
        }),

      removeGroupPersonas: (
        groupId: string,
        personaIds: string[]
      ): Promise<AdminGroupPersonasResult> =>
        http("POST", `/api/admin/groups/${groupId}/personas/remove`, {
          body: { persona_ids: personaIds },
        }),

      removeGroupPersona: (groupId: string, personaId: string): Promise<AdminGroupPersonasResult> =>
        http("DELETE", `/api/admin/groups/${groupId}/personas/${personaId}`),

      setGroupSecurityProfile: (
        groupId: string,
        securityProfileId: string | null
      ): Promise<AdminGroupResponse> =>
        http("PUT", `/api/admin/groups/${groupId}/security-profile`, {
          body: { security_profile_id: securityProfileId },
        }),

      // Every group id exactly once, highest security-profile precedence first.
      reorderGroups: (groupIds: string[]): Promise<AdminGroupListItem[]> =>
        http("PUT", "/api/admin/groups/precedence", { body: { group_ids: groupIds } }),

      setGroupDebug: (groupId: string, debugEnabled: boolean): Promise<AdminGroupResponse> =>
        http("PATCH", `/api/admin/groups/${groupId}/debug`, {
          body: { debug_enabled: debugEnabled },
        }),

      setGroupUsageVisibility: (
        groupId: string,
        body: AdminGroupUsageVisibilityRequest
      ): Promise<AdminGroupResponse> =>
        http("PATCH", `/api/admin/groups/${groupId}/usage-visibility`, { body }),

      setGroupDetailLevel: (
        groupId: string,
        body: DetailLevelRequest
      ): Promise<AdminGroupResponse> =>
        http("PATCH", `/api/admin/groups/${groupId}/detail-level`, { body }),

      setGroupAdminFlag: (
        groupId: string,
        membersAreAdmins: boolean
      ): Promise<AdminGroupResponse> =>
        http("PATCH", `/api/admin/groups/${groupId}/admin-flag`, {
          body: { members_are_admins: membersAreAdmins },
        }),

      // Providers
      listProviders: (): Promise<ProviderResponse[]> => http("GET", "/api/admin/providers"),

      // Every provider kind: label, SDK default Base URL and
      // the Base URL / Org ID / discovery rules. Read-only.
      listProviderKinds: (): Promise<ProviderKindInfo[]> =>
        http("GET", "/api/admin/providers/kinds"),

      createProvider: (body: ProviderCreate): Promise<ProviderResponse> =>
        http("POST", "/api/admin/providers", { body }),

      getProvider: (providerId: string): Promise<ProviderResponse> =>
        http("GET", `/api/admin/providers/${providerId}`),

      patchProvider: (providerId: string, body: ProviderPatch): Promise<ProviderResponse> =>
        http("PATCH", `/api/admin/providers/${providerId}`, { body }),

      rotateProviderKey: (providerId: string, body: ProviderRotateKey): Promise<ProviderResponse> =>
        http("POST", `/api/admin/providers/${providerId}/rotate-key`, { body }),

      enableProvider: (providerId: string): Promise<ProviderResponse> =>
        http("POST", `/api/admin/providers/${providerId}/enable`),

      disableProvider: (providerId: string): Promise<ProviderResponse> =>
        http("POST", `/api/admin/providers/${providerId}/disable`),

      testProvider: (providerId: string): Promise<ProviderTestResult> =>
        http("POST", `/api/admin/providers/${providerId}/test`),

      deleteProvider: (providerId: string): Promise<void> =>
        http("DELETE", `/api/admin/providers/${providerId}`),

      discoverProviderModels: (
        providerId: string
      ): Promise<BackendLlmDiscoverySchemasDiscoveryResult> =>
        http("POST", `/api/admin/providers/${providerId}/discover-models`),

      // The limits one listed model reports (the Add-model pick;
      // for Ollama this makes the one /api/show call).
      discoverModelLimits: (
        providerId: string,
        modelIdentifier: string
      ): Promise<DiscoveredModel> =>
        http("POST", `/api/admin/providers/${providerId}/model-limits`, {
          body: { model_identifier: modelIdentifier },
        }),

      // What the provider reports for saved models vs what is
      // saved. `modelIds` omitted = every model of the provider. Writes nothing.
      previewModelRefresh: (
        providerId: string,
        modelIds?: string[]
      ): Promise<ModelRefreshPreview> =>
        http("POST", `/api/admin/providers/${providerId}/models/refresh-preview`, {
          body: { model_ids: modelIds ?? null },
        }),

      // Write the fields the admin ticked in the preview.
      applyModelRefresh: (
        providerId: string,
        models: ModelRefreshSelection[]
      ): Promise<ModelRefreshResult> =>
        http("POST", `/api/admin/providers/${providerId}/models/refresh`, { body: { models } }),

      // Models
      listModels: (providerId: string): Promise<ModelResponse[]> =>
        http("GET", `/api/admin/providers/${providerId}/models`),

      getModel: (providerId: string, modelId: string): Promise<ModelResponse> =>
        http("GET", `/api/admin/providers/${providerId}/models/${modelId}`),

      patchModel: (providerId: string, modelId: string, body: ModelPatch): Promise<ModelResponse> =>
        http("PATCH", `/api/admin/providers/${providerId}/models/${modelId}`, { body }),

      enableModel: (providerId: string, modelId: string): Promise<ModelResponse> =>
        http("POST", `/api/admin/providers/${providerId}/models/${modelId}/enable`),

      disableModel: (providerId: string, modelId: string): Promise<ModelResponse> =>
        http("POST", `/api/admin/providers/${providerId}/models/${modelId}/disable`),

      createModel: (providerId: string, body: ModelCreate): Promise<ModelResponse> =>
        http("POST", `/api/admin/providers/${providerId}/models`, { body }),

      deleteModel: (providerId: string, modelId: string): Promise<void> =>
        http("DELETE", `/api/admin/providers/${providerId}/models/${modelId}`),

      // Dry runs: which model chains a model / provider delete
      // would take members out of, and leave empty. Change nothing.
      getModelDeleteImpact: (
        providerId: string,
        modelId: string
      ): Promise<ModelDeleteChainImpact> =>
        http("GET", `/api/admin/providers/${providerId}/models/${modelId}/delete-impact`),

      getProviderDeleteImpact: (providerId: string): Promise<ModelDeleteChainImpact> =>
        http("GET", `/api/admin/providers/${providerId}/delete-impact`),

      // Model chains: named, ordered lists of models.
      // A refused delete (the chain is in use) is a 409 whose `detail` is a
      // `ModelChainDeleteBlockers` naming every setting that uses it.
      listModelChains: (): Promise<ModelChainResponse[]> => http("GET", "/api/admin/model-chains"),

      getModelChain: (chainId: string): Promise<ModelChainResponse> =>
        http("GET", `/api/admin/model-chains/${chainId}`),

      createModelChain: (body: ModelChainCreate): Promise<ModelChainResponse> =>
        http("POST", "/api/admin/model-chains", { body }),

      renameModelChain: (chainId: string, name: string): Promise<ModelChainResponse> =>
        http("PATCH", `/api/admin/model-chains/${chainId}`, { body: { name } }),

      // The full ordered member list (first tried first); replaces the old one.
      setModelChainMembers: (chainId: string, modelIds: string[]): Promise<ModelChainResponse> =>
        http("PUT", `/api/admin/model-chains/${chainId}/members`, {
          body: { model_ids: modelIds },
        }),

      deleteModelChain: (chainId: string): Promise<void> =>
        http("DELETE", `/api/admin/model-chains/${chainId}`),

      // Tenant config (admin view)
      getTenantConfig: (): Promise<TenantConfigAdminResponse> =>
        http("GET", "/api/admin/tenant/config"),

      patchTenantConfig: (body: TenantConfigPatch): Promise<TenantConfigAdminResponse> =>
        http("PATCH", "/api/admin/tenant/config", { body }),

      // auth_sources — a dedicated endpoint, not a TenantConfigPatch field
      // (see backend/services/tenant_config.py::set_auth_sources).
      patchAuthSources: (body: AuthSourcesPatch): Promise<TenantConfigAdminResponse> =>
        http("PATCH", "/api/admin/tenant/auth-sources", { body }),

      // System config
      getSystemConfig: (): Promise<SystemConfigResponse> => http("GET", "/api/admin/system/config"),

      patchSystemConfig: (body: SystemConfigPatch): Promise<SystemConfigResponse> =>
        http("PATCH", "/api/admin/system/config", { body }),

      // The running build, admin only.
      getCollHiveVersion: (): Promise<VersionInfo> => http("GET", "/api/admin/system/version"),

      // Improve my prompt in the Studio Assistant's prompt box (same result and refusals as the
      // employee call; no chat policy).
      improveAdminPrompt: (body: AdminPromptImprovementRequest): Promise<PromptImprovementOut> =>
        http("POST", "/api/admin/agent/prompt-improvement", { body }),

      // Which optional parts this build offers (a parked feature is false).
      getAdminFeatures: (): Promise<AdminFeatures> => http("GET", "/api/admin/system/features"),

      // Admin agent conversation persistence
      getAdminConversation: (): Promise<{
        id: string;
        created_at: string;
        messages: {
          id: string;
          sequence: number;
          role: string;
          content: string;
          agent_actions: Record<string, unknown>[] | null;
          draft_data: Record<string, unknown> | null;
          trace_events: Record<string, unknown>[] | null;
          files?: AdminChatFileOut[];
          created_at: string;
        }[];
      }> => http("GET", "/api/admin/agent/conversation"),

      // The Assistant's files: attach a file to the next prompt (upload, then
      // send its id with the prompt), fetch one a tool produced or one sent, take back one not
      // sent yet. Stored encrypted and held a day; the model sees a token, never the bytes.
      uploadAdminAgentFile: (file: Blob, signal?: AbortSignal): Promise<AdminChatFileOut> => {
        const form = new FormData();
        form.append("file", file);
        return http("POST", "/api/admin/agent/files", { rawBody: form, signal });
      },

      downloadAdminAgentFile: async (
        id: string
      ): Promise<{ blob: Blob; filename: string | null }> => {
        const res = await http.raw("GET", `/api/admin/agent/files/${id}`);
        return {
          blob: await res.blob(),
          filename: filenameFromDisposition(res.headers.get("Content-Disposition") ?? ""),
        };
      },

      discardAdminAgentFile: (id: string): Promise<void> =>
        http("DELETE", `/api/admin/agent/files/${id}`),

      resetAdminConversation: (): Promise<void> => http("POST", "/api/admin/agent/reset"),

      // Admin agent (persistent WebSocket — one socket, many turns)
      connectAgent: (handlers: AdminAgentConnectionHandlers): AdminAgentConnection =>
        connectAdminAgent(config, handlers),

      // Audit log
      // a keyset page of the tool-call search. `from`/`to` are
      // ISO timestamps (default: the last 30 days; at most 90 days apart).
      listAuditEvents: (
        params?: {
          q?: string;
          status?: string;
          user_id?: string;
          mcp_server_id?: string;
          from?: string;
          to?: string;
          limit?: number;
          cursor?: string;
        },
        options?: { signal?: AbortSignal }
      ): Promise<AuditEventPage> =>
        http("GET", "/api/admin/audit/events", { query: params, signal: options?.signal }),

      getAuditEvent: (eventId: string): Promise<AuditEventResponse> =>
        http("GET", `/api/admin/audit/events/${eventId}`),

      listTraceEvents: (eventId: string): Promise<TraceEventResponse[]> =>
        http("GET", `/api/admin/audit/events/${eventId}/trace`),

      listAdminActions: (params?: { limit?: number }): Promise<AdminActionResponse[]> =>
        http("GET", "/api/admin/audit/admin-actions", { query: params }),

      getAdminAction: (actionId: string): Promise<AdminActionResponse> =>
        http("GET", `/api/admin/audit/admin-actions/${actionId}`),

      listOauthEvents: (params?: {
        event_type?: string;
        limit?: number;
      }): Promise<OauthEventResponse[]> =>
        http("GET", "/api/admin/audit/oauth-events", { query: params }),

      queryAuditStats: (body: StatsQuery): Promise<StatsResult> =>
        http("POST", "/api/admin/audit/stats/query", { body }),

      // Automation blocks
      listAutomationBlocks: (): Promise<BlockResponse[]> =>
        http("GET", "/api/admin/automation-blocks"),

      createAutomationBlock: (body: BlockCreate): Promise<BlockResponse> =>
        http("POST", "/api/admin/automation-blocks", { body }),

      updateAutomationBlock: (id: string, body: BlockUpdate): Promise<BlockResponse> =>
        http("PATCH", `/api/admin/automation-blocks/${id}`, { body }),

      deleteAutomationBlock: (id: string): Promise<void> =>
        http("DELETE", `/api/admin/automation-blocks/${id}`),

      // Automation blueprints — admin authoring
      listBlueprints: (): Promise<BlueprintAdminListItem[]> =>
        http("GET", "/api/admin/automation-blueprints"),

      getBlueprint: (id: string): Promise<BlueprintAdminDetail> =>
        http("GET", `/api/admin/automation-blueprints/${id}`),

      createBlueprint: (body: BlueprintAdminCreate): Promise<BlueprintAdminDetail> =>
        http("POST", "/api/admin/automation-blueprints", { body }),

      patchBlueprint: (id: string, body: BlueprintAdminPatch): Promise<BlueprintAdminDetail> =>
        http("PATCH", `/api/admin/automation-blueprints/${id}`, { body }),

      deleteBlueprint: (id: string): Promise<void> =>
        http("DELETE", `/api/admin/automation-blueprints/${id}`),

      // Publishing re-checks that every attached
      // persona offers each step's skill — a 422 with the same
      // GraphValidationIssue[] body as a graph save, so the same typed-error
      // translation.
      publishBlueprint: (id: string): Promise<BlueprintAdminDetail> =>
        withGraphIssues(() =>
          http<BlueprintAdminDetail>("POST", `/api/admin/automation-blueprints/${id}/publish`)
        ),

      unpublishBlueprint: (id: string): Promise<BlueprintAdminDetail> =>
        http("POST", `/api/admin/automation-blueprints/${id}/unpublish`),

      // Same 422 -> typed-error translation as the user composer's
      // saveAutomationGraph (identical GraphValidationIssue[] shape).
      saveBlueprintGraph: async (
        id: string,
        body: BlueprintGraphSave
      ): Promise<BlueprintAdminDetail> => {
        try {
          return await http<BlueprintAdminDetail>(
            "PUT",
            `/api/admin/automation-blueprints/${id}/graph`,
            {
              body,
            }
          );
        } catch (e) {
          if (e instanceof ApiError && e.status === 422 && Array.isArray(e.detail)) {
            throw new AutomationGraphValidationError(e.detail);
          }
          throw e;
        }
      },

      validateBlueprintGraph: (
        id: string,
        body: AutomationGraphSave
      ): Promise<GraphValidateResponse> =>
        http("POST", `/api/admin/automation-blueprints/${id}/graph/validate`, { body }),

      // Automation runs — admin-wide summary: the
      // FIRST admin-wide read over automation_runs (every other
      // automation-runs endpoint is user-scoped) — counts by status, two
      // fixed time windows, no per-run payload.
      getAutomationRunsSummary: (): Promise<AutomationRunsSummary> =>
        http("GET", "/api/admin/automations/runs/summary"),

      // Chat runners and the runner queue: the dashboard's
      // "Chat runners" panel - runners (label, slots in use / cap, last beat),
      // queued turns and the oldest wait. Counts, ages and ids only.
      getChatRunners: (): Promise<ChatRunnersOverview> => http("GET", "/api/admin/chat-runners"),

      // Platform activity: the Activity page - database
      // connections, processes, turns and calls in flight, live. Ids, names,
      // counts and ages only.
      getPlatformActivity: (): Promise<PlatformActivity> =>
        http("GET", "/api/admin/platform/activity"),

      // API Wrappers
      listWrappers: (): Promise<WrapperResponse[]> => http("GET", "/api/admin/tools/api-wrappers"),

      getWrapper: (wrapperId: string): Promise<WrapperResponse> =>
        http("GET", `/api/admin/tools/api-wrappers/${wrapperId}`),

      createWrapper: (body: WrapperCreate): Promise<WrapperResponse> =>
        http("POST", "/api/admin/tools/api-wrappers", { body }),

      patchWrapper: (wrapperId: string, body: WrapperPatch): Promise<WrapperResponse> =>
        http("PATCH", `/api/admin/tools/api-wrappers/${wrapperId}`, { body }),

      deleteWrapper: (wrapperId: string): Promise<void> =>
        http("DELETE", `/api/admin/tools/api-wrappers/${wrapperId}`),

      importOpenApiUrl: (specUrl: string): Promise<OpenApiImportResult> =>
        http("POST", "/api/admin/tools/api-wrappers/import-openapi", {
          query: { spec_url: specUrl },
        }),

      importOpenApiFile: async (file: File): Promise<OpenApiImportResult> => {
        const base = config.baseUrl.replace(/\/$/, "");
        const form = new FormData();
        form.append("file", file);
        const headers: Record<string, string> = {};
        const token = config.getToken();
        if (token) headers.Authorization = `Bearer ${token}`;
        if (config.appVersion) headers["X-CollHive-App-Version"] = config.appVersion;
        const res = await (config.transport ?? { fetch: globalThis.fetch.bind(globalThis) }).fetch(
          `${base}/api/admin/tools/api-wrappers/import-openapi`,
          { method: "POST", headers, body: form }
        );
        if (!res.ok) {
          let detail = res.statusText;
          try {
            const err = (await res.json()) as { detail?: string };
            if (err.detail) detail = err.detail;
          } catch {
            /* ignore */
          }
          throw new (await import("./types")).ApiError(res.status, detail);
        }
        return res.json() as Promise<OpenApiImportResult>;
      },

      refreshSpec: (wrapperId: string): Promise<RefreshSpecDiff> =>
        http("POST", `/api/admin/tools/api-wrappers/${wrapperId}/refresh-spec`),

      discoverWrapperOperations: (body: WrapperDiscoverRequest): Promise<WrapperDiscoverResult> =>
        http("POST", "/api/admin/tools/api-wrappers/discover", { body }),

      discoverOperation: (body: SingleOpDiscoverRequest): Promise<DiscoveredOperation> =>
        http("POST", "/api/admin/tools/api-wrappers/discover-operation", { body }),

      testWrapperOperation: (
        wrapperId: string,
        opName: string,
        args: Record<string, unknown>
      ): Promise<WrapperTestRunResponse> =>
        http("POST", `/api/admin/tools/api-wrappers/${wrapperId}/operations/${opName}/test`, {
          body: { arguments: args },
        }),
    },

    // -------------------------------------------------------------------------
    // Admin — conversation metadata
    // -------------------------------------------------------------------------

    getAdminUserConversationsSummary: (userId: string): Promise<AdminUserConversationsSummary> =>
      http("GET", `/api/admin/conversations/users/${userId}/summary`),

    // -------------------------------------------------------------------------
    // Authenticated employee — OAuth consent
    // -------------------------------------------------------------------------

    reportOauthDeclined: (serverId: string): Promise<void> =>
      http("POST", `/api/oauth/mcp/${serverId}/declined`),

    // Claim a completed consent with the one-time handle the
    // consent window received — the token is stored as the CALLER's own,
    // and only when the caller started the consent (400
    // `consent_claim_invalid` otherwise). Chat (web, desktop, mobile) and the
    // admin portal's Connect your account all claim through this, via
    // `finishOAuthConsent`.
    claimOAuthConsent: (handle: string): Promise<OAuthConsentClaimResponse> =>
      http("POST", "/api/oauth/consents/claim", { body: { handle } }),

    // -------------------------------------------------------------------------
    // Automations (user-scoped)
    // -------------------------------------------------------------------------

    // "condition"/"for_each" added — the Board needs their
    // block display_names too; the backend query param already accepts the
    // full AutomationBlockKind enum (backend/api/automations.py), this
    // hand-written client type just hadn't caught up to the schema.
    //
    // `scope` narrows the catalogue to what ONE persona can run —
    // `automation_id` for an existing own automation, `persona_id` for the
    // create flow (before an automation exists). Omitted = the caller's whole
    // reachable catalogue.
    listAutomationBlocks: (
      kind: "action" | "trigger" | "delivery" | "condition" | "for_each" = "action",
      scope?: { automation_id?: string; persona_id?: string }
    ): Promise<AutomationBlockOut[]> =>
      http("GET", "/api/automations/blocks", { query: { kind, ...scope } }),

    // The owner's enabled PERSONAL skills taught on this own
    // automation's persona — the builder's "Your skills" group.
    listAutomationPersonalSkills: (id: string): Promise<AutomationPersonalSkillOption[]> =>
      http("GET", `/api/automations/${id}/personal-skills`),

    // The tools of one step of the caller's OWN automation that ask
    // before running, and which of them they approved for it; and approve exactly
    // a set (the whole set; audited). An unattended run refuses a tool that asks
    // unless it is approved here. `webhook_triggered`: external content drives them.
    getAutomationStepToolApprovals: (id: string, stepId: string): Promise<StepToolAsksOut> =>
      http("GET", `/api/automations/${id}/steps/${stepId}/tool-approvals`),

    setAutomationStepToolApprovals: (
      id: string,
      stepId: string,
      body: StepToolApprovalsIn
    ): Promise<StepToolAsksOut> =>
      http("PUT", `/api/automations/${id}/steps/${stepId}/tool-approvals`, { body }),

    listAutomations: (): Promise<AutomationOut[]> => http("GET", "/api/automations"),

    // The caller's own chat-bound run deliveries, newest first — feeds the chat's delivery-thread strip.
    listAutomationDeliveries: (params?: { limit?: number }): Promise<AutomationDeliveryOut[]> =>
      http("GET", "/api/automations/deliveries", { query: params }),

    // The employee chat's Dashboard: paused turns and automation runs across every persona, in one read.
    getDashboard: (): Promise<DashboardOut> => http("GET", "/api/dashboard"),

    getAutomation: (id: string): Promise<AutomationOut> => http("GET", `/api/automations/${id}`),

    // The caller's own run history for this automation's instance, newest
    // first — backs the automation instance view's
    // "Recent runs" table. Works for either the caller's own private
    // automation or their own instance of a shared blueprint.
    listAutomationRuns: (id: string, params?: { limit?: number }): Promise<AutomationRunOut[]> =>
      http("GET", `/api/automations/${id}/runs`, { query: params }),

    createAutomation: (body: AutomationCreate): Promise<AutomationOut> =>
      http("POST", "/api/automations", { body }),

    updateAutomation: (id: string, body: AutomationUpdate): Promise<AutomationOut> =>
      http("PATCH", `/api/automations/${id}`, { body }),

    deleteAutomation: (id: string): Promise<void> => http("DELETE", `/api/automations/${id}`),

    // Whole-graph save — the composer's single write chokepoint
    // (PUT /{id}/graph). `body.version`
    // must be the automation's current `updated_at` (optimistic
    // concurrency — 409 on mismatch). A 422 (structural/reference/identity
    // issues — see backend/schemas/automations.py GraphValidationIssue) is
    // re-thrown as the typed `AutomationGraphValidationError` (see
    // types.ts) instead of the generic string-detail `ApiError`, so the
    // composer's error panel can pin each issue to a step/edge/path.
    saveAutomationGraph: async (id: string, body: AutomationGraphSave): Promise<AutomationOut> => {
      try {
        return await http<AutomationOut>("PUT", `/api/automations/${id}/graph`, { body });
      } catch (e) {
        if (e instanceof ApiError && e.status === 422 && Array.isArray(e.detail)) {
          throw new AutomationGraphValidationError(e.detail);
        }
        throw e;
      }
    },

    // Read-only pre-save check — the composer's Validate
    // button. Same request shape as saveAutomationGraph (the composer sends
    // its draft unchanged to either endpoint); ALWAYS 200, issues (possibly
    // empty) are in the body — never re-thrown as AutomationGraphValidationError,
    // unlike the save's 422 path, since this endpoint never returns one.
    validateAutomationGraph: (
      id: string,
      body: AutomationGraphSave
    ): Promise<GraphValidateResponse> =>
      http("POST", `/api/automations/${id}/graph/validate`, { body }),

    // `triggerStepId` disambiguates which trigger step
    // fired a manual run on a multi-trigger automation — omit for a
    // single-trigger automation (unchanged pre-existing behaviour, no body
    // sent). Multi-trigger *authoring* doesn't exist yet, so this is
    // currently unreachable via any UI.
    runAutomation: (id: string, triggerStepId?: string): Promise<AutomationRunResponse> =>
      http("POST", `/api/automations/${id}/run`, {
        body:
          triggerStepId !== undefined
            ? ({ trigger_step_id: triggerStepId } satisfies AutomationRunRequest)
            : undefined,
      }),

    resumeAutomation: (id: string): Promise<AutomationOut> =>
      http("POST", `/api/automations/${id}/resume`),

    // ↻ Retry and Continue of a FAILED run (the owner's, a retryable
    // failure under 7 days old — `AutomationRunOut.can_retry` / `can_continue`).
    // Each starts a NEW run linked to the failed one (202); a refusal is a 409
    // whose detail is `{ code, message }` (`rerun_not_allowed`, `rerun_expired`,
    // `rerun_graph_edited`, `rerun_state_unreadable`, `rerun_run_active`), or 429
    // at the run concurrency limit.
    retryAutomationRun: (id: string, runId: string): Promise<AutomationRunResponse> =>
      http("POST", `/api/automations/${id}/runs/${runId}/retry`),

    continueAutomationRun: (id: string, runId: string): Promise<AutomationRunResponse> =>
      http("POST", `/api/automations/${id}/runs/${runId}/continue`),

    // Rotation: replace a webhook automation's secret IN
    // PLACE (same webhook_id/URL, same auth_type) — hard cutover, the old
    // secret is dead the moment this resolves. Mirrors rotateProviderKey's
    // shape. Response carries the rotated entry's secret exactly once, on
    // `AutomationOut.webhooks`, same one-time-reveal contract as
    // createAutomation.
    //
    // `stepId` disambiguates which trigger/
    // webhook step's credential to rotate when the automation owns more
    // than one (a `save_automation_graph` PUT can now add more than one
    // — see `AutomationOut.webhooks`) — REQUIRED in that case (the
    // backend 409s naming every candidate step id otherwise), optional
    // (rotates the sole one, the pre- behaviour) when it owns exactly
    // one. Read the rotated entry's secret off the response's `webhooks`
    // list (the compat singular
    // `webhook_secret` field this used to also be readable from is
    // retired).
    rotateWebhookSecret: (id: string, stepId?: string): Promise<AutomationOut> =>
      http("POST", `/api/automations/${id}/webhook/rotate`, {
        query: stepId !== undefined ? { step_id: stepId } : undefined,
      }),

    // The instance-scoped twin of rotateWebhookSecret, for a
    // SHARED blueprint the caller merely enabled rather than authored —
    // reachable only via the caller's own AutomationInstance
    // (`load_own_instance` + `_require_shared_blueprint` on the backend;
    // 404 for a private blueprint or another user's instance). Same
    // one-time-reveal contract: the rotated entry's secret is returned
    // exactly once, on `AutomationOut.webhooks`. The FIRST
    // `@collhive/api-client` wrapper for the user-facing
    // `/api/automations/blueprints/{id}/instance*` surface — its sibling routes (enable/disable/update/delete/run/
    // resume instance), below, share this file.
    //
    // `stepId` — same per-step disambiguation as
    // `rotateWebhookSecret` above, for an instance that owns more than
    // one webhook-trigger credential (`enable_blueprint` now mints one
    // per `trigger/webhook` step on the blueprint, not just the first).
    rotateInstanceWebhookSecret: (blueprintId: string, stepId?: string): Promise<AutomationOut> =>
      http("POST", `/api/automations/blueprints/${blueprintId}/instance/webhook/rotate`, {
        query: stepId !== undefined ? { step_id: stepId } : undefined,
      }),

    // The rest of the user-facing `/api/automations/blueprints*` surface
    // — added alongside their frontend
    // consumer (the new-automation screen's blueprint strip + the automation instance
    // view's instance detail).

    // Published-or-mine admin blueprints the caller can enable or already
    // has — the blueprint strip's data source. NOT the same as
    // `admin.listBlueprints` (the admin authoring listing).
    listBlueprints: (): Promise<BlueprintOut[]> => http("GET", "/api/automations/blueprints"),

    enableBlueprint: (blueprintId: string, body?: BlueprintEnableRequest): Promise<AutomationOut> =>
      http("POST", `/api/automations/blueprints/${blueprintId}/enable`, { body }),

    // SOFT disable — sets the caller's own instance enabled=False; history
    // (automation_runs) survives.
    disableBlueprint: (blueprintId: string): Promise<void> =>
      http("DELETE", `/api/automations/blueprints/${blueprintId}/enable`),

    // The plain read the general getAutomation(id) cannot serve for a
    // SHARED blueprint (that route 404s any enabler who isn't also the
    // blueprint's author — see the backend service's own docstring).
    getInstance: (blueprintId: string): Promise<AutomationOut> =>
      http("GET", `/api/automations/blueprints/${blueprintId}/instance`),

    // The schedule editor's live preview: the plain-English
    // summary and next 3 run times of a cron + timezone, worked out by the
    // same backend function the scheduler uses. A bad schedule is a normal
    // 200 with `valid: false` and the reason in `error`.
    previewSchedule: (body: SchedulePreviewRequest): Promise<SchedulePreviewResponse> =>
      http("POST", "/api/automations/schedule/preview", { body }),

    updateInstance: (blueprintId: string, body: InstanceUpdateRequest): Promise<AutomationOut> =>
      http("PATCH", `/api/automations/blueprints/${blueprintId}/instance`, { body }),

    // HARD delete — the destructive counterpart to disableBlueprint.
    // CASCADEs run history and webhook sidecars.
    deleteInstance: (blueprintId: string): Promise<void> =>
      http("DELETE", `/api/automations/blueprints/${blueprintId}/instance`),

    runInstance: (blueprintId: string): Promise<AutomationRunResponse> =>
      http("POST", `/api/automations/blueprints/${blueprintId}/instance/run`),

    resumeInstance: (blueprintId: string): Promise<AutomationOut> =>
      http("POST", `/api/automations/blueprints/${blueprintId}/instance/resume`),
  };
}

export type CollHiveClient = ReturnType<typeof createClient>;
