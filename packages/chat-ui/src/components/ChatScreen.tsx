import { ApiError } from "@collhive/api-client";
import { createThemeStore } from "@collhive/brand/theme";
import {
  blockOffersRepick,
  cacheConversationTurns,
  canContinue,
  canOfferRetry,
  canResumeTurn,
  conversationPersonaBlock,
  conversationPersonaBlockNotice,
  type DashboardItem,
  defaultPersonaSelection,
  deriveDashboard,
  dropComposerText,
  type EmployeeSkill,
  filterInvocable,
  type GrantedLocalConsent,
  type InvocableSkill,
  invocableSkills,
  isEndActivity,
  isPersonaSelectionMissing,
  NOTIFICATIONS_TITLE,
  peekCachedConversation,
  pollAutomationRunUntilTerminal,
  REPICK_ACTION_LABEL,
  sandboxFilePolicy,
  sendHeldReason,
  sendingBlocked,
  slashQuery,
  TOOL_ASK_GRANTS_TITLE,
  type UserChannelFrame,
  useAdapter,
  useConversationGroups,
  useDashboard,
  useFileActions,
  useLastConversation,
  usePendingCardFocus,
  usePersonaRepick,
  usePromptHistory,
  useRunRedo,
} from "@collhive/chat-core";
import type { AnswerCheckOut, EmployeePersona } from "@collhive/types";
import { ArrowUp, Square, X } from "lucide-react";
import type React from "react";
import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { ChatPanel } from "../chatPanel";
import { useAutoGrowTextarea } from "../hooks/useAutoGrowTextarea";
import { useChatSession } from "../hooks/useChatSession";
import { useComposerPromptHistory } from "../hooks/useComposerPromptHistory";
import { useConversation } from "../hooks/useConversation";
import { useConversations } from "../hooks/useConversations";
import { useDeliveries } from "../hooks/useDeliveries";
import { useFittedPlaceholder } from "../hooks/useFittedPlaceholder";
import { useForgetStaleDevice } from "../hooks/useForgetStaleDevice";
import { useImprovePrompt } from "../hooks/useImprovePrompt";
import { useMyTokens } from "../hooks/useMyTokens";
import { useOpenConversationRequests } from "../hooks/useOpenConversationRequests";
import { usePersonas } from "../hooks/usePersonas";
import { usePushPresence } from "../hooks/usePushPresence";
import { useSkills } from "../hooks/useSkills";
import { useWorkforceOpenKeys } from "../hooks/useWorkforceOpenKeys";
import { getSetting, setSetting } from "../localUserSettings";
import { isNarrowWindow } from "../narrowWindow";
import { signOutForgettingDevice } from "../pushSignOut";
import { focusIsOnAControl, latestQuestionCard } from "../questionCard";
import AttachButton from "./AttachButton";
import AttachmentThumbnailRow from "./AttachmentThumbnailRow";
import AutomationInstanceScreen from "./AutomationInstanceScreen";
import AutomationNewScreen from "./AutomationNewScreen";
import AutomationsScreen from "./AutomationsScreen";
import { ComposerSuggestionHint, SUGGESTION_HINT_ID } from "./ComposerSuggestionHint";
import ConversationsSidebar from "./ConversationsSidebar";
import ConversationUsagePanel from "./ConversationUsagePanel";
import { ConversationUsageContext } from "./conversationUsageContext";
import DashboardScreen from "./DashboardScreen";
import DeliveryThreadStrip from "./DeliveryThreadStrip";
import DiscardChangesConfirm from "./DiscardChangesConfirm";
import DraftDiscardedNotice from "./DraftDiscardedNotice";
import DraftPill from "./DraftPill";
import HeaderSwitch from "./HeaderSwitch";
import ImprovePromptButton from "./ImprovePromptButton";
import ImprovePromptPanel from "./ImprovePromptPanel";
import ImprovePromptUndo from "./ImprovePromptUndo";
import InvokedSkillChip from "./InvokedSkillChip";
import LocalFileButton from "./LocalFileButton";
import MessageBubble from "./MessageBubble";
import NotificationsPanel from "./NotificationsPanel";
import PersonaRepickPanel from "./PersonaRepickPanel";
import PersonaSelector from "./PersonaSelector";
import PromptHistoryButton from "./PromptHistoryButton";
import PromptHistoryPicker from "./PromptHistoryPicker";
import RunDivider from "./RunDivider";
import SaveDraftButton from "./SaveDraftButton";
import type { SettingsMenuItem } from "./SettingsMenu";
import SettingsMenu from "./SettingsMenu";
import SkillPicker, { SKILL_PICKER_ID } from "./SkillPicker";
import SystemNoteBubble from "./SystemNoteBubble";
import TeachSkillScreen from "./TeachSkillScreen";
import TokensPanel from "./TokensPanel";
import ToolAskGrantsPanel from "./ToolAskGrantsPanel";
import UserBadge from "./UserBadge";

interface Props {
  onSignOut: () => void | Promise<void>;
  initialDisplayName?: string;
  initialWelcomeMessage?: string | null;
  /**
   * Electron-only: list of persistently-granted local MCP consents.
   * When supplied (alongside onRevokeLocal), TokensPanel gains a "Local Tools" tab.
   */
  localConsents?: GrantedLocalConsent[];
  /**
   * Electron-only: callback to revoke a persistent local MCP consent.
   * Must be supplied together with localConsents.
   */
  onRevokeLocal?: (serverId: string) => Promise<void>;
}

// Mirrors the backend's own `AUTOMATION_DELIVERIES_MAX_LIMIT`
// (`backend/constants.py`) — the ceiling `GET /api/automations/deliveries`
// accepts. See the `useDeliveries` call below for why
// this component requests it instead of the server default.
const AUTOMATION_DELIVERIES_MAX_LIMIT = 100;

// The id of the hidden text that says why Send is off while a cached conversation is re-read.
const SEND_HELD_HINT_ID = "chat-send-held-hint";
const visuallyHiddenStyle: React.CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

// The chat column's top bar; the hidden conversation sits under it.
const TOP_BAR_HEIGHT = 48;

function getSidebarCollapsed(): boolean {
  const stored = getSetting("sidebarCollapsed");
  if (stored !== undefined) return stored;
  return isNarrowWindow();
}

export default function ChatScreen({
  onSignOut,
  initialDisplayName,
  initialWelcomeMessage,
  localConsents,
  onRevokeLocal,
}: Props) {
  const adapter = useAdapter();
  // The settings menu's Theme group, only where the platform
  // keeps a theme choice (web today; Electron stays dark until it gets a theme switch).
  const themeStorageKey = adapter.getThemeStorageKey?.();
  const themeStore = useMemo(
    () => (themeStorageKey ? createThemeStore(themeStorageKey) : undefined),
    [themeStorageKey]
  );
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // Starts expanded on EVERY render environment and takes the stored/narrow-screen
  // value in an effect: reading localStorage / `innerWidth` in the initializer made
  // the client's first render differ from the server's HTML on a phone-width window
  // (or with a stored collapse), and React's recovery from that hydration mismatch
  // re-renders the document root, which stripped the bootstrap script's
  // `<html data-theme>` (the stored light theme dropped after sign).
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  useEffect(() => {
    setSidebarCollapsed(getSidebarCollapsed());
  }, []);
  // Set when the sidebar was just folded by a narrow-window
  // choice; the effect below moves focus onto the rail's `›` once it exists.
  const [focusRailToggle, setFocusRailToggle] = useState(false);
  const railToggleRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!focusRailToggle || !sidebarCollapsed) return;
    railToggleRef.current?.focus();
    setFocusRailToggle(false);
  }, [focusRailToggle, sidebarCollapsed]);
  const [settingsMenuOpen, setSettingsMenuOpen] = useState(false);
  const [tokensOpen, setTokensOpen] = useState(false);
  // The "Tools I'm not asked about" list.
  const [toolAsksOpen, setToolAsksOpen] = useState(false);
  // The Notifications panel, and a counter bumped when this device turned them on or off.
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [pushVersion, setPushVersion] = useState(0);
  // The conversation whose Usage panel is open (its ⋯ menu entry).
  const [usageForId, setUsageForId] = useState<string | null>(null);
  // What the chat column shows under its top bar: the
  // conversation, or one screen that opens in the same panel. The sidebar and
  // the top bar stay mounted for all of them.
  const [panel, setPanel] = useState<ChatPanel>({ kind: "chat" });
  // A fresh key per navigation, so opening a screen again (another persona's
  // "+ Teach a skill", "Automations" from the menu while it is open) starts it clean.
  const [panelKey, setPanelKey] = useState(0);
  // Whether the open screen holds unsaved edits: the screen reports it
  // (`onDirtyChange`); every way out goes through `requestLeave`.
  const panelDirtyRef = useRef(false);
  const handlePanelDirtyChange = useCallback((dirty: boolean) => {
    panelDirtyRef.current = dirty;
  }, []);
  // The way out the employee chose while the screen was dirty, held until
  // they answer the "Discard changes?" confirm.
  const [pendingLeave, setPendingLeave] = useState<{ go: () => void } | null>(null);
  // Bumped to force the currently-expanded persona card's History section
  // to refetch — a run settling or a new
  // conversation being created invalidates it, and neither event is
  // otherwise observable from inside `usePersonaHistory` itself.
  const [historyRefreshToken, setHistoryRefreshToken] = useState(0);
  // Which Workforce cards are open lives here: the collapsed sidebar unmounts
  // the section, and a round trip must keep them.
  const workforceOpen = useWorkforceOpenKeys();
  const badgeRef = useRef<HTMLButtonElement>(null);

  // Set to the conversation ID while a just-created conversation's first turn is
  // still in flight. Prevents the "clear turns" effect and the detail API fetch
  // from clobbering the live pending turn.
  const conversationCreatedRef = useRef<string | null>(null);

  const composerRowRef = useRef<HTMLDivElement>(null);

  // Hand the caret back to the composer when a turn completes, so
  // the next message can be typed at once. Never steals focus: only when it
  // sits on the page body (nothing chosen) or already inside the composer row.
  // A caret the user already has in the box (a draft typed mid-turn) is left
  // exactly where it is; only a fresh focus puts it at the end.
  function focusComposerAfterTurn() {
    requestAnimationFrame(() => {
      const ta = session.inputRef.current;
      if (!ta || ta.disabled) return;
      const active = document.activeElement;
      if (active === ta) return;
      const onBody = active === null || active === document.body;
      if (!onBody && !composerRowRef.current?.contains(active)) return;
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    });
  }

  const session = useChatSession(onSignOut, {
    initialDisplayName,
    initialWelcomeMessage,
    conversationId: selectedId,
    onConversationCreated: (id) => {
      conversationCreatedRef.current = id;
      setSelectedId(id);
      void conversationsApi.refetch();
      // A new conversation may have just pinned the
      // currently-expanded persona — invalidate its History section too.
      setHistoryRefreshToken((n) => n + 1);
    },
    onSkillsChanged: () => {
      // A built-in skill tool changed the caller's personal
      // skills this turn — the persona card's Skills list, its skill count
      // and the `/` picker update live.
      void skillsApi.refetch({ silent: true });
      void personasApi.refetch({ silent: true });
    },
    onUserChannelFrame: (frame) => handleUserChannelFrame(frame),
    // Frames may have been missed (the server's bus
    // reconnected): read the list and its dots again.
    onResync: () => {
      void conversationsApi.refetch();
      dashboardApi.noteChange();
    },
    onTurnComplete: () => {
      // Only refresh the sidebar list. Do NOT clear conversationCreatedRef here —
      // clearing it would flip effectiveDetailId and trigger a detail re-fetch that
      // overwrites the live turns (including visible error turns) with persisted data.
      void conversationsApi.refetch();
      focusComposerAfterTurn();
    },
  });

  const conversationsApi = useConversations(session.readyClient);
  // The Dashboard's one read; the user-channel frames below tell it when to read again.
  const dashboardApi = useDashboard(session.readyClient, sendingBlocked(session.turns));
  // The sidebar's persona-partitioned conversation groups;
  // refetched whenever the flat conversation list changes.
  const groupsApi = useConversationGroups(session.readyClient, conversationsApi.version);

  // ---- the user channel: sidebar dots and cross-tab sync ----
  const selectedIdRef = useRef<string | null>(null);
  selectedIdRef.current = selectedId;
  const conversationsRef = useRef(conversationsApi.conversations);
  conversationsRef.current = conversationsApi.conversations;
  const markSeenRef = useRef(session.markSeen);
  markSeenRef.current = session.markSeen;

  // The conversation is on screen only while no screen is open over it: it stays mounted underneath, but nobody is looking at it.
  const panelKindRef = useRef<ChatPanel["kind"]>("chat");
  panelKindRef.current = panel.kind;

  function pageIsVisible(): boolean {
    if (panelKindRef.current !== "chat") return false;
    return typeof document === "undefined" || document.visibilityState !== "hidden";
  }

  /** The owner has seen *id*: tell the server (every device clears its dot) and
   * clear the dot here at once. */
  function markConversationSeen(id: string) {
    markSeenRef.current(id);
    const seen: UserChannelFrame = { type: "conversation_seen", conversation_id: id };
    conversationsApi.applyUserChannelFrame(seen);
    groupsApi.applyUserChannelFrame(seen);
  }

  function handleUserChannelFrame(frame: UserChannelFrame) {
    // What the Dashboard shows moves with dots, new and deleted conversations and
    // automation runs; a title is patched in place.
    switch (frame.type) {
      case "conversation_activity":
      case "conversation_added":
      case "conversation_deleted":
      case "conversation_seen":
        dashboardApi.noteChange();
        break;
      case "conversation_renamed":
      case "conversation_title_updated":
        dashboardApi.patchTitle(frame.conversation_id, frame.title);
        break;
      case "automation_run_state":
        // Nothing of the sidebar's: the Dashboard alone reads it.
        dashboardApi.noteChange();
        return;
    }
    if (
      frame.type === "conversation_activity" &&
      isEndActivity(frame.activity) &&
      frame.conversation_id === selectedIdRef.current &&
      pageIsVisible()
    ) {
      // The turn ended in the conversation on screen, with the page visible:
      // seen, so no dot lights here or on any other device (the busy dot goes).
      markConversationSeen(frame.conversation_id);
      const none: UserChannelFrame = { ...frame, activity: null };
      conversationsApi.applyUserChannelFrame(none);
      groupsApi.applyUserChannelFrame(none);
      return;
    }
    conversationsApi.applyUserChannelFrame(frame);
    groupsApi.applyUserChannelFrame(frame);
    if (frame.type === "conversation_deleted") dropComposerText(frame.conversation_id);
    if (frame.type === "conversation_deleted" && frame.conversation_id === selectedIdRef.current) {
      // Deleted from another tab or device while open here.
      handleNew({ deletedElsewhere: frame.conversation_id });
    }
  }

  // Opening a conversation sees it. Coming back from a screen to the open
  // conversation sees it only if its turn ended meanwhile (an end activity on
  // its row) - never twice when one click both returns and selects.
  const seenSelectionRef = useRef<string | null>(null);
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the open conversation or the panel re-checks
  useEffect(() => {
    const changed = seenSelectionRef.current !== selectedId;
    seenSelectionRef.current = selectedId;
    if (selectedId === null || !pageIsVisible()) return;
    if (changed) {
      markConversationSeen(selectedId);
      return;
    }
    const row = conversationsRef.current.find((c) => c.id === selectedId);
    if (row && isEndActivity(row.activity)) markConversationSeen(selectedId);
  }, [selectedId, panel.kind]);

  // Whenever the list is read (the first time, after a reconnect, on a refetch):
  // the open conversation whose fresh row says its turn ended and was not seen
  // - the end frame was missed while the socket was down - is seen now, if the
  // page is in front.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only the list matters
  useEffect(() => {
    const id = selectedIdRef.current;
    if (id === null || !pageIsVisible()) return;
    const row = conversationsApi.conversations.find((c) => c.id === id);
    if (row && isEndActivity(row.activity)) markConversationSeen(id);
  }, [conversationsApi.conversations]);

  // Returning to the page with a conversation open whose turn ended meanwhile.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the handler reads refs
  useEffect(() => {
    if (typeof document === "undefined") return;
    const onVisible = () => {
      const id = selectedIdRef.current;
      if (id === null || !pageIsVisible()) return;
      const row = conversationsRef.current.find((c) => c.id === id);
      if (row && isEndActivity(row.activity)) markConversationSeen(id);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, []);

  // The socket came back: the frames sent while it was down are gone, so the
  // list (and its dots) is read again from the server.
  const wasOpenRef = useRef(false);
  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable enough; only the status matters
  useEffect(() => {
    if (session.wsStatus !== "open") return;
    if (wasOpenRef.current) void conversationsApi.refetch();
    wasOpenRef.current = true;
  }, [session.wsStatus]);
  const tokensApi = useMyTokens(session.readyClient);
  // Personas the caller may select for conversation routing.
  const personasApi = usePersonas(session.readyClient);
  // Skills, grouped by persona in the Workforce sidebar.
  const skillsApi = useSkills(session.readyClient);
  // The caller's recent deliveries (the sidebar's Deliveries
  // section) — used to match the currently
  // open conversation against a delivery (the thread strip below). Requests
  // the server MAX limit, not the default 20 — at the
  // default, the lookup silently misses for a delivery older than the
  // caller's 20 most recent.
  const deliveriesApi = useDeliveries(session.readyClient, {
    limit: AUTOMATION_DELIVERIES_MAX_LIMIT,
  });
  // ↻ Retry / Continue of a failed automation run, from its delivery thread
  //a new, linked run; the deliveries list refetches once it settles. The
  // run last redone keeps its refusal line under its message.
  const [redoRunId, setRedoRunId] = useState<string | null>(null);
  const runRedo = useRunRedo(session.readyClient, () => void deliveriesApi.refetch());
  // The dismissible "<skill> expects · <hint>" line above the composer,
  // shown after loading a skill that declared one (the "load a
  // skill" rule). null = no hint showing.
  const [skillHint, setSkillHint] = useState<{ skillName: string; expects: string } | null>(null);
  // The composer's `/` skill picker: the highlighted
  // row, and the composer text the picker was dismissed for (Escape) — it
  // stays closed until the text changes (cleared on every edit).
  const [pickerIndex, setPickerIndex] = useState(0);
  const [pickerDismissedFor, setPickerDismissedFor] = useState<string | null>(null);
  // The suggestion the employee dismissed with Escape.
  const [dismissedSuggestion, setDismissedSuggestion] = useState<string | null>(null);
  // While the first turn of a just-created conversation is in flight, pass null
  // so useConversation skips the API call (avoids clobbering live turns and the
  // "Loading conversation…" flash).
  const effectiveDetailId = conversationCreatedRef.current ? null : selectedId;
  const {
    detail,
    loading: detailLoading,
    fromCache: detailFromCache,
    refreshFailing: detailRefreshFailing,
    goneId: detailGoneId,
    refetch: refetchDetail,
  } = useConversation(session.readyClient, effectiveDetailId);
  // The in-conversation persona re-pick: offered by the
  // composer notice below when the open conversation has no persona the
  // caller can still reach. On success (or a 409 — the selection became
  // usable again) re-read the conversation so its chips, and with them the
  // composer, reflect the new selection; refresh the sidebar chips too.
  const repick = usePersonaRepick(session.readyClient, selectedId, async () => {
    await refetchDetail();
    void conversationsApi.refetch();
  });

  // First load: reopen the conversation this device's user was
  // last in - else the most recent one, as before - and keep the remembered
  // one in step with the open conversation. The one owner of the first
  // selection, so nothing races it.
  const lastConversation = useLastConversation({
    userId: session.me?.id ?? null,
    client: session.readyClient,
    listLoading: conversationsApi.loading,
    conversations: conversationsApi.conversations,
    selectedId,
    setSelectedId,
  });

  // Stable ref so effects don't capture a stale hydrateTurns
  const hydrateTurnsRef = useRef(session.hydrateTurns);
  hydrateTurnsRef.current = session.hydrateTurns;
  const restoreTurnsRef = useRef(session.restoreTurns);
  restoreTurnsRef.current = session.restoreTurns;

  // The conversation whose turns the engine holds as the employee
  // saw them (read fresh or painted from the cache), so that leaving it can
  // keep those turns for the way back. Null when the engine holds none of a
  // cached conversation's (loading, cleared, a just-created conversation).
  const hydratedForRef = useRef<string | null>(null);
  // Set only when a FRESH read was applied (not a cached paint): what the pending-card focus waits for.
  const freshHydratedForRef = useRef<string | null>(null);
  function rememberLeavingTurns() {
    const left = hydratedForRef.current;
    hydratedForRef.current = null;
    freshHydratedForRef.current = null;
    if (left !== null) cacheConversationTurns(left, session.turns);
  }

  // Set by handleLoadSkill, for exactly the ONE following [selectedId]
  // effect run below, when it programmatically clears selectedId (openConv
  // -> null) to start a fresh conversation pinned to a skill. That click-initiated transition is NOT the "just-created"
  // case the ref below already carves out (`conversationCreatedRef` covers
  // the OPPOSITE transition — a brand-new conversation's id arriving after
  // its first turn completes) — without this, the effect's clearing branch
  // wiped the skill-load hint the instant handleLoadSkill set it.
  const skillLoadRef = useRef(false);

  // Clear turns immediately on conversation switch — skip only when the change
  // was triggered by a just-created conversation (ref is non-null and matches).
  const prevSelectedRef = useRef<string | null | undefined>(undefined);
  // biome-ignore lint/correctness/useExhaustiveDependencies: session.setInvokedSkill is a stable state setter
  useEffect(() => {
    if (prevSelectedRef.current !== undefined && prevSelectedRef.current !== selectedId) {
      const isJustCreated =
        conversationCreatedRef.current !== null && conversationCreatedRef.current === selectedId;
      const isSkillLoad = skillLoadRef.current;
      skillLoadRef.current = false;
      if (!isJustCreated) {
        rememberLeavingTurns();
        hydrateTurnsRef.current([]);
        // Moving away from the live session's conversation — allow the detail fetch
        // for the newly selected conversation.
        conversationCreatedRef.current = null;
        // A skill-load hint belongs to the conversation it was loaded for,
        // not the one just switched to — UNLESS this very
        // transition IS the skill-load's own openConv -> null clear
        // (isSkillLoad), in which case the hint handleLoadSkill just set
        // belongs to the new conversation being started and must survive.
        if (!isSkillLoad) {
          setSkillHint(null);
          // An invoked skill belongs to the conversation it was picked in.
          session.setInvokedSkill(null);
        }
      }
    }
    prevSelectedRef.current = selectedId;
  }, [selectedId]);

  // A conversation opened earlier in this session paints at once
  // from the cache - the turns the employee last saw, else the cached read's
  // messages - and nothing more: a cached `active_turn` is not followed and
  // nothing is subscribed from it. After the clear-on-switch effect above (same
  // pass), so the paint is what stays.
  const { syncDraft } = session;
  const cachedPaintId = detailFromCache && detail ? detail.id : null;
  useEffect(() => {
    if (cachedPaintId === null) return;
    const entry = peekCachedConversation(cachedPaintId);
    if (!entry) return;
    if (entry.turns) restoreTurnsRef.current(entry.turns);
    else hydrateTurnsRef.current(entry.detail.messages);
    hydratedForRef.current = cachedPaintId;
  }, [cachedPaintId]);

  // The server refused the re-read for good (gone or forbidden): clear what
  // the cache painted, exactly as a conversation that was never cached shows
  // nothing.
  useEffect(() => {
    if (detailGoneId === null) return;
    hydrateTurnsRef.current([]);
    hydratedForRef.current = null;
    // Nor does its saved draft stay on offer (part 2).
    syncDraft(detailGoneId, null);
  }, [detailGoneId, syncDraft]);

  // Hydrate turns when conversation detail loads: the fresh read only, never
  // the cached paint (it must not follow a cached `active_turn`), and only for
  // the conversation that is open.
  // biome-ignore lint/correctness/useExhaustiveDependencies: a read lands as a new detail; a change of the open id alone must not re-hydrate
  useEffect(() => {
    if (detail && !detailFromCache && detail.id === effectiveDetailId) {
      hydrateTurnsRef.current(detail.messages, detail.active_turn);
      hydratedForRef.current = detail.id;
      freshHydratedForRef.current = detail.id;
    }
  }, [detail, detailFromCache]);

  // The conversation's saved draft (part 2) rides on its read: the
  // cached paint and the fresh read alike hand it to the engine, which keeps it
  // (and the cache) in step after a save, a discard or a send.
  useEffect(() => {
    if (detail && detail.id === effectiveDetailId) syncDraft(detail.id, detail.draft);
  }, [detail, effectiveDetailId, syncDraft]);

  async function handleDelete(id: string) {
    await conversationsApi.deleteOne(id);
    dropComposerText(id);
    if (selectedId === id) {
      const remaining = conversationsApi.conversations.filter((c) => c.id !== id);
      setSelectedId(remaining.length > 0 ? remaining[0].id : null);
    }
  }

  // Per-group delete-all: the server keeps pinned conversations
  // and automation run logs; drop the open conversation when it was removed.
  async function handleDeleteGroup(key: string, expectedCount: number) {
    const result = await groupsApi.deleteGroup(key, expectedCount);
    void conversationsApi.refetch();
    for (const id of result?.deleted_ids ?? []) dropComposerText(id);
    if (result && selectedId !== null && result.deleted_ids.includes(selectedId)) {
      const remaining = conversationsApi.conversations.filter(
        (c) => !result.deleted_ids.includes(c.id)
      );
      setSelectedId(remaining.length > 0 ? remaining[0].id : null);
    }
  }

  function handleNew(opts?: { deletedElsewhere?: string }) {
    setSelectedId(null);
    if (opts?.deletedElsewhere) lastConversation.leftByRemoteDelete(opts.deletedElsewhere);
    else lastConversation.settle();
    rememberLeavingTurns();
    hydrateTurnsRef.current([]);
    // Start a genuinely fresh picker, not whatever was left selected from an
    // abandoned previous "New" click.
    session.setSelectedPersonaIds([]);
    // A skill-load hint belongs to the conversation it was loaded for, not
    // whatever comes next.
    setSkillHint(null);
    session.setInvokedSkill(null);
  }

  // "Load a skill": starts a new conversation
  // pinned to the skill's persona — a skill load is a new task, so a
  // mid-conversation click doesn't append to whatever is open — attaches
  // the skill to the composer as an invoked skill (the chip
  // the `/` picker sets; the first message runs it, one turn), and
  // surfaces the skill's "expects" hint when it set one.
  function handleLoadSkill(persona: EmployeePersona, skill: EmployeeSkill) {
    // With the open conversation already including this persona,
    // the skill loads INTO it - what the `/` picker does - and the composer's
    // text stays. `selectedId` does not change, so the [selectedId] effect
    // (which clears the chip and the hint on a switch) never runs.
    if (loadsInPlace(persona.id)) {
      // The chip names the persona the turn runs as: the first live-selected
      // persona offering the skill, as the `/` picker and the server resolve it.
      const runsAs = invocableSkills(
        skillsApi.skills,
        personasApi.personas,
        pickerSelectionIds
      ).find((r) => r.skill.id === skill.id)?.persona;
      session.setInvokedSkill({
        id: skill.id,
        displayName: skill.display_name,
        personaName: (runsAs ?? persona).name,
      });
      // Narrow window: fold the sidebar so the composer is usable; the
      // composer keeps focus, so the rail's `›` does not take it.
      collapseSidebarIfNarrow({ focusRail: false });
      setSkillHint(
        skill.expects ? { skillName: skill.display_name, expects: skill.expects } : null
      );
      // Focus after the render: from an in-panel screen the chat is still hidden now.
      requestAnimationFrame(() => {
        const ta = inputRef.current;
        if (ta) {
          ta.focus();
          ta.setSelectionRange(ta.value.length, ta.value.length);
        }
      });
      return;
    }
    if (selectedId !== null) {
      // A real conversation -> null transition is about to happen — tell
      // the [selectedId] effect above to skip wiping the hint set below on
      // this specific transition. Left false (its
      // default) when nothing is currently selected: setSelectedId(null)
      // is then a no-op and the effect never runs, so there's nothing to
      // protect against.
      skillLoadRef.current = true;
    }
    setSelectedId(null);
    // The person asked to type a skill: the composer keeps focus (below), so
    // the rail's `›` does not take it.
    collapseSidebarIfNarrow({ focusRail: false });
    rememberLeavingTurns();
    hydrateTurnsRef.current([]);
    session.setSelectedPersonaIds([persona.id]);
    session.setInvokedSkill({
      id: skill.id,
      displayName: skill.display_name,
      personaName: persona.name,
    });
    // New chat starts empty for the skill: drop its kept text, not the one
    // of the conversation being left.
    setInputText("", null);
    setSkillHint(skill.expects ? { skillName: skill.display_name, expects: skill.expects } : null);
    requestAnimationFrame(() => {
      const ta = inputRef.current;
      if (ta) {
        ta.focus();
        ta.setSelectionRange(ta.value.length, ta.value.length);
      }
    });
  }

  // "+" on a persona card's Recent conversations: a new chat with
  // that persona alone selected (the picker is re-seeded by `handleNew`, then set).
  function newChatWithPersona(persona: EmployeePersona) {
    handleNew();
    session.setSelectedPersonaIds([persona.id]);
    collapseSidebarIfNarrow({ focusRail: false });
    requestAnimationFrame(() => inputRef.current?.focus());
  }

  function handleTogglePersona(personaId: string) {
    setSelectedPersonaIds((prev) =>
      prev.includes(personaId) ? prev.filter((id) => id !== personaId) : [...prev, personaId]
    );
  }

  // "Branch into new conversation" — copies one automation run's
  // messages out of the currently-viewed conversation into a new, ordinary
  // conversation the caller owns, then navigates there. No ceiling/RBAC code
  // needed here: the read-only autonomy ceiling is set only by the automation
  // runner around a scheduled run, never by interactive chat, so the branched
  // conversation is automatically an ordinary full-RBAC conversation.
  const [branchingRunId, setBranchingRunId] = useState<string | null>(null);
  async function handleBranchRun(runId: string) {
    if (!session.readyClient || selectedId === null) return;
    setBranchingRunId(runId);
    try {
      const result = await session.readyClient.branchFromRun({
        source_conversation_id: selectedId,
        automation_run_id: runId,
      });
      await conversationsApi.refetch();
      setSelectedId(result.conversation_id);
    } catch {
      // Swallow — the button just stops spinning and the user can retry.
    } finally {
      setBranchingRunId(null);
    }
  }

  // "Branch" under an answer: fork the open conversation at that stored answer
  // (every message up to and including it, same personas, copied attachments),
  // then open the new conversation. Resolves to a message when it failed, which the
  // answer's menu shows. A conversation just created in this session has no
  // `selectedId` yet; its id is the one the engine reported.
  async function handleBranchAnswer(messageId: string): Promise<string | undefined> {
    const sourceId = selectedId ?? conversationCreatedRef.current;
    if (!session.readyClient || sourceId === null) return "Could not branch this answer.";
    try {
      const result = await session.readyClient.branchFromAnswer(sourceId, messageId);
      await conversationsApi.refetch();
      setSelectedId(result.conversation_id);
      return undefined;
    } catch (e) {
      return e instanceof ApiError && e.status === 409
        ? "This answer cannot be branched."
        : "Could not branch this answer.";
    }
  }

  // The Answer check under an answer: run it (the call returns once the review is stored) and
  // read an answer's state. The conversation is the open one, or the one just created.
  async function handleCheckAnswer(messageId: string): Promise<AnswerCheckOut> {
    const sourceId = selectedId ?? conversationCreatedRef.current;
    if (!session.readyClient || sourceId === null) throw new Error("No open conversation");
    return session.readyClient.checkAnswer(sourceId, messageId);
  }
  async function handleReadAnswerCheck(messageId: string): Promise<AnswerCheckOut | null> {
    const sourceId = selectedId ?? conversationCreatedRef.current;
    if (!session.readyClient || sourceId === null) return null;
    return session.readyClient.readAnswerCheck(sourceId, messageId);
  }

  // On a narrow window, choosing a conversation (or + New) from
  // the sidebar folds it to the rail so the thread is what's on screen. The
  // width is read now, at the moment of choosing. Session-local: the stored
  // `sidebarCollapsed` setting is deliberately not written, so the next load
  // follows the user's own choice (or the width rule) as before. Focus goes to
  // the rail's `›` rather than the composer: the composer would raise a phone's
  // keyboard over the thread the person just opened to read.
  function collapseSidebarIfNarrow({ focusRail = true } = {}) {
    if (!isNarrowWindow()) return;
    setSidebarCollapsed(true);
    if (focusRail) setFocusRailToggle(true);
  }

  function selectFromSidebar(id: string) {
    setSelectedId(id);
    collapseSidebarIfNarrow();
  }

  function newFromSidebar() {
    handleNew();
    collapseSidebarIfNarrow();
  }

  // ---- the panel and its leave guard ----

  function openPanel(next: ChatPanel) {
    panelDirtyRef.current = false;
    // A save that finishes while the confirm is up closes the screen: the
    // confirm has nothing left to ask about.
    setPendingLeave(null);
    setPanel(next);
    setPanelKey((k) => k + 1);
  }

  /** Back to the conversation, which was never unmounted (see the chat wrapper below). */
  function closePanel() {
    openPanel({ kind: "chat" });
  }

  /**
   * THE guard: every way out of the open screen (a conversation, New chat,
   * another screen, a settings-menu item, the screen's own Back and Escape)
   * goes through here. Clean: go at once. Dirty: ask first. While the confirm
   * is up a second request is ignored (a second click behind it; the confirm's
   * own Escape stops at its capture listener and never reaches the screens).
   */
  function requestLeave(go: () => void) {
    if (pendingLeave !== null) return;
    if (panelDirtyRef.current) {
      setPendingLeave({ go });
      return;
    }
    go();
  }

  /** Opens a screen (from the sidebar or the settings menu) in the panel. */
  function requestOpenScreen(next: ChatPanel) {
    requestLeave(() => {
      openPanel(next);
      collapseSidebarIfNarrow();
    });
  }

  /** Leaves the screen for the conversation view, then runs `then` (a selection, a New chat). */
  function requestShowChat(then: () => void) {
    requestLeave(() => {
      closePanel();
      then();
    });
  }

  // On a narrow window the toggle is session-only: a phone
  // always starts collapsed, so a stored choice made there would only fight
  // that rule (and leak to the same browser's desktop width).
  function toggleSidebar() {
    const narrow = isNarrowWindow();
    setSidebarCollapsed((prev) => {
      const next = !prev;
      if (!narrow) setSetting("sidebarCollapsed", next);
      return next;
    });
  }

  const {
    turns,
    suggestedPrompt,
    systemNotes,
    summaryVersion,
    loadSummary,
    inputText,
    setInputText,
    attachments,
    removeAttachment,
    selectedPersonaIds,
    setSelectedPersonaIds,
    conversationPersonas,
    detailedView,
    setDetailedView,
    debugView,
    setDebugView,
    wsStatus,
    disconnectReason,
    manualReconnect,
    appDisplayName,
    welcomeMessage,
    me,
    canSend,
    canStop,
    stopTurn,
    showToggle,
    handleSend,
    handleKeyDown,
    handleInlineConnect,
    submitCredential,
    dismissCredentialPrompt,
    answerToolLimitPrompt,
    answerUserChoice,
    revealSecret,
    dismissSecret,
    acceptSaveAs,
    dismissSaveAs,
    endLiveView,
    respondToolConfirm,
    answerToolConfirmFor,
    stopTurnFor,
    retryTurn,
    resumeTurn,
    continueTurn,
    pending,
    sendCount,
    stick,
    inputRef,
    popupCountRef,
    addFiles,
    retryUpload,
    revalidateAttachments,
    attachmentError,
  } = session;

  // Phone and desktop notifications: this page tells the server which conversation it shows and
  // whether it is visible (a device looking at a conversation is not notified of it), and a tapped
  // notification opens its conversation, here or in a page opened on `/?conversation=<id>`.
  usePushPresence({
    push: adapter.push,
    enabled: me?.push_notifications_enabled !== false,
    socketOpen: wsStatus === "open",
    conversationId: selectedId,
    onScreen: panel.kind === "chat",
    send: session.sendPresence,
    version: pushVersion,
  });
  useForgetStaleDevice(session.readyClient, adapter.push);
  useOpenConversationRequests((conversationId) =>
    requestShowChat(() => setSelectedId(conversationId))
  );

  // Every conversation runs under at least one of
  // the caller's connected personas — there is no "automatic" mode. A caller
  // connected to exactly one persona has no real choice, so a NEW
  // conversation starts with it selected (re-applied after every "New"
  // since `conversation_created` clears the pending selection).
  // biome-ignore lint/correctness/useExhaustiveDependencies: setSelectedPersonaIds is a stable state setter
  useEffect(() => {
    if (selectedId !== null || selectedPersonaIds.length > 0) return;
    const preset = defaultPersonaSelection(personasApi.personas);
    if (preset.length > 0) setSelectedPersonaIds(preset);
  }, [selectedId, selectedPersonaIds.length, personasApi.personas]);

  // A new conversation's first message cannot be sent until a persona is
  // selected (the server would refuse it with `persona_required`).
  const personaSelectionMissing = isPersonaSelectionMissing(selectedId, selectedPersonaIds);
  // An EXISTING conversation with no persona the caller can still reach
  // (never had one, or every one dropped out) cannot take a message — the
  // server refuses it before storing anything — so the composer is disabled
  // with an inline notice. Unknown (null) until the
  // selection is known: the just-created conversation's frame, or its
  // loaded ConversationDetail.
  const openConversationPersonas =
    selectedId === null
      ? undefined
      : conversationCreatedRef.current === selectedId
        ? conversationPersonas
        : detail && detail.id === selectedId
          ? (detail.personas ?? [])
          : undefined;
  // An automation's monitoring conversation is read only — its own notice,
  // no re-pick. Known only from the loaded detail.
  const openConversationIsMonitoring =
    selectedId !== null && detail?.id === selectedId && detail.is_monitoring === true;
  const personaBlock = conversationPersonaBlock(
    selectedId,
    openConversationPersonas,
    openConversationIsMonitoring
  );
  const personaBlockNotice = personaBlock ? conversationPersonaBlockNotice(personaBlock) : null;
  // Two gates: attaching and sending need a free turn (`canSend`);
  // typing only needs a live socket and an unblocked conversation, so the next
  // message can be drafted while a turn is still running.
  const composerEnabled = canSend && personaBlock === null;
  const inputEnabled = wsStatus === "open" && personaBlock === null;
  // Named for what Send needs; "draft" is reserved for kept composer text.
  const hasContent = inputText.trim().length > 0 || attachments.length > 0;
  // Any send clears the offer; the next suggestion is a new one, so a dismissal ends with it.
  useEffect(() => {
    if (suggestedPrompt === null || suggestedPrompt === undefined) setDismissedSuggestion(null);
  }, [suggestedPrompt]);
  // The answer's suggested next message, shown as the empty
  // composer's ghost text. Tab or → puts it into the field; typing replaces it.
  // Accepting never sends.
  // Not while no persona is chosen (that placeholder wins) or files are
  // attached (matches mobile), and not once dismissed with Escape.
  const suggestion =
    suggestedPrompt &&
    composerEnabled &&
    !personaSelectionMissing &&
    attachments.length === 0 &&
    inputText === "" &&
    dismissedSuggestion !== suggestedPrompt
      ? suggestedPrompt
      : null;
  // The ghost as shown: cut to one line that fits the field (visual only).
  // The message area, kept at its end while the composer grows.
  const threadRef = stick.threadRef;
  useAutoGrowTextarea(inputRef, inputText, threadRef);
  // A failed Undo hands the text back to the composer: focus follows it.
  const draftFocus = session.draftFocus;
  // biome-ignore lint/correctness/useExhaustiveDependencies: the request counter is the trigger
  useEffect(() => {
    if (draftFocus?.target !== "composer") return;
    const active = document.activeElement;
    if (!active || active === document.body) inputRef.current?.focus();
    session.clearDraftFocus();
  }, [draftFocus]);
  const fittedSuggestion = useFittedPlaceholder(inputRef, suggestion);
  // A file still uploading (or that failed) holds the send back.
  const attachmentsReady = attachments.every((a) => a.state === "ready");
  // A conversation painted from the cache is re-read in the
  // background; its persona and file gating is only known from that read, so
  // nothing is sent (Send, Enter, Retry, Continue) until it lands. Typing and
  // attaching stay open.
  const sendHeld = detailFromCache;
  const sendHeldText = sendHeldReason(detailRefreshFailing);
  const sendEnabled =
    composerEnabled && !personaSelectionMissing && hasContent && attachmentsReady && !sendHeld;

  // What the composer accepts, from the server's own flags:
  // the open conversation's detail; the just-created conversation's persona
  // chips; or, before one exists, the personas selected for its first turn.
  const filesJustCreated = selectedId !== null && conversationCreatedRef.current === selectedId;
  const filePolicy = sandboxFilePolicy({
    detail: selectedId !== null && !filesJustCreated && detail?.id === selectedId ? detail : null,
    conversationPersonaIds: filesJustCreated ? conversationPersonas.map((p) => p.id) : null,
    selectedPersonaIds,
    personas: personasApi.personas,
  });
  const fileActions = useFileActions(session.readyClient, selectedId);
  const readyClient = session.readyClient;
  const openLiveView = useMemo(
    () =>
      readyClient
        ? (handle: string, signal: AbortSignal) => readyClient.openLiveView(handle, signal)
        : undefined,
    [readyClient]
  );
  // Files already attached are re-checked when the policy changes (a
  // sandbox-only file fails once no environment persona is in play).
  // biome-ignore lint/correctness/useExhaustiveDependencies: revalidateAttachments is the engine's stable-by-behaviour function
  useEffect(() => {
    revalidateAttachments(filePolicy);
  }, [filePolicy.accepts, filePolicy.maxBytes]);

  // The `/` skill picker: open while the composer
  // holds a `/command` (no whitespace yet), over the skills the
  // conversation's selected personas offer — each under the first selected
  // persona offering it, as the server resolves the invocation.
  const pickerSelectionIds: string[] =
    selectedId === null
      ? selectedPersonaIds
      : conversationCreatedRef.current === selectedId
        ? conversationPersonas.map((p) => p.id)
        : (detail?.personas ?? []).filter((p) => p.available !== false).map((p) => p.id);
  // "Save as draft" (part 2): only in an open conversation (New
  // chat's text is kept in this browser already), only with text to save.
  const canSaveDraft = selectedId !== null && inputText.trim().length > 0;
  const pickerQuery = slashQuery(inputText);
  const pickerOpen = pickerQuery !== null && inputEnabled && pickerDismissedFor !== inputText;
  const pickerRows: InvocableSkill[] = pickerOpen
    ? filterInvocable(
        invocableSkills(skillsApi.skills, personasApi.personas, pickerSelectionIds),
        pickerQuery ?? ""
      )
    : [];
  const pickerActive = Math.min(pickerIndex, Math.max(pickerRows.length - 1, 0));

  // The composer's prompt history: the ↑/↓ walk and the Ctrl/Cmd+K list,
  // scoped to the personas selected now; a recalled skill comes back as a chip only
  // when the `/` picker's own rows still offer it.
  const promptHistory = useComposerPromptHistory({
    history: usePromptHistory(session.readyClient, pickerSelectionIds),
    textareaRef: inputRef,
    inputText,
    setInputText,
    invokedSkill: session.invokedSkill,
    setInvokedSkill: session.setInvokedSkill,
    invocable: invocableSkills(skillsApi.skills, personasApi.personas, pickerSelectionIds),
    enabled: composerEnabled && !personaSelectionMissing,
  });
  const endPromptWalk = promptHistory.endWalk;
  // biome-ignore lint/correctness/useExhaustiveDependencies: a switch of conversation ends a walk
  useEffect(() => {
    endPromptWalk();
  }, [selectedId]);

  // "Improve my prompt": offered only when an admin has set its model list, and only with text
  // in the box. One call on the draft; the suggestion waits in a panel, and the draft changes
  // only through Use (with Undo until the next send). A rewrite is no sent prompt: the ↑
  // walk ends, and nothing is stored.
  const canImprovePrompt =
    session.me?.can_improve_prompt === true &&
    readyClient !== null &&
    inputEnabled &&
    inputText.trim().length > 0;
  const improve = useImprovePrompt((draft) => {
    if (!readyClient) return Promise.reject(new Error("not ready"));
    const skillId = session.invokedSkill?.id;
    return readyClient.improvePrompt({
      draft,
      // An open conversation brings its own selection; only a new chat sends the one chosen.
      persona_ids: selectedId === null ? selectedPersonaIds : [],
      ...(selectedId !== null ? { conversation_id: selectedId } : {}),
      ...(skillId ? { skill_id: skillId } : {}),
      files: attachments.map((a) => ({ name: a.name, media_type: a.media_type, size: a.size })),
    });
  });
  const closeImprove = improve.close;
  const clearImproveUndo = improve.clearUndo;
  // biome-ignore lint/correctness/useExhaustiveDependencies: a switch of conversation or a send ends the panel and its Undo
  useEffect(() => {
    closeImprove();
    clearImproveUndo();
  }, [selectedId, sendCount]);
  function keepMine() {
    closeImprove();
    inputRef.current?.focus();
  }
  function applyRewrite(rewrite: string) {
    improve.rememberUndo(inputText);
    endPromptWalk();
    setInputText(rewrite);
    setPickerDismissedFor(null);
    closeImprove();
    inputRef.current?.focus();
  }
  function undoRewrite() {
    if (improve.undoText === null) return;
    endPromptWalk();
    setInputText(improve.undoText);
    clearImproveUndo();
    inputRef.current?.focus();
  }

  function pickSkill(row: InvocableSkill) {
    session.setInvokedSkill({
      id: row.skill.id,
      displayName: row.skill.display_name,
      personaName: row.persona.name,
    });
    setInputText("");
    setPickerIndex(0);
    inputRef.current?.focus();
  }

  function handleComposerKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    // Ctrl/Cmd+S saves the text as a draft (part 2) - never the
    // browser's "save page" dialog.
    if (
      (e.ctrlKey || e.metaKey) &&
      !e.altKey &&
      !e.shiftKey &&
      e.key.toLowerCase() === "s" &&
      !e.nativeEvent.isComposing
    ) {
      e.preventDefault();
      if (canSaveDraft) void session.saveDraft();
      return;
    }
    // Ctrl/Cmd+K opens the prompt history - never the browser's own Ctrl+K.
    if (
      (e.ctrlKey || e.metaKey) &&
      !e.altKey &&
      !e.shiftKey &&
      e.key.toLowerCase() === "k" &&
      !e.nativeEvent.isComposing
    ) {
      e.preventDefault();
      promptHistory.openPanel();
      return;
    }
    if (pickerOpen) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (pickerRows.length > 0) {
          const step = e.key === "ArrowDown" ? 1 : -1;
          setPickerIndex((pickerActive + step + pickerRows.length) % pickerRows.length);
        }
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const row = pickerRows[pickerActive];
        if (row) pickSkill(row);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setPickerDismissedFor(inputText);
        return;
      }
    }
    if (suggestion !== null && e.key === "Escape") {
      // Dismiss the ghost for the rest of this offer (until the next suggestion).
      setDismissedSuggestion(suggestion);
      return;
    }
    if (
      suggestion !== null &&
      (e.key === "Tab" || e.key === "ArrowRight") &&
      !e.shiftKey &&
      !e.altKey &&
      !e.ctrlKey &&
      !e.metaKey &&
      !e.nativeEvent.isComposing
    ) {
      e.preventDefault();
      endPromptWalk();
      setInputText(suggestion);
      return;
    }
    // The prompt history walk comes last: the `/` picker owns ↑/↓ while open
    // (above), the suggestion ghost owns Tab/→/Escape, and the walk takes ↑/↓ only with the
    // caret on the first/last line, so a multi-line message keeps its own line navigation.
    if (!pickerOpen && promptHistory.handleWalkKey(e)) return;
    // Plain Enter is ignored (it neither sends nor adds a line break) while
    // nothing can be sent: no persona selected, a persona block, or a turn in
    // flight. Shift+Enter still inserts a newline.
    if (
      (personaSelectionMissing || personaBlock || !canSend || sendHeld) &&
      e.key === "Enter" &&
      !e.shiftKey
    ) {
      e.preventDefault();
      return;
    }
    // Sending ends a walk.
    if (e.key === "Enter" && !e.shiftKey) endPromptWalk();
    handleKeyDown(e);
  }

  async function handlePickLocalFile() {
    if (!adapter.pickLocalFile) return;
    const filePath = await adapter.pickLocalFile();
    if (!filePath) return;
    // Insert the absolute path into the composer. If there is already text, add a
    // leading space so the path doesn't run into the existing content.
    const prefix = inputText.length > 0 && !inputText.endsWith(" ") ? " " : "";
    const newText = inputText + prefix + filePath;
    setInputText(newText);
    // Move focus back to the textarea so the user can continue typing.
    requestAnimationFrame(() => {
      const ta = inputRef.current;
      if (ta) {
        ta.focus();
        ta.setSelectionRange(newText.length, newText.length);
      }
    });
  }

  // The sidebar beside an open screen is live: a change made on
  // the screen shows in its Running rows and counts at once.
  function refetchAutomationState() {
    dashboardApi.noteChange();
    void personasApi.refetch({ silent: true });
    void deliveriesApi.refetch();
  }

  // The screens that open in the chat column's main panel (they
  // used to replace the whole layout, sidebar included). Each reports unsaved
  // edits through `onDirtyChange`, and each way out goes through `requestLeave`.
  // Without a ready client there is nothing for a screen to talk to: the
  // conversation view stays.
  const screenClient = panel.kind === "chat" ? null : session.readyClient;
  const showingScreen = screenClient !== null;

  // Opening a conversation shows its end in the first painted
  // frame (a layout effect, no animation); a just-created conversation getting
  // its id mid-turn is the same conversation and keeps the reader's place.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the open conversation re-runs this
  useLayoutEffect(() => {
    if (conversationCreatedRef.current !== null && conversationCreatedRef.current === selectedId) {
      return;
    }
    stick.openConversation();
  }, [selectedId]);
  // Back to chat from a screen keeps the position that was there (the
  // conversation stays mounted underneath), or the end if it was at the end.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of showingScreen re-runs this
  useLayoutEffect(() => {
    if (showingScreen) stick.leave();
    else stick.restore();
  }, [showingScreen]);
  // Decisions 2026-12-06: a pending question card is scrolled into view and
  // focused (its container) on open, and on a live pause unless the employee is typing.
  usePendingCardFocus({
    selectedId,
    turns,
    loaded: freshHydratedForRef.current === selectedId,
    createdRef: conversationCreatedRef,
    suspended: showingScreen,
    sendCount,
    focusIsTaken: focusIsOnAControl,
    focus: () => {
      const card = latestQuestionCard(threadRef.current);
      if (!card) return false;
      stick.focusKeepingPin(card);
    },
  });
  const dashboardModel = deriveDashboard(dashboardApi.data, personasApi.personas);
  function openDashboardItem(item: DashboardItem) {
    const automationKinds = [
      "automation_approval",
      "automation_error",
      "automation_reconsent",
      "scheduled",
      "run",
      "run_running",
    ];
    if (automationKinds.includes(item.kind) && item.automationId) {
      const automationId = item.automationId;
      requestOpenScreen({ kind: "automationInstance", automationId });
    } else if (item.conversationId) {
      const id = item.conversationId;
      requestShowChat(() => selectFromSidebar(id));
    }
  }
  let panelScreen: React.ReactNode = null;
  if (screenClient && panel.kind === "automations") {
    // Automations is a first-class destination, reached from the
    // settings menu; "Back to chat" inside it, and Escape, leave through the guard.
    panelScreen = (
      <AutomationsScreen
        key={panelKey}
        client={screenClient}
        initialShowNew={panel.newPersona !== null}
        initialPersonaId={panel.newPersona?.id ?? null}
        initialOpenAutomationId={panel.openAutomationId ?? null}
        // Back from a composer an automation page's Edit opened
        // returns to that page (remounted, so a saved change shows).
        onBackFromInitialAutomation={() => {
          const id = panel.openAutomationId;
          if (id) openPanel({ kind: "automationInstance", automationId: id });
        }}
        onDirtyChange={handlePanelDirtyChange}
        onAutomationsChanged={refetchAutomationState}
        // A pause/resume/delete made inside
        // AutomationsScreen must not leave a stale Running row (or a stale
        // "· N automations" count) behind on the Workforce sidebar's
        // persona card once the caller backs out here — usePersonas/
        // useDeliveries (packages/chat-core) fetch exactly once, on
        // mount, and nothing else in this file ever called their refetch.
        onClose={() =>
          requestLeave(() => {
            closePanel();
            void personasApi.refetch();
            void deliveriesApi.refetch();
          })
        }
        // A "Run now" produces a delivery too — refetch both, not just the
        // conversation list (without this, the run's
        // conversation appears under the sidebar's "Automations" group but
        // never gains a matching delivery). The refetch
        // must wait for the run to actually settle (the
        // automation_run_deliveries row is written well after the 202
        // Accepted response) — poll first, refetch only once terminal.
        onRunSettled={(id, startedAfter) => {
          void (async () => {
            const settled = await pollAutomationRunUntilTerminal(screenClient, id, startedAfter);
            if (!settled) return;
            void conversationsApi.refetch();
            void deliveriesApi.refetch();
            // The sidebar is live while this screen is open, so
            // the expanded persona card's History section is refetched too.
            setHistoryRefreshToken((n) => n + 1);
          })();
        }}
      />
    );
  } else if (screenClient && panel.kind === "automationNew") {
    // The "+ New
    // automation" entrypoint's own destination: a blueprint strip (enable
    // flow) or "build your own" (bridges into AutomationsScreen's existing
    // composer-creation flow — one composer, two hosts).
    const newPersona = panel.persona;
    panelScreen = (
      <AutomationNewScreen
        key={panelKey}
        client={screenClient}
        persona={newPersona}
        onClose={() => requestLeave(closePanel)}
        onBuildOwn={() => openPanel({ kind: "automations", newPersona })}
        onEnabled={(automation) => {
          openPanel({ kind: "automationInstance", automationId: automation.blueprint_id });
          void personasApi.refetch();
        }}
        onOpenExisting={(blueprintId) =>
          openPanel({ kind: "automationInstance", automationId: blueprintId })
        }
      />
    );
  } else if (screenClient && panel.kind === "automationInstance") {
    // Instance detail,
    // reached from the Workforce sidebar's Running row, `DeliveryThreadStrip`'s
    // "view automation" bridge, or straight from enabling a blueprint above.
    panelScreen = (
      <AutomationInstanceScreen
        key={panelKey}
        client={screenClient}
        automationId={panel.automationId}
        onDirtyChange={handlePanelDirtyChange}
        onAutomationsChanged={refetchAutomationState}
        onClose={() =>
          requestLeave(() => {
            closePanel();
            void personasApi.refetch();
            void deliveriesApi.refetch();
          })
        }
        onOpenThread={(conversationId) => requestShowChat(() => selectFromSidebar(conversationId))}
        onEditPrivate={() =>
          requestLeave(() =>
            openPanel({
              kind: "automations",
              newPersona: null,
              openAutomationId: panel.automationId,
            })
          )
        }
        onDeleted={() => {
          closePanel();
          void personasApi.refetch();
          void deliveriesApi.refetch();
        }}
        onRunSettled={() => {
          void deliveriesApi.refetch();
          void conversationsApi.refetch();
          // The sidebar is live while this screen is open: the
          // run's persona card History section is refetched too.
          setHistoryRefreshToken((n) => n + 1);
        }}
      />
    );
  } else if (screenClient && panel.kind === "dashboard") {
    // The Dashboard: one picture across every persona. Each item opens its
    // conversation or automation page; Stop and Approve / Decline go over the
    // chat socket exactly as in the conversation.
    panelScreen = (
      <DashboardScreen
        key={panelKey}
        model={dashboardModel}
        loading={dashboardApi.loading}
        personas={personasApi.personas}
        canAct={wsStatus === "open"}
        onClose={() => requestLeave(closePanel)}
        onOpen={openDashboardItem}
        onStop={stopTurnFor}
        onAnswerConfirm={answerToolConfirmFor}
      />
    );
  } else if (screenClient && panel.kind === "teach") {
    // "Teach a skill" — the personal skill's
    // create/edit composer; the card it was opened from stays expanded, as the
    // sidebar never leaves.
    panelScreen = (
      <TeachSkillScreen
        key={panelKey}
        client={screenClient}
        persona={panel.persona}
        editingSkill={panel.editingSkill}
        onDirtyChange={handlePanelDirtyChange}
        onClose={() => requestLeave(closePanel)}
        onSaved={() => {
          closePanel();
          void skillsApi.refetch();
          // A taught skill lives on the persona it was taught
          // on (its home persona), so the skill list refetch above puts it
          // under that card and in the `/` picker whenever the persona is
          // selected. The persona list is refetched too: the card's
          // `skill_count` changes with every create/delete.
          void personasApi.refetch();
        }}
      />
    );
  }

  // The persona(s) pinned/scoped on the currently open (or being-composed)
  // conversation, in priority order — the same three-state precedence as
  // `openConversationPersonas` and `pickerSelectionIds`. Used to
  // default-expand the matching persona in the Workforce sidebar's
  // Personas section ("which persona is
  // expanded"): the first of the selection, else none expanded.
  const currentConversationPersonaIds: string[] =
    selectedId === null
      ? selectedPersonaIds
      : conversationCreatedRef.current === selectedId
        ? conversationPersonas.map((p) => p.id)
        : (detail?.personas ?? []).map((p) => p.id);
  const defaultExpandedPersonaId = currentConversationPersonaIds[0] ?? null;
  // The personas of the OPEN conversation (none when none is
  // open) - a skill click on one of their cards loads in place.
  const openConversationPersonaIds: string[] = selectedId === null ? [] : pickerSelectionIds;
  function loadsInPlace(personaId: string): boolean {
    return openConversationPersonaIds.includes(personaId);
  }

  // The conversation rows' ⋯ menu offers "Usage" only to a user the
  // server lets see usage (`/api/me`'s effective `usage` boxes: Tokens or Cost; Model alone
  // only adds the model names to each answer's line). `?.` because a backend
  // from before the usage field does not send `usage` at all.
  const canSeeUsage = Boolean(me?.usage?.tokens || me?.usage?.cost);
  const usageEntry = canSeeUsage ? { open: setUsageForId } : null;

  // The delivery this open conversation IS —
  // matched against the already-fetched deliveries list by conversation id,
  // never a separate fetch (every field the strip below needs already
  // rides on `AutomationDeliveryOut`). `undefined` for every ordinary
  // conversation and for the automation's own always-on monitoring thread
  // (neither appears in this list — see `list_recent_deliveries`'s own
  // docstring), in which case no strip renders at all.
  const currentDelivery = deliveriesApi.deliveries.find((d) => d.conversation_id === selectedId);
  const currentDeliveryPersona = currentDelivery
    ? personasApi.personas.find((p) => p.id === currentDelivery.persona_id)
    : undefined;

  return (
    <div
      style={{
        display: "flex",
        height: "100%",
        background: "var(--color-ink)",
        overflow: "hidden",
      }}
    >
      <ConversationUsageContext.Provider value={usageEntry}>
        <ConversationsSidebar
          conversationGroups={{
            groups: groupsApi.groups,
            loading: groupsApi.loading,
            expanded: groupsApi.expanded,
            loadingMore: groupsApi.loadingMore,
            onExpand: (key) => void groupsApi.expand(key),
            onCollapse: groupsApi.collapse,
            onLoadMore: (key) => void groupsApi.loadMore(key),
            onRefresh: groupsApi.refetch,
          }}
          selectedId={selectedId}
          onSelect={(id) => requestShowChat(() => selectFromSidebar(id))}
          onNew={() => requestShowChat(newFromSidebar)}
          onDelete={(id) => void handleDelete(id)}
          onDeleteGroup={handleDeleteGroup}
          onTogglePin={(id, pinned) => void conversationsApi.setPinned(id, pinned)}
          onRename={async (id, title) => {
            groupsApi.setTitleLocal(id, title);
            try {
              await conversationsApi.rename(id, title);
            } catch (err) {
              void groupsApi.refetch();
              throw err;
            }
          }}
          collapsed={sidebarCollapsed}
          onToggleCollapse={toggleSidebar}
          railToggleRef={railToggleRef}
          personas={personasApi.personas}
          skills={skillsApi.skills}
          skillsLoading={skillsApi.loading}
          defaultExpandedPersonaId={defaultExpandedPersonaId}
          showTools={me?.can_debug === true && debugView}
          workforceOpen={workforceOpen}
          openConversationPersonaIds={openConversationPersonaIds}
          onLoadSkill={(persona, skill) => requestShowChat(() => handleLoadSkill(persona, skill))}
          onTeachSkill={(persona, editingSkill) =>
            requestOpenScreen({ kind: "teach", persona, editingSkill })
          }
          // The Automations + opens the creation screen on this persona; the Recent conversations + starts
          // a new chat with it alone. Both leave through the guard.
          onNewAutomation={(persona) =>
            requestOpenScreen({
              kind: "automationNew",
              persona: { id: persona.id, name: persona.name },
            })
          }
          onNewChat={(persona) => requestShowChat(() => newChatWithPersona(persona))}
          // An automation's name ALWAYS opens its own page. Its
          // result threads are rows of their own under it (they open through
          // `onOpenHistoryConversation`), so a click on the name never looks
          // like nothing happened when its thread is already the open one.
          onOpenAutomation={(_persona, automation) => {
            requestOpenScreen({
              kind: "automationInstance",
              automationId: automation.blueprint_id,
            });
          }}
          client={session.readyClient}
          historyRefreshToken={historyRefreshToken}
          onOpenHistoryConversation={(id) => requestShowChat(() => selectFromSidebar(id))}
          dashboardActive={panel.kind === "dashboard"}
          dashboardNeedsCount={dashboardModel.needsCount}
          dashboardCountsCut={dashboardModel.countsCut}
          onOpenDashboard={() => {
            requestOpenScreen({ kind: "dashboard" });
            // Fresh on open: the read, and the persona list the automation sections use.
            void dashboardApi.refetch();
            void personasApi.refetch({ silent: true });
          }}
        />
      </ConversationUsageContext.Provider>

      {/* ── Chat column ─────────────────────────────────────── */}
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          flex: 1,
          minWidth: 0,
          overflow: "hidden",
          position: "relative",
        }}
      >
        {/* ── Top bar ─────────────────────────────────────────── */}
        <div
          style={
            {
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              padding: "0 16px",
              height: TOP_BAR_HEIGHT,
              borderBottom: "1px solid var(--color-border-dark)",
              flexShrink: 0,
              WebkitAppRegion: "drag",
            } as unknown as React.CSSProperties
          }
        >
          <span
            style={{
              fontSize: 11,
              fontFamily: "var(--font-mono)",
              fontWeight: 500,
              letterSpacing: "0.15em",
              color: "var(--color-accent-text)",
              textTransform: "uppercase",
              // Phone width: the brand gives way (ellipsis, down to nothing)
              // before it can run into the switches at its right.
              flex: "1 1 0",
              minWidth: 0,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {appDisplayName}
          </span>

          <div
            style={
              {
                display: "flex",
                alignItems: "center",
                gap: 12,
                flexShrink: 0,
                WebkitAppRegion: "no-drag",
              } as unknown as React.CSSProperties
            }
          >
            {me?.can_debug && (
              <HeaderSwitch
                label="DEBUG"
                on={debugView}
                onToggle={() => setDebugView((v) => !v)}
                tone="debug"
              />
            )}

            {showToggle && (
              <HeaderSwitch
                label="DETAILED"
                on={detailedView}
                onToggle={() => setDetailedView((v) => !v)}
              />
            )}

            <UserBadge
              displayName={me?.display_name}
              email={me?.email}
              badgeRef={badgeRef}
              onClick={() => setSettingsMenuOpen((v) => !v)}
            />

            {/* WS status dot */}
            <div
              title={wsStatus}
              style={{
                width: 6,
                height: 6,
                background:
                  wsStatus === "open"
                    ? "var(--color-success)"
                    : wsStatus === "connecting"
                      ? "var(--color-warm-authority)"
                      : "var(--color-error)",
                flexShrink: 0,
              }}
            />
          </div>
        </div>

        {/* ── Settings menu (anchored to user badge) ──────────── */}
        {settingsMenuOpen &&
          (() => {
            const menuItems: SettingsMenuItem[] = [
              {
                id: "tokens",
                label: "Tokens",
                onClick: () => {
                  void tokensApi.refetch();
                  setTokensOpen(true);
                },
              },
              {
                id: "tool-asks",
                label: TOOL_ASK_GRANTS_TITLE,
                onClick: () => {
                  setSettingsMenuOpen(false);
                  setToolAsksOpen(true);
                },
              },
              ...(adapter.push && me?.push_notifications_enabled !== false
                ? [
                    {
                      id: "notifications",
                      label: NOTIFICATIONS_TITLE,
                      onClick: () => {
                        setSettingsMenuOpen(false);
                        setNotificationsOpen(true);
                      },
                    },
                  ]
                : []),
              {
                id: "automations",
                label: "Automations",
                onClick: () => {
                  setSettingsMenuOpen(false);
                  requestOpenScreen({ kind: "automations", newPersona: null });
                },
              },
              {
                id: "sign-out",
                label: "Sign out",
                onClick: () => {
                  setSettingsMenuOpen(false);
                  requestLeave(() => {
                    // This device's notifications go off first (the call needs the session).
                    // A sign-out that fails leaves the screen, and its unsaved
                    // flag, as they were.
                    void signOutForgettingDevice(session.readyClient, adapter.push, () =>
                      session.signOut()
                    ).catch(() => {});
                  });
                },
              },
            ];
            return (
              <SettingsMenu
                items={menuItems}
                theme={themeStore}
                anchorRef={badgeRef}
                onClose={() => setSettingsMenuOpen(false)}
              />
            );
          })()}

        {/* ── Conversation usage panel ────────────── */}
        {usageForId !== null && session.readyClient && (
          <ConversationUsagePanel
            title={
              conversationsApi.conversations.find((c) => c.id === usageForId)?.title ??
              "this conversation"
            }
            load={() =>
              (session.readyClient as NonNullable<typeof session.readyClient>).getConversationUsage(
                usageForId
              )
            }
            onClose={() => setUsageForId(null)}
          />
        )}

        {/* ── Tokens panel ────────────────────────────────────── */}
        {tokensOpen && (
          <TokensPanel
            tokens={tokensApi.tokens}
            loading={tokensApi.loading}
            onDisconnect={tokensApi.disconnect}
            onSetCredential={tokensApi.setCredential}
            onClose={() => setTokensOpen(false)}
            localConsents={localConsents}
            onRevokeLocal={onRevokeLocal}
          />
        )}

        {notificationsOpen && session.readyClient && adapter.push && (
          <NotificationsPanel
            client={session.readyClient}
            push={adapter.push}
            onClose={() => setNotificationsOpen(false)}
            onChanged={() => setPushVersion((v) => v + 1)}
          />
        )}

        {toolAsksOpen && session.readyClient && (
          <ToolAskGrantsPanel client={session.readyClient} onClose={() => setToolAsksOpen(false)} />
        )}

        {/* ── The screen open in the main panel ─────────── */}
        {showingScreen && (
          <div
            data-testid="chat-panel-screen"
            style={{
              flex: 1,
              minHeight: 0,
              minWidth: 0,
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
            }}
          >
            {panelScreen}
          </div>
        )}

        {/* ── The conversation: delivery strip, thread, banner, composer ──
             Kept MOUNTED while a screen is open and only hidden (laid out
             but invisible, so scroll positions, the composer's draft and its
             caret survive, and nothing in it is focusable). The chat session
             lives above it in this component either way: a turn in flight
             keeps streaming into the thread and is there when the employee
             comes back. */}
        <div
          data-testid="chat-panel"
          aria-hidden={showingScreen ? true : undefined}
          style={
            showingScreen
              ? {
                  position: "absolute",
                  // Under the 48px top bar, so the hidden conversation keeps
                  // the size it has when shown.
                  inset: `${TOP_BAR_HEIGHT}px 0 0 0`,
                  visibility: "hidden",
                  pointerEvents: "none",
                  display: "flex",
                  flexDirection: "column",
                }
              : { flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }
          }
        >
          {/* ── Delivery-thread strip — only when the
             open conversation IS a delivery thread ─────────────────── */}
          {currentDelivery && (
            <DeliveryThreadStrip
              delivery={currentDelivery}
              persona={currentDeliveryPersona}
              // Deep-links to the automation instance view for the delivering
              // automation (currentDelivery.automation_id is the BLUEPRINT's
              // own id — see AutomationDeliveryOut's docstring), replacing
              // the placeholder that opened the generic Automations list.
              onOpenAutomation={() =>
                requestOpenScreen({
                  kind: "automationInstance",
                  automationId: currentDelivery.automation_id,
                })
              }
            />
          )}

          {/* ── Message area ────────────────────────────────────── */}
          {/* biome-ignore lint/a11y/noStaticElementInteractions: these only observe input to tell a reader's scroll from ours; the scroller is not itself a control */}
          <div
            ref={threadRef}
            onScroll={stick.onScroll}
            onWheel={stick.onWheel}
            onTouchMove={stick.onTouchMove}
            onPointerDown={stick.onPointerDown}
            data-testid="message-thread"
            style={{
              flex: 1,
              overflowY: "auto",
              padding: "16px max(24px, calc((100% - 880px) / 2)) 12px",
              display: "flex",
              flexDirection: "column",
            }}
          >
            {/* The content wrapper: its growth (images, Markdown, a trace
                panel) is followed while the reader is at the end. */}
            <div
              ref={stick.contentRef}
              style={{
                flex: "1 0 auto",
                display: "flex",
                flexDirection: "column",
                gap: 20,
                // The 20px under the last message the old end-marker div gave.
                paddingBottom: 20,
              }}
            >
              {detailLoading && turns.length === 0 ? (
                <div
                  style={{
                    flex: 1,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    color: "var(--color-text-secondary)",
                    fontSize: 12,
                    fontFamily: "var(--font-mono)",
                  }}
                >
                  Loading conversation…
                </div>
              ) : turns.length === 0 && selectedId === null ? (
                // "Start a conversation — choose who to talk to" (the new-conversation start state). Replaces the plain welcome-message
                // text for a brand-new conversation; an existing-but-empty
                // conversation (selectedId !== null) still gets the plain message
                // below — its selection is already fixed and read-only at this point.
                <div
                  style={{
                    flex: 1,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    padding: 24,
                  }}
                >
                  <PersonaSelector
                    personas={personasApi.personas}
                    selectedIds={selectedPersonaIds}
                    onToggle={handleTogglePersona}
                    appDisplayName={appDisplayName}
                    welcomeMessage={welcomeMessage}
                  />
                </div>
              ) : turns.length === 0 ? (
                <div
                  style={{
                    flex: 1,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    color: "var(--color-text-secondary)",
                    fontSize: 13,
                    textAlign: "center",
                    padding: "0 32px",
                    lineHeight: 1.6,
                  }}
                >
                  No messages in this conversation yet.
                </div>
              ) : (
                turns.map((turn, index) => {
                  // Divider marks each automation-run boundary — shown
                  // whenever automationRunId changes from the previous turn's,
                  // including the first turn of a run-tagged conversation.
                  const prevRunId = turns[index - 1]?.automationRunId ?? null;
                  const showRunDivider =
                    !!turn.automationRunId && turn.automationRunId !== prevRunId;
                  const runId = turn.automationRunId ?? null;
                  return (
                    <Fragment key={turn.id}>
                      {showRunDivider && (
                        <RunDivider
                          createdAt={turn.createdAt}
                          onBranch={runId ? () => void handleBranchRun(runId) : undefined}
                          branching={runId !== null && branchingRunId === runId}
                        />
                      )}
                      <MessageBubble
                        turn={turn}
                        detailedView={detailedView}
                        debugView={me?.can_debug === true && debugView}
                        appDisplayName={appDisplayName}
                        popupCount={popupCountRef.current}
                        onInlineConnect={handleInlineConnect}
                        onSubmitCredential={submitCredential}
                        onDismissCredential={dismissCredentialPrompt}
                        onToolLimitAnswer={answerToolLimitPrompt}
                        onUserChoiceAnswer={answerUserChoice}
                        onRevealSecret={revealSecret}
                        onDismissSecret={dismissSecret}
                        // The save-as chip: the latest answer only, and
                        // not while a send is held.
                        onSaveAs={
                          index === turns.length - 1 && !pending && !sendHeld
                            ? acceptSaveAs
                            : undefined
                        }
                        onDismissSaveAs={index === turns.length - 1 ? dismissSaveAs : undefined}
                        onToolConfirm={respondToolConfirm}
                        fileActions={fileActions}
                        openLiveView={openLiveView}
                        onLiveViewEnded={(callId) => endLiveView(turn.id, callId)}
                        // The turn's own activity dot: the latest turn only.
                        showActivity={index === turns.length - 1}
                        // "Earlier messages were summarised" and its Show summary.
                        onLoadSummary={loadSummary}
                        summaryVersion={summaryVersion}
                        onBranch={handleBranchAnswer}
                        onCheckAnswer={handleCheckAnswer}
                        onReadAnswerCheck={handleReadAnswerCheck}
                        // ↻ Retry: the latest turn only, when it
                        // may be retried; disabled while any turn is pending.
                        onRetry={
                          index === turns.length - 1 && canOfferRetry(turn)
                            ? () => retryTurn(turn.id)
                            : undefined
                        }
                        // Continue a failed turn from its kept tool calls:
                        // the latest turn only, when the server offers it.
                        onResume={
                          index === turns.length - 1 && canResumeTurn(turn)
                            ? () => resumeTurn(turn.id)
                            : undefined
                        }
                        // Continue: the latest turn only, while it is cut off.
                        onContinue={
                          index === turns.length - 1 && canContinue(turn)
                            ? () => continueTurn(turn.id)
                            : undefined
                        }
                        retryDisabled={pending || sendHeld}
                        // Continue / ↻ Retry of the failed automation run this delivery
                        // thread message belongs to.
                        onRunRetry={
                          turn.runRetry?.canRetry
                            ? () => {
                                const r = turn.runRetry;
                                if (!r) return;
                                setRedoRunId(r.runId);
                                void runRedo.redo(r.automationId, r.runId, "retry");
                              }
                            : undefined
                        }
                        onRunContinue={
                          turn.runRetry?.canContinue
                            ? () => {
                                const r = turn.runRetry;
                                if (!r) return;
                                setRedoRunId(r.runId);
                                void runRedo.redo(r.automationId, r.runId, "continue");
                              }
                            : undefined
                        }
                        runRedoDisabled={pending || runRedo.redoing || sendHeld}
                        runRedoError={
                          turn.runRetry && turn.runRetry.runId === redoRunId ? runRedo.error : null
                        }
                      />
                      {systemNotes
                        .filter((note) => note.insertAfterTurnId === turn.id)
                        .map((note) => (
                          <SystemNoteBubble key={note.id} note={note} />
                        ))}
                    </Fragment>
                  );
                })
              )}
            </div>
          </div>

          {/* ── Reconnect / error banner ─────────────────────────── */}
          {(wsStatus === "closed" || wsStatus === "error") && (
            <div
              style={{
                padding: "8px max(24px, calc((100% - 880px) / 2))",
                // Plain ink ground: --color-error text on its own 12% wash measured
                // 4.16:1 in light; on the page ink it is 4.95 (light) / 5.74 (dark).
                background: "var(--color-ink)",
                borderTop: "1px solid var(--color-error)",
                fontSize: 11,
                color: "var(--color-error)",
                fontFamily: "var(--font-mono)",
                flexShrink: 0,
                display: "flex",
                alignItems: "center",
                gap: 10,
              }}
            >
              <span style={{ flex: 1 }}>
                {wsStatus === "error"
                  ? "Connection error. Try signing out and back in."
                  : disconnectReason === "auth"
                    ? "Session expired. Please sign in again."
                    : disconnectReason === "version"
                      ? "App update required. Please refresh the page."
                      : disconnectReason === "recoverable"
                        ? "Disconnected. Could not reconnect automatically."
                        : "Disconnected."}
              </span>
              {wsStatus === "closed" && disconnectReason === "recoverable" && (
                <button
                  type="button"
                  onClick={manualReconnect}
                  style={{
                    padding: "2px 12px",
                    fontSize: 11,
                    fontFamily: "var(--font-mono)",
                    background: "transparent",
                    border: "1px solid var(--color-error)",
                    color: "var(--color-error)",
                    cursor: "pointer",
                    flexShrink: 0,
                  }}
                >
                  Reconnect
                </button>
              )}
            </div>
          )}

          {/* ── Input area ──────────────────────────────────────── */}
          <section
            aria-label="Message composer"
            onDragOver={(e) => {
              if (!canSend) return;
              e.preventDefault();
              e.dataTransfer.dropEffect = "copy";
            }}
            onDrop={(e) => {
              if (!canSend) return;
              e.preventDefault();
              const files = e.dataTransfer.files;
              if (files && files.length > 0) {
                void addFiles(files, filePolicy);
              }
            }}
            style={{
              borderTop: "1px solid var(--color-border-dark)",
              flexShrink: 0,
              // The 880px column,
              // centred without an extra wrapper: side padding grows with the
              // window. The inner rows keep their own 12px inset.
              paddingInline: "max(0px, calc((100% - 880px) / 2 - 12px))",
            }}
          >
            {/* Attachment thumbnails row */}
            <AttachmentThumbnailRow
              attachments={attachments}
              onRemove={removeAttachment}
              onRetry={(id) => retryUpload(id, filePolicy)}
            />

            {/* The conversation's saved draft (part 2) */}
            {selectedId !== null && session.draft && (
              <DraftPill
                text={session.draft.text}
                onLoad={session.loadDraft}
                onDiscard={() => void session.discardDraft()}
                focusSignal={session.draftFocus?.target === "pill" ? session.draftFocus.n : 0}
                onFocusHandled={session.clearDraftFocus}
              />
            )}
            {selectedId !== null && !session.draft && session.draftDiscarded && (
              <DraftDiscardedNotice
                onUndo={() => void session.undoDiscardDraft()}
                onHold={session.holdDiscardNotice}
              />
            )}
            {session.draftError && (
              <div
                role="alert"
                style={{
                  padding: "4px 12px",
                  fontSize: 11,
                  color: "var(--color-error)",
                  fontFamily: "var(--font-mono)",
                }}
              >
                {session.draftError}
              </div>
            )}
            <span role="status" aria-live="polite" style={visuallyHiddenStyle}>
              {session.draftAnnouncement}
            </span>

            {/* Attachment validation error */}
            {attachmentError && (
              <div
                style={{
                  padding: "4px 12px",
                  fontSize: 11,
                  color: "var(--color-error)",
                  fontFamily: "var(--font-mono)",
                }}
              >
                {attachmentError}
              </div>
            )}

            {/* "<skill> expects · <hint>" — shown after loading a skill that
              declared an `expects` hint. Only
              a prompt-for-input nudge, never blocking; dismissible. */}
            {skillHint && (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  padding: "4px 12px",
                  fontSize: 11,
                  fontFamily: "var(--font-mono)",
                  color: "var(--color-text-secondary)",
                }}
              >
                <span data-testid="skill-hint" style={{ flex: 1 }}>
                  {skillHint.skillName} expects · {skillHint.expects}
                </span>
                <button
                  type="button"
                  onClick={() => setSkillHint(null)}
                  aria-label="Dismiss hint"
                  style={{
                    background: "none",
                    border: "none",
                    color: "var(--color-text-secondary)",
                    cursor: "pointer",
                    fontSize: 13,
                    lineHeight: 1,
                    padding: 2,
                  }}
                >
                  <X size={13} aria-hidden="true" />
                </button>
              </div>
            )}

            {personaBlockNotice && (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 10,
                  padding: "8px 12px 0",
                }}
              >
                <p
                  role="status"
                  data-testid="persona-block-notice"
                  style={{
                    margin: 0,
                    flex: 1,
                    fontSize: 12,
                    color: "var(--color-text-secondary)",
                  }}
                >
                  {personaBlockNotice}
                </p>
                {/* Re-pick among the caller's connected personas.
                  Hidden when the caller has none to pick from, and on an
                  automation's monitoring conversation (read only). */}
                {!repick.open &&
                  blockOffersRepick(personaBlock) &&
                  personasApi.personas.length > 0 && (
                    <button
                      type="button"
                      data-testid="persona-repick-open"
                      onClick={repick.start}
                      style={{
                        flexShrink: 0,
                        border: "1px solid var(--color-border-accent)",
                        background:
                          "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
                        color: "var(--color-accent-text)",
                        padding: "4px 12px",
                        fontSize: 12,
                        cursor: "pointer",
                        fontFamily: "inherit",
                      }}
                    >
                      {REPICK_ACTION_LABEL}
                    </button>
                  )}
              </div>
            )}
            {blockOffersRepick(personaBlock) && repick.open && (
              <PersonaRepickPanel
                personas={personasApi.personas}
                repick={repick}
                appDisplayName={appDisplayName}
              />
            )}

            {pickerOpen && (
              <SkillPicker
                rows={pickerRows}
                activeIndex={pickerActive}
                onPick={pickSkill}
                onHover={setPickerIndex}
              />
            )}
            {promptHistory.open && <PromptHistoryPicker history={promptHistory} />}
            {session.invokedSkill && (
              <InvokedSkillChip
                skill={session.invokedSkill}
                onClear={() => session.setInvokedSkill(null)}
              />
            )}

            <ImprovePromptPanel
              phase={improve.phase}
              onUse={applyRewrite}
              onKeep={keepMine}
              onRetry={() => void improve.run(inputText)}
            />
            {improve.undoText !== null && <ImprovePromptUndo onUndo={undoRewrite} />}

            {/* Composer row */}
            <div
              ref={composerRowRef}
              style={{
                padding: "10px 12px",
                display: "flex",
                alignItems: "flex-end",
                gap: 8,
              }}
            >
              <AttachButton
                onFiles={(files) => {
                  void addFiles(files, filePolicy);
                }}
                disabled={!composerEnabled}
                acceptAny={filePolicy.accepts}
              />
              <PromptHistoryButton
                open={promptHistory.open}
                disabled={!composerEnabled || personaSelectionMissing}
                onToggle={promptHistory.togglePanel}
              />
              {adapter.pickLocalFile && (
                <LocalFileButton
                  onPickFile={() => void handlePickLocalFile()}
                  disabled={!composerEnabled}
                />
              )}
              <textarea
                ref={inputRef}
                className="chat-input"
                value={inputText}
                onChange={(e) => {
                  endPromptWalk();
                  setInputText(e.target.value);
                  setPickerIndex(0);
                  // A dismissed picker reopens once the text changes.
                  setPickerDismissedFor(null);
                }}
                onKeyDown={handleComposerKeyDown}
                aria-controls={pickerOpen ? SKILL_PICKER_ID : undefined}
                aria-describedby={suggestion !== null ? SUGGESTION_HINT_ID : undefined}
                aria-activedescendant={
                  pickerOpen && pickerRows.length > 0
                    ? `${SKILL_PICKER_ID}-${pickerActive}`
                    : undefined
                }
                onPaste={(e) => {
                  if (!canSend) return;
                  const items = Array.from(e.clipboardData.items);
                  const imageItems = items.filter(
                    (item) => item.kind === "file" && item.type.startsWith("image/")
                  );
                  if (imageItems.length === 0) return;
                  e.preventDefault();
                  const files = imageItems
                    .map((item) => item.getAsFile())
                    .filter((f): f is File => f !== null);
                  if (files.length > 0) {
                    void addFiles(files, filePolicy);
                  }
                }}
                placeholder={
                  suggestion !== null
                    ? (fittedSuggestion ?? suggestion)
                    : // The block notice replaces the placeholder only once the
                      // socket is connected, so the placeholder keeps signalling
                      // the connection state; the notice itself is always shown
                      // in the status line above.
                      wsStatus === "open"
                      ? (personaBlockNotice ??
                        (personaSelectionMissing
                          ? personasApi.personas.length === 0 && !personasApi.loading
                            ? "No persona to talk to yet"
                            : "Choose who to talk to above…"
                          : "Message…"))
                      : wsStatus === "connecting"
                        ? "Connecting…"
                        : ""
                }
                disabled={!inputEnabled}
                rows={1}
                style={{
                  flex: 1,
                  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                  border: "1px solid var(--color-border-dark)",
                  padding: "8px 12px",
                  fontSize: 13,
                  color: "var(--color-text-primary)",
                  outline: "none",
                  resize: "none",
                  fontFamily: "inherit",
                  lineHeight: 1.5,
                  // The cap of the auto-grow: 120px of content (about six lines)
                  // plus the 16px padding and 2px border of this border-box field, then it scrolls.
                  boxSizing: "border-box",
                  maxHeight: 138,
                  overflowY: "auto",
                  opacity: inputEnabled ? 1 : 0.5,
                }}
              />
              {suggestion !== null && <ComposerSuggestionHint suggestion={suggestion} />}
              {canImprovePrompt && (
                <ImprovePromptButton
                  running={improve.phase.kind === "running"}
                  onClick={() => void improve.run(inputText)}
                />
              )}
              {canSaveDraft && <SaveDraftButton onSave={() => void session.saveDraft()} />}
              {canStop && (
                // While a turn runs (or waits in the server's queue) Stop
                // takes Send's place; nothing can be sent until it has ended - except
                // while the only turn is PAUSED: then Send stays beside it,
                // and a new message stops the paused turn first.
                <button
                  type="button"
                  onClick={stopTurn}
                  data-testid="stop-turn"
                  style={{
                    width: 36,
                    height: 36,
                    flexShrink: 0,
                    border: "1px solid var(--color-border-dark)",
                    background: "transparent",
                    color: "var(--color-text-primary)",
                    cursor: "pointer",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    flexDirection: "column",
                  }}
                  aria-label="Stop"
                  title="Stop"
                >
                  <Square size={14} strokeWidth={2} fill="currentColor" aria-hidden="true" />
                </button>
              )}
              {(!canStop || canSend) && (
                <button
                  type="button"
                  onClick={() => {
                    if (personaSelectionMissing || personaBlock) return;
                    endPromptWalk();
                    handleSend();
                  }}
                  disabled={!sendEnabled}
                  style={{
                    width: 36,
                    height: 36,
                    flexShrink: 0,
                    border: "none",
                    background: sendEnabled
                      ? "var(--color-warm-authority)"
                      : "color-mix(in srgb, var(--color-text-primary) 8%, transparent)",
                    // --color-on-accent is the fixed ink that sits on the gold
                    // fill in BOTH themes (--color-ink flips to cream in light:
                    // 1.09:1 on the fill). The disabled glyph is secondary text.
                    color: sendEnabled ? "var(--color-on-accent)" : "var(--color-text-secondary)",
                    cursor: sendEnabled ? "pointer" : "default",
                    fontSize: 16,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    transition: "background 0.15s, color 0.15s",
                    flexDirection: "column",
                  }}
                  aria-label="Send"
                  aria-describedby={sendHeld ? SEND_HELD_HINT_ID : undefined}
                  title={sendHeld ? sendHeldText : undefined}
                >
                  <ArrowUp size={16} strokeWidth={2} aria-hidden="true" />
                </button>
              )}
              {sendHeld && (!canStop || canSend) && (
                <span id={SEND_HELD_HINT_ID} style={visuallyHiddenStyle}>
                  {sendHeldText}
                </span>
              )}
            </div>
          </section>
        </div>
        {pendingLeave !== null && (
          <DiscardChangesConfirm
            onKeepEditing={() => setPendingLeave(null)}
            onDiscard={() => {
              const { go } = pendingLeave;
              // The way out resets the dirty flag itself when it changes the panel
              // (`openPanel`); a Sign out that fails leaves the screen, and its
              // flag, as they were.
              setPendingLeave(null);
              go();
            }}
          />
        )}
      </div>
    </div>
  );
}
