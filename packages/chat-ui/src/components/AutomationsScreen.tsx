import { ApiError, type CollHiveClient } from "@collhive/api-client";
import type {
  AutomationBlockOut,
  AutomationCreate,
  AutomationOut,
  AutomationUpdate,
  EmployeePersona,
} from "@collhive/types";
import { ArrowLeft } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { apiErrorMessage } from "../apiError";
import { groupAutomationsByPersona } from "../automationGrouping";
import { chatButtonStyle } from "../chatControlStyles";
import AutomationNamePrompt, { DEFAULT_STARTER_AUTOMATION_NAME } from "./AutomationNamePrompt";
import AutomationPersonaPicker from "./AutomationPersonaPicker";
import AutomationRow from "./AutomationRow";
import OwnAutomationComposer from "./OwnAutomationComposer";
import WebhookSecretReveal from "./WebhookSecretReveal";

interface Props {
  client: CollHiveClient;
  /**
   * Leave the Automations destination entirely, back to chat (this used to
   * close a modal; it now navigates back up one level from the
   * top of the Automations screen. Escape backs out of an opened automation
   * first, then calls this from the index/list view).
   */
  onClose: () => void;
  /**
   * Called after a "Run now" request settles (success or failure) — issue
   * The parent wires this to refresh the conversation sidebar so the
   * run's conversation (created on first run) shows up.
   *
   * Carries the automation id and the ISO timestamp captured just BEFORE
   * the run was issued — the parent should
   * NOT refetch Deliveries immediately on this call; the
   * `automation_run_deliveries` row this exists to surface is written
   * later, inside the run's own background execution. Poll
   * `pollAutomationRunUntilTerminal` (`@collhive/chat-core`) with these two
   * values first, and refetch only once it resolves `true`.
   */
  onRunSettled?: (automationId: string, startedAfter: string) => void;
  /**
   * Open straight into the "+ New" starter-creation flow — "build your own" bridges here
   * rather than duplicating the composer-creation flow a second time (one
   * composer component, two hosts). Defaults to false (the earlier
   * behaviour: land on the index/list view) so every other caller is
   * unaffected.
   */
  initialShowNew?: boolean;
  /**
   * The persona a "+ New automation" on that persona's
   * Workforce card already chose. With it, the create flow skips the persona
   * step and the automation is created on that persona; without it (this
   * screen's own create action), the persona is asked FIRST.
   */
  initialPersonaId?: string | null;
  /**
   * Start with this automation's composer already open (an own
   * automation page's Edit), skipping the list. Pair with
   * `onBackFromInitialAutomation`.
   */
  initialOpenAutomationId?: string | null;
  /**
   * Called instead of falling to the list when the composer is
   * left while its automation id equals `initialOpenAutomationId` (Back or
   * Escape), and when the list has loaded without that automation (deleted, or
   * the fetch failed). The host returns to the automation's page.
   */
  onBackFromInitialAutomation?: () => void;
  /** Whether an open automation's composer holds unsaved edits — the chat panel confirms before leaving while it does. */
  onDirtyChange?: (dirty: boolean) => void;
  /** An automation was created, toggled, resumed, deleted or saved here: the sidebar beside this screen is live, so the host refetches its Running rows and counts at once. */
  onAutomationsChanged?: () => void;
}

/**
 * One entry in the one-time webhook-secret reveal queue — see the
 * `revealQueue` state below for why this is a queue and not a single value.
 *  The ONLY caller that populates this in the
 * index/list view is `handleRotate` (webhook secret ROTATION) — the old
 * compose-time reveal (`handleCreate`) is gone, since the starter
 * creation flow never mints a webhook secret (its trigger is always
 * `scheduled`, its delivery always `chat`); a webhook automation is now
 * authored via the composer's picker + Save, whose OWN one-time reveal is
 * `useAutomationDraft`'s `webhookSecrets` (a separate queue, rendered
 * inside the composer shell, not here).
 */
interface RevealedWebhookSecret {
  direction: "inbound" | "outbound";
  url: string;
  secret: string;
  authType: string | null;
  signatureHeader: string | null;
}

/** The one 409 on a run that needs no message: a run is already in flight. */
const ALREADY_RUNNING_DETAIL = /already running/i;

export default function AutomationsScreen({
  client,
  onClose,
  onRunSettled,
  initialShowNew = false,
  initialPersonaId = null,
  initialOpenAutomationId = null,
  onBackFromInitialAutomation,
  onDirtyChange,
  onAutomationsChanged,
}: Props) {
  const [automations, setAutomations] = useState<AutomationOut[]>([]);
  const [blocks, setBlocks] = useState<AutomationBlockOut[]>([]);
  const [scheduledTriggerBlocks, setScheduledTriggerBlocks] = useState<AutomationBlockOut[]>([]);
  const [deliveryBlocks, setDeliveryBlocks] = useState<AutomationBlockOut[]>([]);
  // True when the MOST RECENT trigger/delivery block
  // fetch actually FAILED (rejected), as opposed to succeeding with an
  // empty/no-matching-subtype result. `handleCreateStarter`'s defensive
  // check below can't tell those two "no usable block" cases apart from
  // `scheduledTriggerBlocks`/`deliveryBlocks` alone (both read as `[]`/no
  // match either way), but the right copy — and whether retrying can even
  // help — differs: a genuine fetch failure is transient and worth
  // retrying; an admin who simply hasn't configured a scheduled trigger or
  // chat delivery block isn't fixed by retrying at all.
  const [catalogLoadFailed, setCatalogLoadFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [showNew, setShowNew] = useState(initialShowNew);
  // The caller's connected, usable personas: the create flow's
  // picker, and the list's persona-heading order (the sidebar's picker
  // order). A persona the caller lost is not in it, which is exactly what
  // makes its automations dormant.
  const [personas, setPersonas] = useState<EmployeePersona[]>([]);
  const [personasLoading, setPersonasLoading] = useState(true);
  // The persona the automation being created belongs to — fixed by the card
  // that opened the flow, else asked first. Never changeable
  // after the automation exists.
  const [createPersonaId, setCreatePersonaId] = useState<string | null>(initialPersonaId);
  // A refused toggle / resume (a dormant or broken automation) — shown above
  // the list instead of being swallowed.
  const [actionError, setActionError] = useState<string | null>(null);
  // The "+ New" starter-creation flow — a single
  // in-flight/error pair for the name prompt's compose call, separate from
  // every other per-row `*ing`/`confirming*` state below (this one has no
  // row id to key off yet; the automation doesn't exist until it resolves).
  const [creatingStarter, setCreatingStarter] = useState(false);
  const [createStarterError, setCreateStarterError] = useState<string | null>(null);
  const [toggling, setToggling] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [running, setRunning] = useState<string | null>(null);
  const [resuming, setResuming] = useState<string | null>(null);
  const [confirmingRotate, setConfirmingRotate] = useState<string | null>(null);
  const [rotating, setRotating] = useState<string | null>(null);
  // Which automation (if any) is open in the full composer shell — an id, not a snapshot object, so the opened row always reflects
  // the latest `automations` state after a toggle/resume/rotate mutates it.
  // Deleting the open automation naturally falls back to the index/list
  // view (the `.find` below returns undefined).
  const [openAutomationId, setOpenAutomationId] = useState<string | null>(initialOpenAutomationId);
  // Lean row from the LIST state — safe for title/status/paths-bar-count-
  // label fields (identical on list vs detail), NEVER for the Board itself
  // (the graph-bearing detail fetch, and every other composer-session-only
  // piece of state — selection, view/zoom/pan, the armed picker, the
  // draft — are `AutomationGraphComposer`'s OWN concern
  // now; see that component for what used to live here).
  const openAutomationRow = openAutomationId
    ? (automations.find((a) => a.id === openAutomationId) ?? null)
    : null;
  // Seeded open, but its row is not known yet (or never will be).
  // The list view must not show meanwhile; a settled load with no match goes
  // back to the host's page instead of landing on a false empty list.
  const seededPending =
    initialOpenAutomationId !== null &&
    openAutomationId === initialOpenAutomationId &&
    openAutomationRow === null;
  useEffect(() => {
    if (seededPending && !loading) onBackFromInitialAutomation?.();
  }, [seededPending, loading, onBackFromInitialAutomation]);

  // Set only immediately after creating an automation that mints a webhook
  // secret — either the INBOUND trigger webhook (added for the compose UI)
  // or the OUTBOUND delivery webhook. The create/rotate
  // response is the ONLY place a plaintext secret ever appears. Never
  // populated from a list/get response. authType/signatureHeader pick which
  // reveal instructions WebhookSecretReveal shows for that direction.
  //
  // A queue, not a single value: an automation CAN be both webhook-triggered
  // AND webhook-delivered at once, minting two independent one-time secrets
  // on the same create response. When that happens, show the inbound reveal
  // first, then the outbound reveal on "Done" — never silently drop one.
  // The common case (one or neither) behaves exactly like a single value.
  const [revealQueue, setRevealQueue] = useState<RevealedWebhookSecret[]>([]);
  const revealedWebhook = revealQueue[0] ?? null;

  // Escape backs out of the Automations destination entirely (back to
  // chat) — but ONLY when nothing is open. While an automation IS open,
  // `AutomationGraphComposer` registers its OWN `keydown` listener (armed
  // picker -> discard confirm -> deselect -> back-out-with-dirty-check) and
  // this one is a deliberate no-op, so the two never race or double-handle
  // the same press (the original single-component
  // version of this guard, unchanged in spirit, just split across the
  // two components).
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      if (seededPending) {
        (onBackFromInitialAutomation ?? onClose)();
        return;
      }
      if (openAutomationId !== null) return;
      onClose();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [openAutomationId, onClose, seededPending, onBackFromInitialAutomation]);

  // The trigger/delivery block-kind fetches are independent of each other and
  // of the primary action-block fetch in `loadData` below — each degrades on
  // its OWN failure without breaking the rest of the screen. Run in parallel
  // via `Promise.allSettled` (settling, not `Promise.all`, is what preserves
  // "degrades independently"). The composer's own catalogue (every kind,
  // scoped to the automation's persona) is fetched by `OwnAutomationComposer`
  // when an automation is opened — this screen only needs the
  // two blocks the starter flow composes.
  //
  // Extracted to its own callback so `handleCreateStarter`
  // can RETRY just this fetch and read its outcome directly — reading
  // `scheduledTriggerBlocks`/`deliveryBlocks` state right after an `await`
  // would see the pre-retry values (setState doesn't apply synchronously),
  // so the retry path needs the freshly-fetched values handed back, not a
  // state re-read.
  const refreshTriggerAndDeliveryBlocks = useCallback(async () => {
    const [triggerResult, deliveryResult] = await Promise.allSettled([
      client.listAutomationBlocks("trigger"),
      client.listAutomationBlocks("delivery"),
    ]);

    const scheduledTriggerBlocksValue =
      triggerResult.status === "fulfilled"
        ? triggerResult.value.filter((b) => b.subtype === "scheduled")
        : [];
    setScheduledTriggerBlocks(scheduledTriggerBlocksValue);

    // Delivery blocks (`delivery_block_id` is REQUIRED, no
    // backend seeded-default fallback): the starter flow picks specifically
    // the 'chat' subtype out of this unfiltered, unordered list — never
    // `deliveryBlocks[0]` (the backend's blocks-list
    // endpoint has no ORDER BY, so an admin-authored 'webhook' delivery
    // block can sort first, and the starter flow never collects a
    // `delivery_target_url`).
    const deliveryBlocksValue = deliveryResult.status === "fulfilled" ? deliveryResult.value : [];
    setDeliveryBlocks(deliveryBlocksValue);

    // A genuine fetch FAILURE (rejected), not merely an
    // empty/no-matching-subtype result.
    const failed = triggerResult.status === "rejected" || deliveryResult.status === "rejected";
    setCatalogLoadFailed(failed);

    return {
      scheduledTriggerBlock: scheduledTriggerBlocksValue[0],
      chatDeliveryBlock: deliveryBlocksValue.find((b) => b.subtype === "chat"),
      failed,
    };
  }, [client]);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const [list, blockList] = await Promise.all([
        client.listAutomations(),
        client.listAutomationBlocks(),
      ]);
      setAutomations(list);
      setBlocks(blockList);
    } catch {
      // swallow — show empty state
    } finally {
      setLoading(false);
    }

    try {
      setPersonas(await client.listPersonas());
    } catch {
      // swallow — the picker shows its empty state; lists group by the
      // persona name each automation itself carries
    } finally {
      setPersonasLoading(false);
    }

    await refreshTriggerAndDeliveryBlocks();
  }, [client, refreshTriggerAndDeliveryBlocks]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  // Toggle/delete/run/resume/rotate are all list-row actions, unreachable
  // while an automation is open in the composer (that view replaces the
  // list entirely — see `AutomationRow`'s own "not part of the Board"
  // note); each mutation below only needs to update the LIST's own
  // `automations` state, never a composer-owned detail cache — the
  // composer fetches (and re-fetches, on its own save/reload) its detail
  // independently, and `AutomationGraphComposer`'s `statusForDirty` prop
  // is a fresh closure over `openAutomationRow` on every render, so a
  // list-level mutation's effect on THIS SAME automation's enabled/status
  // is picked up automatically the next time the composer renders — no
  // separate resync call needed (see that component).
  async function handleToggle(id: string, enabled: boolean) {
    setToggling(id);
    setActionError(null);
    try {
      const body: AutomationUpdate = { enabled };
      const updated = await client.updateAutomation(id, body);
      setAutomations((prev) => prev.map((a) => (a.id === id ? updated : a)));
      onAutomationsChanged?.();
    } catch (e) {
      // Enabling a dormant (persona unreachable) or broken
      // (deleted personal skill) automation is refused with a message that
      // names the persona / the step — say so instead of a silent no-op.
      setActionError(apiErrorMessage(e, "Failed to update this automation."));
    } finally {
      setToggling(null);
    }
  }

  // Rename, optimistic like a conversation rename — the new
  // name shows at once and is rolled back when the server refuses; the error
  // is rethrown for the inline editor to show.
  async function handleRename(id: string, name: string) {
    const previous = automations.find((a) => a.id === id)?.display_name;
    setAutomations((prev) => prev.map((a) => (a.id === id ? { ...a, display_name: name } : a)));
    try {
      const updated = await client.updateAutomation(id, { display_name: name });
      setAutomations((prev) =>
        prev.map((a) => (a.id === id ? { ...a, display_name: updated.display_name } : a))
      );
      onAutomationsChanged?.();
    } catch (e) {
      if (previous !== undefined) {
        setAutomations((prev) =>
          prev.map((a) => (a.id === id ? { ...a, display_name: previous } : a))
        );
      }
      throw e;
    }
  }

  async function handleDelete(id: string) {
    setDeleting(id);
    try {
      await client.deleteAutomation(id);
      setAutomations((prev) => prev.filter((a) => a.id !== id));
      setConfirming(null);
      onAutomationsChanged?.();
    } catch {
      // swallow
    } finally {
      setDeleting(null);
    }
  }

  // The "+ New" starter creation flow: the name prompt
  // asks for a name ONLY — every other choice the old NewAutomationForm
  // wizard collected up front (trigger type/schedule, delivery, action
  // params) is now made straight inside the composer, which opens
  // immediately on success. Mirrors how NewAutomationForm built its own
  // AutomationCreate payload (block ids from these SAME fetched lists —
  // `blocks`/`scheduledTriggerBlocks`/`deliveryBlocks`), fixed to the
  // starter shape: the seeded 'ai_step' action block (falling back to the
  // first action block if, unexpectedly, none is seeded — the "+ New"
  // button itself is gated on `blocks.length > 0`, so `blocks[0]` always
  // exists here), a daily 09:00 schedule, and empty action params (unset
  // starter params are BY DESIGN — the save validator doesn't require them
  // and the composer panel, already open, is exactly where they get
  // filled).
  //
  // `trigger_block_id`/`delivery_block_id` are REQUIRED on AutomationCreate
  // (there is no backend seeded-default fallback any more,
  // since the removed `get_seeded_trigger_block`/`get_seeded_delivery_
  // block` each raised 500 the moment a second enabled candidate existed).
  // The starter flow always wants the FIRST 'scheduled' trigger block and
  // the FIRST 'chat' delivery block — never a webhook trigger/delivery
  // either way (that flow moved entirely to the composer's picker),
  // so this never mints a one-time secret and never touches `revealQueue`.
  // `scheduledTriggerBlocks` is already subtype-filtered to 'scheduled'
  // (see loadData above); `deliveryBlocks` is NOT subtype-filtered (it also
  // feeds the composer's SEND picker column, which needs every delivery
  // subtype), so this filters it here — never `deliveryBlocks[0]` (the backend's blocks-list endpoint has no ORDER BY, so an
  // admin-authored 'webhook' delivery block can sort first, and the
  // starter flow never collects a `delivery_target_url`). If either is
  // unavailable, the starter flow can't compose a valid request at all —
  // shown as an error rather than silently doing nothing, since (unlike
  // the action-block case) the "+ New" button isn't gated on either being
  // present.
  //
  // "unavailable" splits into two genuinely different
  // situations that read identically from `scheduledTriggerBlocks`/
  // `deliveryBlocks` state alone (both are `[]`/no match either way):
  // the catalogue fetch FAILED (transient — a retry might just work) vs.
  // it loaded fine but the admin hasn't configured either block (retrying
  // changes nothing; contacting an admin is the only path forward). This
  // function tells them apart via `catalogLoadFailed` (set by the most
  // recent `refreshTriggerAndDeliveryBlocks` call) and, ONLY in the
  // failed-fetch case, retries that one fetch itself before giving up —
  // using the retry's own RETURNED values, not a state re-read (state from
  // an `await`ed setState is stale in this same closure).
  async function handleCreateStarter(rawName: string) {
    if (blocks.length === 0) return; // defensive — see the "+ New" button's own blocks.length gate

    let scheduledTriggerBlock = scheduledTriggerBlocks[0];
    let chatDeliveryBlock = deliveryBlocks.find((b) => b.subtype === "chat");
    let catalogFailed = catalogLoadFailed;

    if ((!scheduledTriggerBlock || !chatDeliveryBlock) && catalogLoadFailed) {
      setCreatingStarter(true);
      const retried = await refreshTriggerAndDeliveryBlocks();
      setCreatingStarter(false);
      scheduledTriggerBlock = retried.scheduledTriggerBlock;
      chatDeliveryBlock = retried.chatDeliveryBlock;
      catalogFailed = retried.failed;
    }

    if (!scheduledTriggerBlock || !chatDeliveryBlock) {
      setCreateStarterError(
        catalogFailed
          ? "Couldn't load the automation catalogue. Check your connection and click Create to try again."
          : "No scheduled trigger / chat delivery block is available — contact an administrator."
      );
      return;
    }
    setCreatingStarter(true);
    setCreateStarterError(null);
    try {
      // An automation belongs to ONE persona, fixed at create —
      // the one the Workforce card chose, else the one this screen asked
      // for first. The starter's action block comes from that persona's own
      // catalogue, so it can never be a skill the persona doesn't offer.
      if (!createPersonaId) {
        setCreateStarterError("Pick a persona first.");
        return;
      }
      const personaBlocks = await client.listAutomationBlocks("action", {
        persona_id: createPersonaId,
      });
      const starterBlock = personaBlocks.find((b) => b.subtype === "ai_step") ?? personaBlocks[0];
      if (!starterBlock) {
        setCreateStarterError("This persona has no step available to start an automation with.");
        return;
      }
      // A typed name that is already taken is refused (409) and shown; the
      // fallback name, used when nothing was typed, is numbered by the server instead.
      const typedName = rawName.trim();
      const body: AutomationCreate = {
        display_name: typedName || DEFAULT_STARTER_AUTOMATION_NAME,
        ...(typedName === "" ? { suffix_if_taken: true } : {}),
        persona_id: createPersonaId,
        action_block_id: starterBlock.id,
        action_params: {},
        schedule: { cron: "0 9 * * *" },
        trigger_block_id: scheduledTriggerBlock.id,
        delivery_block_id: chatDeliveryBlock.id,
      };
      const created = await client.createAutomation(body);
      setAutomations((prev) => [created, ...prev]);
      onAutomationsChanged?.();
      setShowNew(false);
      setCreatePersonaId(initialPersonaId);
      openAutomationView(created.id);
    } catch (e) {
      // An API refusal (a taken name) reads as its own sentence, not "API error 409".
      setCreateStarterError(
        e instanceof ApiError
          ? apiErrorMessage(e, "Failed to create automation.")
          : e instanceof Error
            ? e.message
            : "Failed to create automation."
      );
    } finally {
      setCreatingStarter(false);
    }
  }

  async function handleResume(id: string) {
    setResuming(id);
    setActionError(null);
    try {
      // Restores status=active + next_run_at + clears last_error in one call
      // (Part C) — the single obvious recovery action from an
      // errored automation.
      const updated = await client.resumeAutomation(id);
      setAutomations((prev) => prev.map((a) => (a.id === id ? updated : a)));
      onAutomationsChanged?.();
    } catch (e) {
      // Leave current state (the row's own status/last_error still reflect
      // reality on the next list refresh) but say why it was refused —
      // a dormant automation's resume names its persona.
      setActionError(apiErrorMessage(e, "Failed to resume this automation."));
    } finally {
      setResuming(null);
    }
  }

  async function handleRotate(id: string) {
    setRotating(id);
    try {
      // Hard cutover (rotation slice): the old secret is dead the
      // moment this resolves. The response carries the rotated entry's
      // secret exactly once (read off `webhooks[]`, not a
      // compat singular — retired) — same one-time reveal as create — so
      // drive it through the SAME revealQueue state + WebhookSecretReveal
      // panel. This ROW-level action never passes a `stepId` (this list
      // view has no per-step UI — see `AutomationInstanceScreen`'s
      // `WebhookCredentialsSection` for that), so it only ever succeeds
      // for an automation with exactly one webhook-trigger credential;
      // `find` picks out the one entry THIS call actually rotated.
      // Inbound-only — there is no outbound (delivery) secret rotation yet
      // (explicitly leaves that as a follow-up).
      const updated = await client.rotateWebhookSecret(id);
      setAutomations((prev) => prev.map((a) => (a.id === id ? updated : a)));
      setConfirmingRotate(null);
      const rotated = updated.webhooks?.find((w) => w.secret) ?? null;
      if (rotated) {
        setRevealQueue([
          {
            direction: "inbound",
            url: rotated.url,
            secret: rotated.secret as string,
            authType: rotated.auth_mode ?? null,
            signatureHeader: rotated.signature_header ?? null,
          },
        ]);
      }
    } catch {
      // swallow — leave current state; the row's own webhooks[] still
      // reflects reality on the next list refresh.
    } finally {
      setRotating(null);
    }
  }

  async function handleRun(id: string) {
    setRunning(id);
    setActionError(null);
    // Captured BEFORE the run is issued — the timestamp
    // `onRunSettled`'s caller polls against to distinguish this NEW run
    // from any stale prior one.
    const startedAfter = new Date().toISOString();
    try {
      // Fire-and-forget from the UI's perspective: the backend runs the
      // automation in the background (202 Accepted) — this call only confirms
      // it started (or that one was already in flight, on 409). Either way,
      // once it settles we refresh the conversation list so the run's
      // conversation shows up.
      await client.runAutomation(id);
    } catch (e) {
      // A 409 (already running) or a transport error — nothing actionable to
      // show inline; the automation's own status/last_run_at reflect reality
      // on the next list refresh. Any other refusal (a dormant
      // persona, a step whose skill was deleted) names its reason.
      if (!(e instanceof ApiError && e.status === 409 && ALREADY_RUNNING_DETAIL.test(e.message))) {
        setActionError(apiErrorMessage(e, "Failed to run this automation."));
      }
    } finally {
      setRunning(null);
      onRunSettled?.(id, startedAfter);
    }
  }

  // Opens the single-automation composer (the composer's
  // own session-only state, previously reset by hand here, is now internal
  // to `AutomationGraphComposer`, which the caller mounts with
  // `key={automationId}` so a different automation gets a clean remount).
  function startNew() {
    setCreatePersonaId(initialPersonaId);
    setCreateStarterError(null);
    setShowNew(true);
  }

  function openAutomationView(id: string | null) {
    setOpenAutomationId(id);
  }

  // Shared automation-row action props — identical whether the row is
  // rendered in the index/list view or as the single opened automation's
  // placeholder content inside the composer shell, so toggle/run/delete/
  // resume/rotate all keep working wherever the row is shown (moving
  // the UI doesn't drop functionality).
  function rowProps(automation: AutomationOut) {
    return {
      automation,
      onToggle: handleToggle,
      toggling: toggling === automation.id,
      confirming: confirming === automation.id,
      onConfirmDelete: (id: string) => setConfirming(id),
      onCancelDelete: () => setConfirming(null),
      onConfirmDeleteFinal: (id: string) => void handleDelete(id),
      deleting: deleting === automation.id,
      onRun: (id: string) => void handleRun(id),
      running: running === automation.id,
      onResume: (id: string) => void handleResume(id),
      resuming: resuming === automation.id,
      onConfirmRotate: (id: string) => setConfirmingRotate(id),
      onCancelRotate: () => setConfirmingRotate(null),
      onConfirmRotateFinal: (id: string) => void handleRotate(id),
      confirmingRotate: confirmingRotate === automation.id,
      rotating: rotating === automation.id,
      onRename: handleRename,
    };
  }

  // Single-automation view — opened via a row's "Open" button. The
  // composer itself (extracted from what used to be this
  // whole block) owns its own detail fetch, session UI state, draft, and
  // rendering; this component now only supplies the data source
  // (`client`), the block catalog, and the employee's own
  // "active"/"editing" status vocabulary (derived from the LIST row's
  // `enabled`/`status` — identical to the fetched detail's own on those
  // two fields). `key={openAutomationRow.id}` gives a different automation
  // a clean remount rather than needing a dozen manual state resets (what
  // `openAutomationView` used to do by hand, pre-extraction).
  if (openAutomationRow) {
    return (
      <OwnAutomationComposer
        key={openAutomationRow.id}
        client={client}
        automation={openAutomationRow}
        backLabel={
          onBackFromInitialAutomation && openAutomationRow.id === initialOpenAutomationId
            ? openAutomationRow.display_name
            : undefined
        }
        onBack={() => {
          if (onBackFromInitialAutomation && openAutomationRow.id === initialOpenAutomationId) {
            onBackFromInitialAutomation();
            return;
          }
          setOpenAutomationId(null);
        }}
        onDirtyChange={onDirtyChange}
        onRename={(name) => handleRename(openAutomationRow.id, name)}
        onServerAutomationChanged={(updated) => {
          setAutomations((prev) => prev.map((a) => (a.id === updated.id ? updated : a)));
          onAutomationsChanged?.();
        }}
      />
    );
  }

  if (seededPending) {
    return (
      <div
        data-testid="automation-composer-loading"
        style={{
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          background: "var(--color-composer-bg, var(--color-ink))",
          color: "var(--color-text-secondary)",
          fontSize: 12,
          fontFamily: "var(--font-mono)",
        }}
      >
        Loading…
      </div>
    );
  }

  // ── Index/list view — every automation the user owns, plus create.
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
        width: "100%",
        background: "var(--color-ink)",
        fontFamily: "inherit",
      }}
    >
      {/* Header */}
      <div
        style={{
          height: 48,
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          gap: 12,
          padding: "0 16px",
          background: "var(--color-chrome)",
          borderBottom: "1px solid var(--color-border-dark)",
        }}
      >
        <button
          type="button"
          onClick={onClose}
          style={{
            background: "none",
            border: "none",
            padding: 0,
            fontFamily: "var(--font-mono)",
            fontSize: 11,
            color: "var(--color-text-secondary)",
            cursor: "pointer",
          }}
        >
          <ArrowLeft
            size={12}
            aria-hidden="true"
            style={{ verticalAlign: "-2px", marginRight: 4 }}
          />
          Back to chat
        </button>
        <span style={{ fontSize: 14, fontWeight: 500, color: "var(--color-text-primary)" }}>
          Automations
        </span>
        <div style={{ flex: 1 }} />
        {!showNew && !revealedWebhook && blocks.length > 0 && (
          <button
            type="button"
            onClick={startNew}
            style={chatButtonStyle("primary", { small: true })}
          >
            + New
          </button>
        )}
      </div>

      {/* Content */}
      <div style={{ overflowY: "auto", flex: 1, padding: "32px 24px" }}>
        <div style={{ maxWidth: 720, margin: "0 auto" }}>
          {revealedWebhook ? (
            <WebhookSecretReveal
              direction={revealedWebhook.direction}
              webhookUrl={revealedWebhook.url}
              webhookSecret={revealedWebhook.secret}
              webhookAuthType={revealedWebhook.authType}
              webhookSignatureHeader={revealedWebhook.signatureHeader}
              onDone={() => setRevealQueue((prev) => prev.slice(1))}
            />
          ) : showNew && !createPersonaId ? (
            <AutomationPersonaPicker
              personas={personas}
              loading={personasLoading}
              onPick={(persona) => {
                setCreatePersonaId(persona.id);
                setCreateStarterError(null);
              }}
              onCancel={() => setShowNew(false)}
            />
          ) : showNew ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <div
                data-testid="automation-create-persona"
                style={{
                  fontSize: 11,
                  fontFamily: "var(--font-mono)",
                  color: "var(--color-text-secondary)",
                }}
              >
                Runs as {personas.find((p) => p.id === createPersonaId)?.name ?? "this persona"}
              </div>
              <AutomationNamePrompt
                onCreate={(name) => void handleCreateStarter(name)}
                onCancel={() => {
                  setShowNew(false);
                  setCreatePersonaId(initialPersonaId);
                  setCreateStarterError(null);
                }}
                creating={creatingStarter}
                error={createStarterError}
              />
            </div>
          ) : loading ? (
            <div
              style={{
                fontSize: 12,
                color: "var(--color-text-secondary)",
                fontFamily: "var(--font-mono)",
                padding: "8px 0",
              }}
            >
              Loading…
            </div>
          ) : automations.length === 0 ? (
            <div
              style={{
                fontSize: 12,
                color: "var(--color-text-secondary)",
                fontFamily: "var(--font-mono)",
                padding: "8px 0",
                lineHeight: 1.6,
              }}
            >
              No automations yet.{" "}
              {blocks.length > 0 && (
                <button
                  type="button"
                  onClick={startNew}
                  style={{
                    background: "none",
                    border: "none",
                    color: "var(--color-accent-text)",
                    cursor: "pointer",
                    fontSize: 12,
                    fontFamily: "var(--font-mono)",
                    padding: 0,
                    textDecoration: "underline",
                  }}
                >
                  Create one
                </button>
              )}
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
              {actionError && (
                <div
                  role="alert"
                  style={{
                    fontSize: 11,
                    fontFamily: "var(--font-mono)",
                    color: "var(--color-error)",
                  }}
                >
                  {actionError}
                </div>
              )}
              {groupAutomationsByPersona(automations, personas).map((group) => (
                <section
                  key={group.key}
                  aria-label={group.heading}
                  style={{ display: "flex", flexDirection: "column", gap: 10 }}
                >
                  <h2
                    data-testid="automation-persona-heading"
                    style={{
                      margin: 0,
                      fontSize: 11,
                      fontWeight: 600,
                      letterSpacing: "0.06em",
                      textTransform: "uppercase",
                      color: "var(--color-text-secondary)",
                    }}
                  >
                    {group.heading}
                  </h2>
                  {group.automations.map((automation) => (
                    <AutomationRow
                      key={automation.id}
                      {...rowProps(automation)}
                      onOpen={(id) => openAutomationView(id)}
                    />
                  ))}
                </section>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
