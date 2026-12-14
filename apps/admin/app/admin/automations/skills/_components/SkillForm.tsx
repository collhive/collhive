"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type {
  BackendSchemasSkillsSkillResponse,
  DeclaredToolIn,
  McpServerResponse,
  ModelListEntry,
  SkillCreate,
  SkillUpdate,
  WrapperResponse,
} from "@collhive/types";
import { Check, Loader2, Sparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { ModelSetting } from "@/app/admin/_components/ModelSetting";
import { Textarea } from "@/app/admin/_components/Textarea";
import { useClient } from "@/lib/client";
import {
  completeEntries,
  entriesEqual,
  type ModelSettingErrorCode,
  modelSettingErrorOf,
} from "@/lib/modelList";
import {
  declaredKey,
  effectiveMutating,
  parseDeclaredKey,
  resolveClassification,
} from "./declaredTools";
import { SkillToolsChecklist, type ToolsSection } from "./SkillToolsChecklist";

interface SkillFormProps {
  skill?: BackendSchemasSkillsSkillResponse;
  onSaved: (skill: BackendSchemasSkillsSkillResponse) => void;
  onCancel: () => void;
}

/** `{server, tool} -> its stored mutating override}` for every (server,
 * tool) pair a skill has EVER been known to declare within this editing
 * session. Deliberately NOT touched by checkbox toggling — see the
 * `originalOverrides` state doc in `SkillForm` for why. */
function overridesFromTools(
  tools: BackendSchemasSkillsSkillResponse["tools"]
): Map<string, boolean | null> {
  const map = new Map<string, boolean | null>();
  for (const t of tools) {
    map.set(declaredKey(t.mcp_server_id, t.mcp_tool), t.mutating);
  }
  return map;
}

/**
 * The admin skill editor. Replaces the old single-tool form + the multi-tool save
 * block — a skill now declares a SET of tools, edited
 * here as a checklist grouped by server (`SkillToolsChecklist`).
 *
 * Attaching a skill to personas happens on the Personas page; the Skills
 * list shows which personas offer each skill. Classification is READ-ONLY here
 * by settled decision — no override control; see
 * `declaredTools.ts`'s `resolveClassification`/`effectiveMutating`.
 */
export function SkillForm({ skill, onSaved, onCancel }: SkillFormProps) {
  const client = useClient();
  const isEdit = !!skill;

  const [displayName, setDisplayName] = useState(skill?.display_name ?? "");
  const [description, setDescription] = useState(skill?.description ?? "");
  const [expects, setExpects] = useState(skill?.expects ?? "");
  // Skills v2. '' (never null) on the wire when
  // unset — the column is NOT NULL DEFAULT ''.
  const [instructions, setInstructions] = useState(skill?.instructions ?? "");
  // The skill's model override: its `models` list, edited
  // through the shared `ModelSetting`. An empty list means "no override" (the
  // offering persona's list runs the skill).
  const [modelOverride, setModelOverride] = useState<ModelListEntry[]>(skill?.models ?? []);
  const [modelError, setModelError] = useState<ModelSettingErrorCode | null>(null);

  // originalOverrides: the current server-truth `mutating` override for
  // every (server, tool) pair the skill has EVER been known to declare in
  // this editing session — populated from `skill.tools` on load and
  // refreshed from the server's response after each successful save.
  // CHECKBOX TOGGLES NEVER MUTATE THIS MAP. This is what makes
  // unchecking-then-rechecking the SAME tool (or removing-then-re-adding a
  // whole server section) restore its ORIGINAL override instead of
  // silently discarding it — without this
  // separation, toggling off and back on would look identical to declaring
  // a genuinely brand-new tool, and the two must not be conflated: a
  // pre-existing declaration's override always resends explicitly; only a
  // pair NEVER seen this session sends explicit `null` (see
  // `buildToolsPayload`).
  const [originalOverrides, setOriginalOverrides] = useState<Map<string, boolean | null>>(() =>
    overridesFromTools(skill?.tools ?? [])
  );
  // checkedKeys: which (server, tool) pairs are currently declared in this
  // DRAFT — pure UI state, flipped by the checklist's checkboxes.
  const [checkedKeys, setCheckedKeys] = useState<Set<string>>(
    () => new Set(overridesFromTools(skill?.tools ?? []).keys())
  );
  const [sections, setSections] = useState<ToolsSection[]>([]);
  const [servers, setServers] = useState<McpServerResponse[]>([]);
  const [wrappers, setWrappers] = useState<WrapperResponse[]>([]);

  const [saving, setSaving] = useState(false);
  const [drafting, setDrafting] = useState(false);
  const [draftError, setDraftError] = useState<string | null>(null);
  const [confirmingDraftReplace, setConfirmingDraftReplace] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    client.admin
      .listMcpServers()
      .then(setServers)
      .catch(() => {});
  }, [client]);

  // Lazy: only fetch the wrapper list once a wrapper-kind section is
  // actually present — most skills declare only native_mcp/local tools,
  // and this list is only consumed for one link's href (an unconditional fetch on every mount was wasted for
  // any such skill). Fetched at most once per mount (wrappersFetchedRef),
  // not re-fetched every time `sections` changes.
  const wrappersFetchedRef = useRef(false);
  const hasWrapperSection = sections.some((s) => s.serverKind === "wrapper");
  useEffect(() => {
    if (wrappersFetchedRef.current || !hasWrapperSection) return;
    wrappersFetchedRef.current = true;
    client.admin
      .listWrappers()
      .then(setWrappers)
      .catch(() => {});
  }, [client, hasWrapperSection]);

  async function loadSection(serverId: string) {
    setSections((prev) =>
      prev.some((s) => s.serverId === serverId)
        ? prev
        : [...prev, { serverId, serverName: serverId, serverKind: "", tools: [], loading: true }]
    );
    try {
      const [server, tools] = await Promise.all([
        client.admin.getMcpServer(serverId),
        client.admin.listMcpServerTools(serverId),
      ]);
      setSections((prev) =>
        prev.map((s) =>
          s.serverId === serverId
            ? {
                serverId,
                // The section header is the server's display name — a
                // server has no other name; see UX.md's
                // Skill editor section.
                serverName: server.display_name,
                serverKind: server.kind,
                tools,
                loading: false,
              }
            : s
        )
      );
    } catch {
      setSections((prev) =>
        prev.map((s) => (s.serverId === serverId ? { ...s, loading: false } : s))
      );
    }
  }

  // Auto-load a section for every server the skill already declares a tool on,
  // once per skill — keyed on skill?.id only, not on skill/loadSection themselves.
  // biome-ignore lint/correctness/useExhaustiveDependencies: re-run only on a genuinely different skill
  useEffect(() => {
    if (!skill) return;
    const serverIds = Array.from(new Set(skill.tools.map((t) => t.mcp_server_id)));
    for (const id of serverIds) {
      loadSection(id);
    }
  }, [skill?.id]);

  function toggleTool(serverId: string, toolName: string) {
    const key = declaredKey(serverId, toolName);
    setCheckedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  }

  // Adds (never removes/toggles-off) — used by the checklist's "declare a
  // tool by name" manual entry (restores the old
  // form's `allowCustom` combobox capability, which the checkbox-only
  // checklist otherwise has no equivalent for). A manually-named tool that
  // isn't in the server's fetched manifest renders the same way a
  // previously-declared-but-now-manifest-missing tool does — see
  // `SkillToolsChecklist.tsx`.
  function addCustomTool(serverId: string, toolName: string) {
    const key = declaredKey(serverId, toolName);
    setCheckedKeys((prev) => (prev.has(key) ? prev : new Set(prev).add(key)));
  }

  function removeSection(serverId: string) {
    setSections((prev) => prev.filter((s) => s.serverId !== serverId));
    setCheckedKeys((prev) => {
      const next = new Set(prev);
      for (const key of Array.from(next)) {
        if (parseDeclaredKey(key).mcpServerId === serverId) next.delete(key);
      }
      return next;
    });
    // originalOverrides is deliberately NOT cleared here — removing a whole
    // server section and later re-adding it (via "Add tools from another
    // server") must restore each tool's original override, not wipe it
    // ("Same path via remove-section-then-re-add").
  }

  const addableServers = servers.filter((s) => !sections.some((sec) => sec.serverId === s.id));

  // Per-tool RESOLVED classification (override ?? the tool's own inferred
  // classification), keyed the same way `checkedKeys`/`originalOverrides`
  // are — built from whatever server sections have loaded so far. Shared
  // between the checklist's per-row labels (computed independently there,
  // from the same two inputs) and the skill-level line below (the skill line must use the SAME basis the rows show, not
  // a cheaper stored-only approximation, or the two can disagree).
  const inferredByKey = new Map<string, boolean | null>();
  for (const section of sections) {
    for (const tool of section.tools) {
      inferredByKey.set(declaredKey(section.serverId, tool.name), tool.mutating ?? null);
    }
  }
  const resolvedDeclared = Array.from(checkedKeys).map((key) => ({
    mutating: resolveClassification(originalOverrides.get(key) ?? null, inferredByKey.get(key)),
  }));
  const effective = effectiveMutating(resolvedDeclared);
  // A skill may declare no tools — it then answers from its
  // instructions, and "no tools" replaces a classification it doesn't have.
  const toolLess = checkedKeys.size === 0;
  let classificationText = "read-only";
  let classificationColor = "var(--color-success)";
  if (toolLess) {
    classificationText = "no tools";
    classificationColor = "var(--color-text-muted)";
  } else if (effective) {
    classificationText = "mutating";
    classificationColor = "var(--color-attention)";
  }
  const firstCheckedKey = Array.from(checkedKeys)[0];

  // The AI-draft-replace guard is a `ConfirmModal` (was a
  // bare `window.confirm`; yes/no confirmations stay
  // modal). Same guard condition as before: only asks when there's
  // an existing description to lose; a blank description drafts straight
  // away.
  async function runDraftDescription() {
    if (!firstCheckedKey) return;
    const { mcpServerId, mcpTool } = parseDeclaredKey(firstCheckedKey);
    setDrafting(true);
    setDraftError(null);
    try {
      const draft = await client.admin.draftSkillDescription({
        mcp_server_id: mcpServerId,
        mcp_tool: mcpTool,
      });
      setDescription(draft.description);
    } catch (e) {
      setDraftError(e instanceof Error ? e.message : "Draft failed");
    } finally {
      setDrafting(false);
    }
  }

  function draftDescription() {
    if (!firstCheckedKey) return;
    if (description) {
      setConfirmingDraftReplace(true);
      return;
    }
    void runDraftDescription();
  }

  function buildToolsPayload(): DeclaredToolIn[] {
    // ALWAYS send an explicit `mutating` — NEVER omit the key. Per DeclaredToolIn's three-state wire
    // contract (backend/schemas/skills.py): an OMITTED key means "infer
    // once now and CACHE the result onto the row" (frozen — never
    // revisited as the tool's own classification changes); an EXPLICIT
    // `null` means "no override — resolve LIVE at dispatch every time".
    // `originalOverrides.get(key) ?? null` resends a pair's ORIGINAL
    // override unchanged if it was ever declared this session (even
    // through an uncheck/recheck or remove-section/re-add cycle — see
    // `originalOverrides`'s doc), or explicit `null` for a genuinely new
    // pair — matching exactly what the earlier single-tool form always
    // sent by default (it never had an "omit" code path either).
    return Array.from(checkedKeys).map((key) => {
      const { mcpServerId, mcpTool } = parseDeclaredKey(key);
      return {
        mcp_server_id: mcpServerId,
        mcp_tool: mcpTool,
        mutating: originalOverrides.get(key) ?? null,
      };
    });
  }

  async function submit() {
    const trimmedDisplayName = displayName.trim();
    if (!trimmedDisplayName) {
      setError("Name is required.");
      return;
    }

    const trimmedDescription = description.trim();
    const trimmedExpects = expects.trim();
    const trimmedInstructions = instructions.trim();
    const tools = buildToolsPayload();

    setSaving(true);
    setError(null);
    setModelError(null);
    try {
      let s: BackendSchemasSkillsSkillResponse;
      if (isEdit) {
        const patch: SkillUpdate = {
          display_name: trimmedDisplayName,
          description: trimmedDescription || null,
          expects: trimmedExpects || null,
          instructions: trimmedInstructions,
          // Sent only when changed (a sent list restamps
          // `subagent_model_updated_at`); `[]` clears the override.
          ...(entriesEqual(modelOverride, skill.models)
            ? {}
            : { models: completeEntries(modelOverride) }),
          tools,
        };
        s = await client.admin.patchSkill(skill.id, patch);
      } else {
        const body: SkillCreate = {
          display_name: trimmedDisplayName,
          description: trimmedDescription || null,
          expects: trimmedExpects || null,
          instructions: trimmedInstructions,
          tools,
        };
        s = await client.admin.createSkill(body);
      }
      // Resync local state from server truth — a brand-new declaration's
      // override is inferred + cached server-side, so both the checklist
      // and the Effective classification line should reflect that
      // immediately rather than waiting on a prop change this component
      // may not re-derive from (same `skill.id` across a save, since
      // SkillsPageInner doesn't remount on save).
      setOriginalOverrides(overridesFromTools(s.tools));
      setCheckedKeys(new Set(overridesFromTools(s.tools).keys()));
      onSaved(s);
    } catch (e) {
      // A refused model override (422) — inline at the setting.
      const refusal = modelSettingErrorOf(e);
      if (refusal) {
        setModelError(refusal.code);
        return;
      }
      setError(
        e instanceof Error ? e.message : isEdit ? "Failed to save skill" : "Failed to create skill"
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <div className="space-y-4">
        <Input
          label="Display name"
          id="form-skill-display-name"
          value={displayName}
          onChange={(e) => setDisplayName(e.target.value)}
          placeholder="Book a meeting"
        />

        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between">
            <label
              className="text-xs font-semibold uppercase tracking-wider"
              style={{ color: "var(--color-text-secondary)" }}
              htmlFor="form-skill-description"
            >
              What this skill does
            </label>
            <button
              type="button"
              disabled={!firstCheckedKey || drafting}
              title={!firstCheckedKey ? "Declare a tool first" : "Draft description with AI"}
              onClick={draftDescription}
              className="flex items-center gap-1 rounded-none px-2 py-0.5 text-xs transition-opacity disabled:opacity-40"
              style={{ color: "var(--color-accent-text)" }}
            >
              {drafting ? <Loader2 size={11} className="animate-spin" /> : <Sparkles size={11} />}
              Draft with AI
            </button>
          </div>
          <textarea
            id="form-skill-description"
            data-agent-id="form-skill-description"
            rows={3}
            className="rounded-none px-3.5 py-2.5 text-[13px] text-[var(--color-text-primary)] outline-none"
            style={{
              background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
              border: "1px solid var(--color-border-dark)",
              resize: "vertical",
              minHeight: "5.5rem",
            }}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
          {draftError && (
            <p className="text-xs" style={{ color: "var(--color-error)" }}>
              {draftError}
            </p>
          )}
          <p className="text-[11px] leading-relaxed" style={{ color: "var(--color-text-muted)" }}>
            Employees read this when they pick the skill with /, and the model reads it when the
            skill runs. Describe what it does — not which endpoints to call.
          </p>
        </div>

        <Textarea
          label="Instructions"
          id="form-skill-instructions"
          rows={5}
          value={instructions}
          onChange={(e) => setInstructions(e.target.value)}
          placeholder="List each invoice with its due date. Report totals in USD."
          helper="The task prompt used whenever this skill runs: what to do, what to include, what to avoid. Task only — no persona, tone or greeting. Leave empty to add nothing."
        />

        <div className="flex flex-col gap-1.5">
          <label
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-secondary)" }}
            htmlFor="form-skill-expects"
          >
            Expects{" "}
            <span
              className="font-normal normal-case tracking-normal"
              style={{ color: "var(--color-text-muted)" }}
            >
              · optional
            </span>
          </label>
          <input
            id="form-skill-expects"
            data-agent-id="form-skill-expects"
            type="text"
            value={expects}
            onChange={(e) => setExpects(e.target.value)}
            placeholder="attendees and a rough time frame"
            className="rounded-none px-3.5 py-2.5 text-[13px] text-[var(--color-text-primary)] outline-none"
            style={{
              background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
              border: "1px solid var(--color-border-dark)",
            }}
          />
          <p className="text-[11px] leading-relaxed" style={{ color: "var(--color-text-muted)" }}>
            A coarse hint, not a schema — the skill always runs against whatever context it gets
            (the chat turn, or an automation&apos;s trigger payload + prior steps). Chat uses it to
            prompt the user for what&apos;s missing; the composer checks it against what upstream
            steps supply.
          </p>
        </div>

        <SkillToolsChecklist
          sections={sections}
          checkedKeys={checkedKeys}
          originalOverrides={originalOverrides}
          wrappers={wrappers}
          onToggle={toggleTool}
          onAddCustomTool={addCustomTool}
          onRemoveSection={removeSection}
          addableServers={addableServers}
          onAddServer={loadSection}
        />

        <div className="flex items-center gap-2.5">
          <span
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-secondary)" }}
          >
            Effective classification
          </span>
          <span
            className="rounded-none px-2 py-0.5 font-mono text-[10px]"
            data-testid="skill-effective-classification"
            style={{
              color: classificationColor,
              background: `color-mix(in srgb, ${classificationColor} 12%, transparent)`,
            }}
          >
            {classificationText}
          </span>
          {toolLess && (
            <span className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
              answers from its instructions, without tool calls
            </span>
          )}
          {!toolLess && effective && (
            <span className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
              read-only automations will refuse this skill
            </span>
          )}
        </div>

        {isEdit && (
          <ModelSetting
            id="form-skill-model"
            label="Override Models"
            description="Optional. Runs this skill on these models instead of the persona's: the first choice, then the models tried in order if it fails. A chain stands for its models."
            emptyMessage="No override — this skill runs on its persona's models."
            value={modelOverride}
            onChange={(v) => {
              setModelOverride(v);
              setModelError(null);
            }}
            error={modelError}
            disabled={saving}
          />
        )}

        {error && (
          <p className="text-xs" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}

        <div className="flex justify-end gap-3 pt-2">
          <Btn variant="ghost" onClick={onCancel}>
            Cancel
          </Btn>
          <Btn onClick={submit} disabled={saving}>
            {saving ? <Loader2 size={14} className="animate-spin" /> : <Check size={14} />}{" "}
            {isEdit ? "Save skill" : "Create"}
          </Btn>
        </div>
      </div>

      {confirmingDraftReplace && (
        <ConfirmModal
          title="Replace description?"
          description="Replace the current description with the AI draft?"
          onCancel={() => setConfirmingDraftReplace(false)}
          onConfirm={() => {
            setConfirmingDraftReplace(false);
            void runDraftDescription();
          }}
          confirmLabel="Replace"
          variant="primary"
          maxWidth={360}
        />
      )}
    </>
  );
}
