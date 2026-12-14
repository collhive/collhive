"use client";

import type {
  BackendSchemasSkillsSkillResponse,
  BlockCreate,
  BlockResponse,
  BlockUpdate,
} from "@collhive/types";
import { Check } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Input } from "@/app/admin/_components/Input";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { useClient } from "@/lib/client";
import type { AiStepSourceValue } from "./AiStepSourceFields";
import { AiStepSourceFields } from "./AiStepSourceFields";
import type { ChatDeliveryConfigValue } from "./ChatDeliveryConfigFields";
import { ChatDeliveryConfigFields } from "./ChatDeliveryConfigFields";
import { ConditionConfigExplainer } from "./ConditionConfigExplainer";
import type { ForEachConfigValue } from "./ForEachConfigFields";
import { ForEachConfigFields } from "./ForEachConfigFields";
import type { ParamRow } from "./ParameterSchemaBuilder";
import {
  buildSchemaFromRows,
  ParameterSchemaBuilder,
  parseSchemaToRows,
} from "./ParameterSchemaBuilder";
import type { WebhookConfigValue } from "./WebhookConfigFields";
import { WebhookConfigFields } from "./WebhookConfigFields";

// The seeded condition/expression block's parameter_schema shape
// (backend/db/seed.py, "If / Else") — mirrored here so the "start from the
// permissive template" prefill reproduces it exactly via the existing
// ParameterSchemaBuilder. Note `outcomes` is descriptive-only (the real
// outcome rows live in automation_paths, not a compose-time param —
// backend/db/seed.py's own comment on this field) and `operator`'s `enum`
// isn't representable by ParamRow's {name,type,required,description} shape
// — both are pre-existing ParameterSchemaBuilder limitations (it already
// drops `enum` for every schema, not just this one), not new gaps.
const CONDITION_PERMISSIVE_PARAMETER_SCHEMA: Record<string, unknown> = {
  type: "object",
  properties: {
    left_ref: {
      type: "string",
      description:
        'Reference to a prior step\'s output value, e.g. "{trigger.count}" or "{some_step.status}".',
    },
    operator: {
      type: "string",
      description: "Comparison operator (gt/lt/eq/ne/gte/lte/contains/matches/is_empty/non_empty).",
    },
    right: {
      type: "string",
      description: "The value to compare against. Not required for is_empty/non_empty.",
    },
    outcomes: {
      type: "array",
      description:
        "The named branches this condition can take (e.g. yes/no) — structurally backed by " +
        "automation_paths; this field documents the shape only.",
    },
  },
  required: ["left_ref", "operator"],
};

const labelClass = "mb-1.5 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-muted)" };
const sectionLabelStyle = { color: "var(--color-text-secondary)" };
const captionStyle = { color: "var(--color-text-muted)" };
const textareaClass =
  "w-full rounded-none px-3.5 py-2.5 font-mono text-sm text-[var(--color-text-primary)] outline-none";
const textareaStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
  resize: "vertical" as const,
  minHeight: "80px",
};
const selectClass =
  "w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none appearance-none";
const selectStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

// Valid (kind, subtype) pairs — mirrors the backend's single source of truth
// (backend.db.constants.AUTOMATION_BLOCK_VALID_SUBTYPES / the
// ck_automation_blocks_kind_subtype DB CHECK). Only what is actually BUILT —
// not an aspirational list. New subtypes are added here once they ship.
// `delivery: webhook` (outbound delivery) was missing
// here — the backend has allowed it since
// migration 0072, so saving an untouched delivery/webhook block silently
// fell back to the kind's only KNOWN subtype ("chat") and wiped its config.
const VALID_SUBTYPES_BY_KIND: Record<string, string[]> = {
  trigger: ["scheduled", "webhook"],
  condition: ["expression"],
  action: ["ai_step"],
  delivery: ["chat", "webhook"],
  for_each: ["for_each"],
};

// trigger/condition/delivery below use the shared `--pill-wash-*` tokens
// (globals.css) rather than a literal `color-mix()`, same reasoning as
// Pill.tsx's own VARIANT_STYLE: same-hue text on a same-hue wash loses
// contrast fast in light theme (measured
// the "trigger" badge failing at 4.06:1 in light with the old literal
// 14% mix; the token drops the wash to transparent there). `action` pairs
// a DIFFERENT hue for text (--color-accent-text) and background
// (--color-warm-authority), and `for_each` is neutral — neither has the
// same-hue bug, so both keep their own literal color-mix.
const KIND_BADGE_COLOR: Record<string, { color: string; background: string }> = {
  trigger: {
    color: "var(--color-info)",
    background: "var(--pill-wash-info)",
  },
  action: {
    color: "var(--color-accent-text)",
    background: "color-mix(in srgb, var(--color-warm-authority) 14%, transparent)",
  },
  condition: {
    color: "var(--color-attention)",
    background: "var(--pill-wash-attention)",
  },
  delivery: {
    color: "var(--color-success)",
    background: "var(--pill-wash-success)",
  },
  for_each: {
    color: "var(--color-text-secondary)",
    background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
  },
};

const DEFAULT_WEBHOOK_CONFIG: WebhookConfigValue = {
  authType: "token",
  signatureHeader: "",
  provider: "",
};
const DEFAULT_CHAT_DELIVERY_CONFIG: ChatDeliveryConfigValue = { conversationMode: "per_run" };
const DEFAULT_FOR_EACH_CONFIG: ForEachConfigValue = { defaultItemCap: "", hardCeiling: "" };

interface BlockConfigSnapshot {
  promptTemplate: string;
  webhookConfig: WebhookConfigValue;
  chatDeliveryConfig: ChatDeliveryConfigValue;
  forEachConfig: ForEachConfigValue;
  configText: string;
  pollInterval: string;
  capsText: string;
  paramRows: ParamRow[];
}

/**
 * Strips the volatile `_id` (`ParameterSchemaBuilder.tsx`'s `newId()`, a
 * random UUID minted fresh every time `parseSchemaToRows` runs) before
 * comparing two `ParamRow[]` for equality. Without this, `dirty` compared
 * `JSON.stringify(paramRows)` against a FRESH `deriveConfigSnapshot(block)`
 * call on every render — and since that fresh call re-parses
 * `block.parameter_schema` into brand-new rows with brand-new random ids
 * every time, the two serializations could never be equal even with zero
 * edits. On stock seed data (`backend/db/seed.py`'s "Scheduled Trigger",
 * the ai_step/condition/for_each blocks — all ship a populated
 * `parameter_schema.properties`), this meant opening ANY of those blocks'
 * edit pages showed "Unsaved changes" with an enabled Save on a
 * completely untouched form, and made the Escape-to-cancel policy a
 * permanent no-op on exactly those pages — the inverse of what this
 * change set out to deliver. `makeBlock()`'s default fixture in
 * `BlockForm.test.tsx` has `parameter_schema: {}` -> `parseSchemaToRows`
 * returns `[]` -> no ids to differ -> every existing dirty/Escape test
 * passed anyway, vacuously.
 */
function stripParamRowIds(rows: ParamRow[]): Omit<ParamRow, "_id">[] {
  return rows.map(({ _id, ...rest }) => rest);
}

/**
 * The pure function behind BOTH the config-side fields'
 * lazy `useState` initial value AND `dirty`'s comparison basis — a single
 * source of truth for "what does `block` say these fields should be",
 * replicating the load-`useEffect` below field-for-field (which stays, for
 * the same reason `ManualWrapperForm.tsx`'s own dirty-derivation comment
 * gives: comparing against a stale, mount-time-only snapshot would read
 * `dirty` as still true right after a successful save, since a fresh
 * `BlockResponse` arrives on the SAME component instance via `onSaved` ->
 * `setBlock`, not a remount — `block.id` doesn't change on save, so
 * `key={block.id}` on the caller doesn't remount `BlockForm` either).
 * Called fresh on every render (cheap — small objects/arrays only) rather
 * than memoised, so it never goes stale.
 */
function deriveConfigSnapshot(block: BlockResponse | null): BlockConfigSnapshot {
  if (!block) {
    return {
      promptTemplate: "",
      webhookConfig: DEFAULT_WEBHOOK_CONFIG,
      chatDeliveryConfig: DEFAULT_CHAT_DELIVERY_CONFIG,
      forEachConfig: DEFAULT_FOR_EACH_CONFIG,
      configText: "",
      pollInterval: "",
      capsText: "",
      paramRows: [],
    };
  }
  const cfg = (block.config as Record<string, unknown>) ?? {};
  const caps = (block.caps as Record<string, unknown>) ?? {};

  let promptTemplate = "";
  let webhookConfig = DEFAULT_WEBHOOK_CONFIG;
  let chatDeliveryConfig = DEFAULT_CHAT_DELIVERY_CONFIG;
  let configText = "";
  let forEachDefaultItemCap = "";

  if (block.subtype === "ai_step") {
    promptTemplate = (cfg.prompt_template as string) ?? "";
  } else if (block.subtype === "webhook") {
    webhookConfig = {
      authType: cfg.auth_type === "hmac" ? "hmac" : "token",
      signatureHeader: (cfg.signature_header as string) ?? "",
      provider: (cfg.provider as string) ?? "",
    };
  } else if (block.subtype === "chat") {
    chatDeliveryConfig = {
      conversationMode: cfg.conversation_mode === "single" ? "single" : "per_run",
    };
  } else if (block.kind === "for_each") {
    forEachDefaultItemCap =
      typeof cfg.default_item_cap === "number" ? String(cfg.default_item_cap) : "";
  } else if (block.kind !== "condition") {
    configText = Object.keys(cfg).length > 0 ? JSON.stringify(cfg, null, 2) : "";
  }

  let pollInterval = "";
  let capsText = "";
  let forEachHardCeiling = "";
  if (block.kind === "for_each") {
    forEachHardCeiling = typeof caps.hard_ceiling === "number" ? String(caps.hard_ceiling) : "";
  } else if (typeof caps.poll_interval_seconds === "number") {
    pollInterval = String(caps.poll_interval_seconds);
  } else if (Object.keys(caps).length > 0) {
    capsText = JSON.stringify(caps, null, 2);
  }

  return {
    promptTemplate,
    webhookConfig,
    chatDeliveryConfig,
    forEachConfig: { defaultItemCap: forEachDefaultItemCap, hardCeiling: forEachHardCeiling },
    configText,
    pollInterval,
    capsText,
    paramRows: parseSchemaToRows(block.parameter_schema as Record<string, unknown>),
  };
}

/**
 * The block editor's right-hand detail pane — full page, no modal. Replaces `BlockFormModal`, which is
 * retired in this change; the field-building logic (`buildConfig`/
 * `buildCaps`) is carried over verbatim, only the chrome changed (a page
 * section instead of a centered dialog) and the ai_step Source section is
 * now the real picker (`AiStepSourceFields`) instead of the earlier stopgap
 * plain `<select>` pair.
 *
 * Always editable, mirroring `../../skills/_components/SkillForm.tsx` — the
 * page's `AutomationsPageInner` renders exactly one `BlockForm` at a time
 * (new or edit), never a read-only view state.
 *
 * **`StickySaveBar` with derived `dirty` (its ~20 useState
 * fields populate post-mount, so dirty is derived by comparison):** replaces the hand-rolled
 * Cancel/Save footer. `dirty` compares every field's CURRENT state against
 * `deriveConfigSnapshot(block)` (config-side fields) or `block` directly
 * (kind/subtype/displayName/description/enabled/source/sourceSkillId) —
 * same "compare against `initial`" shape `ManualWrapperForm.tsx` uses, not
 * the `onChangeCapture` heuristic that shape replaced there (misses a
 * button-driven mutation like "Add operation"/here, "Use permissive
 * template"). The same `deriveConfigSnapshot` call also seeds each
 * config-side field's lazy `useState` initial value, which incidentally
 * fixes the "post-mount population" flash — these
 * fields now render their real value on the FIRST paint instead of blank
 * then repopulated a tick later by the load effect (kept, for the
 * post-save case — see that function's own doc).
 *
 * **Escape policy:** mirrors the sitewide rule
 * decided for `InlinePanel`/`InlineEditorBand` (2026-09-14) —
 * Escape triggers Cancel only when the form is NOT dirty; once dirty,
 * Escape is a no-op and Cancel is the explicit way out. `BlockForm` is a
 * full route page, not an overlay `InlinePanel` replaces, so this listens
 * on `window` rather than using `useInlineFocusTrap` (no Tab-wrap/steal-
 * initial-focus behaviour belongs on a whole page — nothing else on it
 * would remain reachable).
 */
export function BlockForm({
  block,
  onSaved,
  onCancel,
}: {
  block: BlockResponse | null;
  onSaved: (b: BlockResponse) => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const isEdit = block !== null;

  const [kind, setKind] = useState<string>(block?.kind ?? "action");
  const [subtype, setSubtype] = useState(block?.subtype ?? "ai_step");
  const [displayName, setDisplayName] = useState(block?.display_name ?? "");
  const [description, setDescription] = useState(block?.description ?? "");
  const [enabled, setEnabled] = useState(block?.enabled ?? true);

  // ai_step Source — required for kind=action/
  // subtype=ai_step, forbidden otherwise (see validate_ai_step_source_pairing).
  const [source, setSource] = useState<AiStepSourceValue>(
    (block?.source as AiStepSourceValue) ?? ""
  );
  const [sourceSkillId, setSourceSkillId] = useState<string>(block?.source_skill_id ?? "");
  const [skills, setSkills] = useState<BackendSchemasSkillsSkillResponse[]>([]);

  useEffect(() => {
    client.admin
      .listSkills()
      .then(setSkills)
      .catch(() => setSkills([]));
  }, [client]);

  // Switching Source clears the OTHER mode's field rather than leaving it
  // stale in draft state (UX.md "Switching Source clears the OTHER mode's
  // field" — this was documented but never
  // actually implemented, so flipping back to Library skill after visiting
  // Free prompt re-showed the previously-picked skill as selected without
  // having been re-confirmed). `submit()` already derives the wire value
  // from `source` alone at save time, so this is purely about not showing a
  // stale pick in the picker.
  function handleSourceChange(next: "library_skill" | "free_prompt") {
    setSource(next);
    if (next === "free_prompt") setSourceSkillId("");
  }

  // config: for ai_step subtype expose prompt_template; for subtype=webhook
  // (both trigger/webhook — inbound — and delivery/webhook — outbound)
  // expose the shared auth-method fields — identical
  // auth_type/signature_header shape on both sides, but NOT an exact
  // mirror: validate_webhook_delivery_config (outbound) is a strict subset
  // of validate_webhook_config (inbound) — it has no `provider` field.
  // `provider` is a trigger-only cosmetic label the outbound send path
  // never reads (see ARCHITECTURE.md's
  // narrower "identical auth_type/signature_header shape" phrasing, which
  // this now matches); otherwise generic JSON
  // Lazy initial value = deriveConfigSnapshot(block) — on
  // the very first render, not a blank default the load effect below then
  // overwrites a tick later (the "post-mount population" flash;
  // see deriveConfigSnapshot's own doc). Only ever read as an INITIAL value
  // here — `useState`'s argument is ignored on every render after the
  // first, so the effect below staying keyed on `[block]` is still what
  // re-syncs these after a successful save (same instance, new `block`).
  const [promptTemplate, setPromptTemplate] = useState<string>(
    () => deriveConfigSnapshot(block).promptTemplate
  );
  const [webhookConfig, setWebhookConfig] = useState<WebhookConfigValue>(
    () => deriveConfigSnapshot(block).webhookConfig
  );
  const [webhookConfigError, setWebhookConfigError] = useState<string | null>(null);
  const [chatDeliveryConfig, setChatDeliveryConfig] = useState<ChatDeliveryConfigValue>(
    () => deriveConfigSnapshot(block).chatDeliveryConfig
  );
  const [forEachConfig, setForEachConfig] = useState<ForEachConfigValue>(
    () => deriveConfigSnapshot(block).forEachConfig
  );
  const [forEachConfigError, setForEachConfigError] = useState<string | null>(null);
  const [configText, setConfigText] = useState<string>(
    () => deriveConfigSnapshot(block).configText
  );
  const [configError, setConfigError] = useState<string | null>(null);

  // caps: simple poll_interval_seconds field mapped into caps object
  const [pollInterval, setPollInterval] = useState<string>(
    () => deriveConfigSnapshot(block).pollInterval
  );
  const [capsText, setCapsText] = useState<string>(() => deriveConfigSnapshot(block).capsText);
  const [capsError, setCapsError] = useState<string | null>(null);

  // parameter_schema: structured builder
  const [paramRows, setParamRows] = useState<ParamRow[]>(
    () => deriveConfigSnapshot(block).paramRows
  );

  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Re-syncs the config-side fields whenever `block` changes
  // (delegates to deriveConfigSnapshot instead of re-deriving the
  // same branching inline, so this can never drift from what the lazy
  // `useState` initializers above and `dirty` below compare against). A
  // no-op on ordinary mount (those initializers already seeded from the
  // SAME snapshot); what this exists for is the post-save case — a fresh
  // `BlockResponse` lands on the SAME component instance via `onSaved` ->
  // the caller's `setBlock` (block.id is unchanged, so `key={block.id}`
  // doesn't remount this component) and these fields re-sync to it.
  useEffect(() => {
    if (!block) return;
    const snap = deriveConfigSnapshot(block);
    setPromptTemplate(snap.promptTemplate);
    setSource((block.source as AiStepSourceValue) ?? "");
    setSourceSkillId(block.source_skill_id ?? "");
    setWebhookConfig(snap.webhookConfig);
    setChatDeliveryConfig(snap.chatDeliveryConfig);
    setForEachConfig(snap.forEachConfig);
    setConfigText(snap.configText);
    setPollInterval(snap.pollInterval);
    setCapsText(snap.capsText);
    setParamRows(snap.paramRows);
  }, [block]);

  // `dirty` — compares every field's current state
  // against `block` (the simple fields) or a fresh deriveConfigSnapshot
  // (the config-side ones), same "compare against initial" shape
  // ManualWrapperForm.tsx uses. Recomputed every render, deliberately not
  // memoised on a frozen mount-time snapshot — see deriveConfigSnapshot's
  // own doc for why a frozen snapshot would read `dirty` wrong right after
  // a successful save.
  const initialSnapshot = deriveConfigSnapshot(block);
  const dirty =
    kind !== (block?.kind ?? "action") ||
    subtype !== (block?.subtype ?? "ai_step") ||
    displayName !== (block?.display_name ?? "") ||
    description !== (block?.description ?? "") ||
    enabled !== (block?.enabled ?? true) ||
    source !== ((block?.source as AiStepSourceValue) ?? "") ||
    sourceSkillId !== (block?.source_skill_id ?? "") ||
    promptTemplate !== initialSnapshot.promptTemplate ||
    JSON.stringify(webhookConfig) !== JSON.stringify(initialSnapshot.webhookConfig) ||
    JSON.stringify(chatDeliveryConfig) !== JSON.stringify(initialSnapshot.chatDeliveryConfig) ||
    JSON.stringify(forEachConfig) !== JSON.stringify(initialSnapshot.forEachConfig) ||
    configText !== initialSnapshot.configText ||
    pollInterval !== initialSnapshot.pollInterval ||
    capsText !== initialSnapshot.capsText ||
    JSON.stringify(stripParamRowIds(paramRows)) !==
      JSON.stringify(stripParamRowIds(initialSnapshot.paramRows));

  // Escape policy — mirrors the sitewide InlinePanel/
  // InlineEditorBand rule (decision 2026-09-14): Escape cancels
  // only while the form is clean; once dirty, Escape is a no-op and
  // Cancel is the explicit way out. A plain `window` listener, not
  // `useInlineFocusTrap` — this is a full route page, not an overlay, so
  // no Tab-wrap/steal-initial-focus behaviour belongs here. `dirty`/
  // `onCancel` are read through refs so the listener (attached once) always
  // sees the latest values without re-attaching on every keystroke.
  //
  // Gated on "no dialog open": `ConfirmModal`'s own document-capture Escape listener
  // returns WITHOUT `stopImmediatePropagation` while `dismissBlocked`
  // (busy — e.g. `DeleteBlockModal` mid-delete), since it only skips the
  // dismiss call there, not the propagation stop that normally prevents
  // exactly this — the event still reaches this page-level listener, and
  // this form navigated the page away out from under an in-flight
  // delete. A `role="dialog"` anywhere in the DOM means SOME dialog owns
  // Escape right now, blocked or not — this page-level handler defers
  // to it unconditionally rather than trying to special-case
  // `dismissBlocked`, which only `ConfirmModal` itself knows about.
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape" || dirtyRef.current) return;
      if (document.querySelector('[role="dialog"]')) return;
      onCancelRef.current();
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  // Options for the current kind — recomputed on every render, not stored in
  // state (it's a pure function of `kind`).
  const validSubtypes = VALID_SUBTYPES_BY_KIND[kind] ?? [];

  // Keep subtype in sync when kind changes: if the currently-selected
  // subtype isn't valid for the new kind (e.g. switching action -> trigger),
  // fall back to the new kind's first valid option (or "" if it has none
  // yet).
  //
  // A block loaded for editing always has an already-valid pair — but a
  // React effect with a dependency array still fires once on MOUNT, not
  // only on a later change of `kind`. Before the fix,
  // this ran unconditionally on mount and — because `VALID_SUBTYPES_BY_KIND`
  // was itself missing `delivery: webhook` at the time — rewrote a freshly
  // loaded `delivery/webhook` block's subtype to "chat" before the admin
  // touched anything, so a zero-edit Save silently converted the block and
  // wiped its config. An EXISTING block's stored (kind, subtype) is
  // guaranteed valid (it passed this same validation on save) and must
  // never be rewritten just because the component mounted — only an
  // actual kind change from here on should touch subtype.
  //
  // The first fix used a bare `useRef(true)` consumed on the effect's first
  // firing — unsound under React StrictMode (`apps/admin`'s Next 16 dev
  // default), which double-invokes a mount effect with no cleanup (run,
  // simulate unmount, run again) before `kind` has genuinely changed at
  // all: a one-shot flag is consumed by the FIRST of those two firings, so
  // the SECOND ran the sync for real and could still rewrite a stored
  // subtype outside `VALID_SUBTYPES_BY_KIND` on load. Fixed by keying the skip on (block identity,
  // last-recorded kind) instead of a one-shot flag: a firing is a no-op
  // unless BOTH differ from what was last recorded. Neither differs for
  // either of the two StrictMode mount firings (same block, same `kind` —
  // nothing changed between them), so both correctly no-op; a later,
  // genuine kind edit by the admin changes `kind` alone, which does not
  // match the last-recorded pair, so it runs. `block?.id` is tracked
  // defensively even though the page always remounts via `key={block.id}`
  // when switching edit targets (verified unchanged by this fix) — this
  // keeps the guard correct on its own even if that key were ever dropped.
  const kindSyncStateRef = useRef<{ blockId: string | undefined; lastKind: string }>({
    blockId: block?.id,
    lastKind: kind,
  });
  useEffect(() => {
    const blockId = block?.id;
    const prevState = kindSyncStateRef.current;
    const unchanged = prevState.blockId === blockId && prevState.lastKind === kind;
    kindSyncStateRef.current = { blockId, lastKind: kind };
    if (unchanged) return;
    if (prevState.blockId !== blockId) return; // new identity: stored pair already valid, nothing to sync
    const valid = VALID_SUBTYPES_BY_KIND[kind] ?? [];
    setSubtype((prev) => (valid.includes(prev) ? prev : (valid[0] ?? "")));
  }, [kind, block?.id]);

  const showAiStep = subtype === "ai_step";
  const showWebhook = subtype === "webhook";
  const showChatDelivery = subtype === "chat";
  const showForEach = kind === "for_each";
  const showCondition = kind === "condition";

  // Additional (unmanaged) config/caps keys already stored on the block
  // being edited that the dedicated for_each/condition editors don't
  // surface fields for, so the merge-preserve behaviour in
  // buildConfig/buildCaps below isn't invisible to the admin.
  const existingConfigKeys = Object.keys((block?.config as Record<string, unknown>) ?? {});
  const existingCapsKeys = Object.keys((block?.caps as Record<string, unknown>) ?? {});
  const forEachUnknownKeys = [
    ...existingConfigKeys.filter((k) => k !== "default_item_cap"),
    ...existingCapsKeys.filter((k) => k !== "hard_ceiling"),
  ];
  const conditionUnknownKeys = existingConfigKeys;

  function buildConfig(): Record<string, unknown> | false {
    if (showAiStep) {
      return promptTemplate.trim() ? { prompt_template: promptTemplate.trim() } : {};
    }
    if (showWebhook) {
      if (webhookConfig.authType === "hmac" && !webhookConfig.signatureHeader.trim()) {
        setWebhookConfigError("Signature header is required for HMAC auth.");
        return false;
      }
      setWebhookConfigError(null);
      const cfg: Record<string, unknown> = { auth_type: webhookConfig.authType };
      if (webhookConfig.authType === "hmac") {
        cfg.signature_header = webhookConfig.signatureHeader.trim();
        if (webhookConfig.provider.trim()) cfg.provider = webhookConfig.provider.trim();
      }
      return cfg;
    }
    if (showChatDelivery) {
      // conversation_mode is OPTIONAL on the backend (missing → per_run,
      // the fail-safe default) — omit the key entirely for the default so
      // a newly-created block's config matches the seeded block's shape
      // ({}), and only set it explicitly for the non-default choice.
      return chatDeliveryConfig.conversationMode === "single"
        ? { conversation_mode: "single" }
        : {};
    }
    if (showForEach) {
      // This editor owns ONLY `default_item_cap` — any other key already in
      // the block's stored config must round-trip untouched rather than
      // being silently dropped on save.
      const preserved = Object.fromEntries(
        Object.entries((block?.config as Record<string, unknown>) ?? {}).filter(
          ([k]) => k !== "default_item_cap"
        )
      );
      const raw = forEachConfig.defaultItemCap.trim();
      if (!raw) {
        setForEachConfigError(null);
        return { ...preserved };
      }
      const n = Number(raw);
      if (!Number.isInteger(n) || n <= 0) {
        setForEachConfigError("Default item cap must be a positive whole number.");
        return false;
      }
      setForEachConfigError(null);
      return { ...preserved, default_item_cap: n };
    }
    if (showCondition) {
      // Permissive default: no fixed config — value/operator/threshold
      // are all bound by the user via parameter_schema at compose time. Pass
      // whatever is already stored straight through untouched instead of
      // wiping it to {} — a condition block can carry a restricted-variant
      // config this editor has no fields for.
      return { ...((block?.config as Record<string, unknown>) ?? {}) };
    }
    const t = configText.trim();
    if (!t) return {};
    try {
      const parsed = JSON.parse(t) as unknown;
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        setConfigError("Must be a JSON object");
        return false;
      }
      setConfigError(null);
      return parsed as Record<string, unknown>;
    } catch {
      setConfigError("Invalid JSON");
      return false;
    }
  }

  function buildCaps(): Record<string, unknown> | false {
    if (showForEach) {
      // Same preserve-unknown-keys rule as buildConfig's for_each branch
      // above — this editor owns ONLY `hard_ceiling`.
      const preserved = Object.fromEntries(
        Object.entries((block?.caps as Record<string, unknown>) ?? {}).filter(
          ([k]) => k !== "hard_ceiling"
        )
      );
      const raw = forEachConfig.hardCeiling.trim();
      if (!raw) {
        setForEachConfigError(null);
        return { ...preserved };
      }
      const n = Number(raw);
      if (!Number.isInteger(n) || n <= 0) {
        setForEachConfigError("Hard ceiling must be a positive whole number.");
        return false;
      }
      setForEachConfigError(null);
      return { ...preserved, hard_ceiling: n };
    }
    // The Poll Interval + generic Caps escape hatch below is rendered ONLY
    // for kind=trigger (`caps.poll_interval_seconds`
    // is read exclusively off a TRIGGER step's block, backend/automations/
    // scheduler.py; no other kind's runtime code reads `caps` at all besides
    // for_each's `hard_ceiling`, handled above). For every other kind, pass
    // whatever caps are already stored straight through untouched rather
    // than wiping them via a field that isn't shown — same preserve
    // discipline as buildConfig's condition branch.
    if (kind !== "trigger") {
      return { ...((block?.caps as Record<string, unknown>) ?? {}) };
    }
    // prefer poll_interval_seconds field if filled
    if (pollInterval.trim()) {
      const n = Number(pollInterval.trim());
      if (Number.isNaN(n) || n <= 0) {
        setCapsError("Must be a positive number");
        return false;
      }
      setCapsError(null);
      return { poll_interval_seconds: n };
    }
    const t = capsText.trim();
    if (!t) return {};
    try {
      const parsed = JSON.parse(t) as unknown;
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        setCapsError("Must be a JSON object");
        return false;
      }
      setCapsError(null);
      return parsed as Record<string, unknown>;
    } catch {
      setCapsError("Invalid JSON");
      return false;
    }
  }

  async function submit() {
    if (!displayName.trim() || !subtype.trim() || !kind) {
      setError("Kind, subtype, and display name are required.");
      return;
    }
    if (showAiStep && !source) {
      setError("Source is required for an ai_step block.");
      return;
    }
    if (showAiStep && source === "library_skill" && !sourceSkillId) {
      setError("Skill is required when source is library_skill.");
      return;
    }
    const cfg = buildConfig();
    if (cfg === false) return;
    const caps = buildCaps();
    if (caps === false) return;

    const schema = buildSchemaFromRows(paramRows);
    const parameterSchema =
      Object.keys(schema.properties).length > 0 ? (schema as Record<string, unknown>) : null;

    // ai_step Source — required for kind=action/subtype=ai_step, forbidden
    // (explicit null) otherwise, so switching kind away from ai_step in the
    // same PATCH clears it rather than leaving a stale value the
    // effective-state validator would then reject.
    const sourceValue = showAiStep ? source || null : null;
    const sourceSkillValue =
      showAiStep && source === "library_skill" ? sourceSkillId || null : null;
    // max_autonomy is a read-only display for ai_step (MaxAutonomy has
    // exactly one member — no admin control, same call as for
    // classification; see UX.md), and NULL for every other kind — never
    // taken from user input.
    const maxAutonomyValue = showAiStep ? "read_only" : null;

    setSaving(true);
    setError(null);
    try {
      if (isEdit && block) {
        const body: BlockUpdate = {
          kind,
          subtype: subtype.trim(),
          display_name: displayName.trim(),
          description: description.trim() || null,
          config: cfg,
          parameter_schema: parameterSchema,
          max_autonomy: maxAutonomyValue,
          caps,
          enabled,
          source: sourceValue,
          source_skill_id: sourceSkillValue,
        };
        const updated = await client.admin.updateAutomationBlock(block.id, body);
        onSaved(updated);
      } else {
        const body: BlockCreate = {
          kind,
          subtype: subtype.trim(),
          display_name: displayName.trim(),
          description: description.trim() || null,
          config: cfg,
          parameter_schema: parameterSchema,
          max_autonomy: maxAutonomyValue,
          caps,
          enabled,
          source: sourceValue,
          source_skill_id: sourceSkillValue,
        };
        const created = await client.admin.createAutomationBlock(body);
        onSaved(created);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save block");
    } finally {
      setSaving(false);
    }
  }

  const badge = KIND_BADGE_COLOR[kind] ?? KIND_BADGE_COLOR.for_each;

  return (
    <div className="space-y-4">
      {/* Kind badge + enabled state — informational header row echoed from
          the design's "action" / "trigger" pills next to the block name.
          The name/breadcrumb/delete button live in AutomationsPageInner
          (the page owns page-level chrome); this component owns the form
          body only. */}
      <div className="flex items-center gap-2">
        <span
          className="rounded-none px-2 py-0.5 font-mono text-[10px]"
          style={{ color: badge.color, background: badge.background }}
        >
          {kind}
        </span>
        <span
          className="rounded-none border px-2 py-0.5 font-mono text-[10px]"
          style={{ color: "var(--color-text-secondary)", borderColor: "var(--color-border-dark)" }}
        >
          {enabled ? "enabled" : "disabled"}
        </span>
      </div>

      {/* Kind */}
      <div>
        <label className={labelClass} style={labelStyle} htmlFor="form-block-kind">
          Kind
        </label>
        <select
          id="form-block-kind"
          data-agent-id="form-block-kind"
          className={selectClass}
          style={selectStyle}
          value={kind}
          onChange={(e) => setKind(e.target.value)}
        >
          <option value="trigger">trigger</option>
          <option value="condition">condition</option>
          <option value="action">action</option>
          <option value="delivery">delivery</option>
          <option value="for_each">for_each</option>
        </select>
      </div>

      {/* Subtype — options depend on the selected kind (validated closed set) */}
      <div>
        <label className={labelClass} style={labelStyle} htmlFor="form-block-subtype">
          Subtype
        </label>
        <select
          id="form-block-subtype"
          data-agent-id="form-block-subtype"
          className={selectClass}
          style={selectStyle}
          value={subtype}
          onChange={(e) => setSubtype(e.target.value)}
          disabled={validSubtypes.length === 0}
        >
          {validSubtypes.length === 0 ? (
            <option value="">No subtypes built yet for this kind</option>
          ) : (
            validSubtypes.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))
          )}
        </select>
        {validSubtypes.length === 0 && (
          <p className="mt-1 text-xs" style={captionStyle}>
            No {kind} subtypes are built yet.
          </p>
        )}
      </div>

      {/* Display Name */}
      <Input
        label="Display Name"
        id="form-block-display-name"
        value={displayName}
        onChange={(e) => setDisplayName(e.target.value)}
        placeholder="My Action Block"
      />

      {/* Description */}
      <div>
        <label className={labelClass} style={labelStyle} htmlFor="form-block-description">
          Description (optional)
        </label>
        <textarea
          id="form-block-description"
          data-agent-id="form-block-description"
          className={textareaClass}
          style={{ ...textareaStyle, minHeight: "60px" }}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="What this block does"
        />
      </div>

      {/* Config */}
      {showAiStep ? (
        <AiStepSourceFields
          source={source}
          onSourceChange={handleSourceChange}
          sourceSkillId={sourceSkillId}
          onSourceSkillIdChange={setSourceSkillId}
          promptTemplate={promptTemplate}
          onPromptTemplateChange={setPromptTemplate}
          skills={skills}
        />
      ) : showWebhook ? (
        <WebhookConfigFields
          value={webhookConfig}
          onChange={setWebhookConfig}
          error={webhookConfigError}
        />
      ) : showChatDelivery ? (
        <ChatDeliveryConfigFields value={chatDeliveryConfig} onChange={setChatDeliveryConfig} />
      ) : showForEach ? (
        <div>
          <ForEachConfigFields
            value={forEachConfig}
            onChange={setForEachConfig}
            error={forEachConfigError}
          />
          {forEachUnknownKeys.length > 0 && (
            <p
              className="mt-2 text-xs"
              data-agent-id="for-each-unknown-config-keys-note"
              style={captionStyle}
            >
              Additional config keys present (preserved as-is, not editable here):{" "}
              {forEachUnknownKeys.join(", ")}
            </p>
          )}
        </div>
      ) : showCondition ? (
        <div>
          <ConditionConfigExplainer
            onUsePermissiveTemplate={() =>
              setParamRows(parseSchemaToRows(CONDITION_PERMISSIVE_PARAMETER_SCHEMA))
            }
          />
          {conditionUnknownKeys.length > 0 && (
            <p
              className="mt-2 text-xs"
              data-agent-id="condition-unknown-config-keys-note"
              style={captionStyle}
            >
              Additional config keys present (preserved as-is, not editable here):{" "}
              {conditionUnknownKeys.join(", ")}
            </p>
          )}
        </div>
      ) : (
        <div>
          <label className={labelClass} style={labelStyle} htmlFor="form-block-config">
            Config (JSON object, optional)
          </label>
          <textarea
            id="form-block-config"
            data-agent-id="form-block-config"
            className={textareaClass}
            style={{
              ...textareaStyle,
              border: configError
                ? "1px solid var(--color-error)"
                : "1px solid var(--color-border-dark)",
            }}
            value={configText}
            onChange={(e) => {
              setConfigText(e.target.value);
              setConfigError(null);
            }}
            placeholder="{}"
          />
          {configError && (
            <p className="mt-1 text-xs" style={{ color: "var(--color-error)" }}>
              {configError}
            </p>
          )}
        </div>
      )}

      {/* Caps — poll_interval_seconds shortcut. Scoped to kind=trigger only
          — neither the ai_step, condition, nor
          delivery designs draw this section, and poll_interval_seconds is
          meaningless outside a trigger's own scheduling (see the comment on
          buildCaps' `kind !== "trigger"` branch above; UX.md documents this
          scoping decision). for_each owns caps.hard_ceiling via
          ForEachConfigFields above instead and is excluded the same
          way, since it is never kind=trigger. */}
      {kind === "trigger" && (
        <div>
          <label className={labelClass} style={labelStyle} htmlFor="form-block-poll-interval">
            Poll Interval (seconds, optional)
          </label>
          <Input
            label=""
            id="form-block-poll-interval"
            value={pollInterval}
            onChange={(e) => {
              setPollInterval(e.target.value);
              setCapsError(null);
              if (e.target.value.trim()) setCapsText("");
            }}
            placeholder="e.g. 300"
          />
          {!pollInterval.trim() && (
            <>
              <label className={`mt-2 ${labelClass}`} style={labelStyle} htmlFor="form-block-caps">
                Caps (JSON object, optional)
              </label>
              <textarea
                id="form-block-caps"
                data-agent-id="form-block-caps"
                className={textareaClass}
                style={{
                  ...textareaStyle,
                  minHeight: "60px",
                  border: capsError
                    ? "1px solid var(--color-error)"
                    : "1px solid var(--color-border-dark)",
                }}
                value={capsText}
                onChange={(e) => {
                  setCapsText(e.target.value);
                  setCapsError(null);
                }}
                placeholder="{}"
              />
              {capsError && (
                <p className="mt-1 text-xs" style={{ color: "var(--color-error)" }}>
                  {capsError}
                </p>
              )}
            </>
          )}
        </div>
      )}

      {/* Parameters */}
      <div>
        <ParameterSchemaBuilder rows={paramRows} onChange={setParamRows} />
        <p className="mt-1.5 text-[11px] leading-relaxed" style={captionStyle}>
          These become the inputs a user fills in when enabling an automation built on this block.
        </p>
      </div>

      {/* Autonomy — read-only display: MaxAutonomy has
          exactly one member (read_only) and this change adds no override
          control (same call as for classification; see UX.md). Shown
          only for ai_step — the only block kind the runner ever reads
          max_autonomy from (backend/automations/graph_runner.py). */}
      {showAiStep && (
        <div>
          <span className={labelClass} style={sectionLabelStyle}>
            Autonomy
          </span>
          <div
            className="rounded-none border px-4 py-3.5"
            style={{ borderColor: "var(--color-border-dark)" }}
          >
            <div className="flex items-center gap-2.5">
              {/* --pill-wash-success, not
                  the literal color-mix this used to carry — same
                  same-hue-wash contrast bug as KIND_BADGE_COLOR above;
                  measured failing at 4.3:1 in light. */}
              <span
                className="rounded-none px-2 py-0.5 font-mono text-[10px]"
                style={{
                  color: "var(--color-success)",
                  background: "var(--pill-wash-success)",
                }}
              >
                max autonomy · read-only
              </span>
              <span className="text-[11px]" style={captionStyle}>
                enforced per tool call, in infrastructure
              </span>
            </div>
            <p className="mt-2 text-[11px] leading-relaxed" style={captionStyle}>
              {source === "library_skill"
                ? "Under this cap a mutating (or unclassified) skill is refused at dispatch — the block cannot raise it; only the ceiling itself can."
                : "A free-prompt step makes no tool calls, so the cap is moot here — it binds the moment the source is a skill."}
            </p>
          </div>
        </div>
      )}

      {/* Used in — existing blocks only; a new block has used_in=0.
          `used_in`/`used_in_names` carry Pydantic defaults, so the generated type marks them optional even though the
          service always populates them — `?? 0`/`?? []` covers a
          not-yet-refreshed BlockResponse shape defensively. `used_in_names`
          is capped server-side (AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT) — `used_in` stays the TRUE total count
          even when more automations use the block than names are shown. */}
      {isEdit && block && (
        <div>
          <span className={labelClass} style={sectionLabelStyle}>
            Used in
          </span>
          <div className="flex flex-wrap items-center gap-2">
            {/* Keyed by name+index, not name alone: `automations.display_name` carries no uniqueness
                constraint, so two distinct automations can share a name and
                collide as React keys. The list is a static, non-reorderable
                snapshot from the current BlockResponse (no add/remove/
                reorder within a render), so folding the index into the key
                is safe here — matches the precedent in
                AutomationGraphIssuesPanel.tsx. */}
            {(block.used_in_names ?? []).map((name, i) => (
              <span
                // biome-ignore lint/suspicious/noArrayIndexKey: see the comment above the .map().
                key={`${name}-${i}`}
                className="rounded-none border px-2.5 py-1 text-[11px]"
                style={{
                  color: "var(--color-text-secondary)",
                  borderColor: "var(--color-border-dark)",
                }}
              >
                {name}
              </span>
            ))}
            {(block.used_in ?? 0) > 0 ? (
              <span className="text-[11px]" style={captionStyle}>
                Deleting an in-use block is refused.
              </span>
            ) : (
              <span className="text-[11px]" style={captionStyle}>
                Not used by any automation yet.
              </span>
            )}
          </div>
        </div>
      )}

      {/* Enabled toggle */}
      <div className="flex items-center gap-3">
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          data-agent-id="form-block-enabled"
          onClick={() => setEnabled((v) => !v)}
          className="relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full transition-colors"
          style={{
            background: enabled
              ? "var(--color-success)"
              : "color-mix(in srgb, var(--color-text-primary) 12%, transparent)",
          }}
        >
          <span
            className="inline-block h-4 w-4 translate-y-0.5 rounded-full bg-white shadow transition-transform"
            style={{ transform: `translateX(${enabled ? "18px" : "2px"})` }}
          />
        </button>
        <span className="text-sm" style={{ color: "var(--color-text-secondary)" }}>
          Enabled
        </span>
      </div>

      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      <div className="pt-2">
        <StickySaveBar
          mode={isEdit ? "edit" : "create"}
          dirty={dirty}
          saving={saving}
          onCancel={onCancel}
          onSave={submit}
          saveLabel="Save block"
          savingLabel="Saving…"
          saveIcon={<Check size={14} />}
          note={isEdit ? undefined : "Nothing is created until you press Save block."}
          cancelAlwaysEnabled
        />
      </div>
    </div>
  );
}
