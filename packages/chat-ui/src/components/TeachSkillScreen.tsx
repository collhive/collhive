import type { CollHiveClient } from "@collhive/api-client";
import type { EmployeeSkill } from "@collhive/chat-core";
import type { EmployeePersona, TeachableServer } from "@collhive/types";
import { ArrowLeft } from "lucide-react";
import type React from "react";
import { useEffect, useState } from "react";
import { apiErrorMessage } from "../apiError";
import { chatButtonStyle } from "../chatControlStyles";
import { teachableToolKey } from "../teachableToolKey";
import DeleteSkillModal from "./DeleteSkillModal";
import TeachableToolsChecklist from "./TeachableToolsChecklist";

interface Props {
  client: CollHiveClient;
  persona: EmployeePersona;
  /** The skill being edited, or null when creating a new one — prefills
   * every field and switches the primary action to "Save changes" plus a
   * "Delete skill" affordance. */
  editingSkill: EmployeeSkill | null;
  onClose: () => void;
  /** Called after a successful create/update/delete — the caller closes
   * this screen and refetches the sidebar's skill list. */
  onSaved: () => void;
  /** Whether the form differs from what it opened with: the
   * chat panel asks "Discard changes?" before leaving while it does. */
  onDirtyChange?: (dirty: boolean) => void;
}

/** One `(mcp_server_id, mcp_tool)` pair, keyed and deduped exactly like
 * `PersonalSkillToolIn`'s own validator requires (`_assert_no_duplicate_pairs`) — the single source of truth for both
 * `canSubmit` and the submitted PATCH/POST body (these
 * used to be two independently-derived things, `checked.size` and this
 * same loop repeated inline in `handleSubmit`, and could disagree). Only
 * ever includes a checked tool that is STILL declared by a reachable,
 * attached tool in `teachable` (the home persona's attached tools) — a tool the caller checked while editing but that has since been
 * detached/revoked/denied is
 * silently excluded here (the right outcome — the backend's own
 * capability-neutrality check would 422 on it anyway) but surfaced via
 * `droppedTools` below so the exclusion is never silent to the user. */
function computeSubmittedTools(
  servers: TeachableServer[],
  checked: Set<string>
): { mcp_server_id: string; mcp_tool: string }[] {
  const seen = new Set<string>();
  const tools: { mcp_server_id: string; mcp_tool: string }[] = [];
  for (const server of servers) {
    for (const tool of server.tools) {
      const key = teachableToolKey(tool.mcp_server_id, tool.mcp_tool);
      if (checked.has(key) && !seen.has(key)) {
        seen.add(key);
        tools.push({ mcp_server_id: tool.mcp_server_id, mcp_tool: tool.mcp_tool });
      }
    }
  }
  return tools;
}

/**
 * "Teach a skill" — a personal skill's create/edit composer. A first-class nav
 * destination (the skill is saved onto the persona it is taught on) opened in the chat column's main panel (the sidebar and
 * the top bar stay), like `AutomationsScreen` — not a modal.
 *
 * Deliberate difference from the admin skill editor: the
 * checklist shows only the tools the persona attaches that the caller can
 * use — no dimmed "not granted to you" rows — since `GET /api/skills/teachable-tools`
 * never returns an ungranted row to begin with. See UX.md "Chat — Teach a
 * skill".
 */
export default function TeachSkillScreen({
  client,
  persona,
  editingSkill,
  onClose,
  onSaved,
  onDirtyChange,
}: Props) {
  const isEditing = editingSkill !== null;

  const [displayName, setDisplayName] = useState(editingSkill?.display_name ?? "");
  const [description, setDescription] = useState(editingSkill?.description ?? "");
  const [expects, setExpects] = useState(editingSkill?.expects ?? "");
  const [checked, setChecked] = useState<Set<string>>(
    () =>
      new Set((editingSkill?.tools ?? []).map((t) => teachableToolKey(t.mcp_server_id, t.mcp_tool)))
  );

  // What the form opened with, to tell "unsaved edits" from "nothing changed".
  const [initial] = useState(() => ({
    displayName: editingSkill?.display_name ?? "",
    description: editingSkill?.description ?? "",
    expects: editingSkill?.expects ?? "",
    checked: new Set(
      (editingSkill?.tools ?? []).map((t) => teachableToolKey(t.mcp_server_id, t.mcp_tool))
    ),
  }));
  const dirty =
    displayName !== initial.displayName ||
    description !== initial.description ||
    expects !== initial.expects ||
    checked.size !== initial.checked.size ||
    [...checked].some((key) => !initial.checked.has(key));
  // biome-ignore lint/correctness/useExhaustiveDependencies: the callback is the host's stable setter; only a change of `dirty` is reported
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty]);
  // Leaving the screen (saved, discarded, replaced) ends whatever it held.
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs on unmount only
  useEffect(() => () => onDirtyChange?.(false), []);

  const [teachable, setTeachable] = useState<TeachableServer[]>([]);
  const [loadingTeachable, setLoadingTeachable] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoadingTeachable(true);
    setLoadError(null);
    client
      .listTeachableServers(persona.id)
      .then((list) => {
        if (!cancelled) setTeachable(list);
      })
      .catch((err) => {
        if (!cancelled) setLoadError(apiErrorMessage(err, "Couldn't load your tools."));
      })
      .finally(() => {
        if (!cancelled) setLoadingTeachable(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, persona.id]);

  function toggleTool(key: string) {
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  const trimmedName = displayName.trim();

  // Every teachable (server_id, tool) pair currently checked — the ONE
  // source of truth for both `canSubmit` and the submitted body. Recomputed on every render rather than memoized: cheap
  // (bounded by the caller's own reachable-skill count), and correctness
  // here matters far more than saving a render's worth of array building.
  const submittedTools = computeSubmittedTools(teachable, checked);

  // A tool this personal skill currently declares but that no longer
  // shows up in `teachable` — the persona stopped attaching it or the
  // caller's profile now denies it since this skill was taught. Never computed while the checklist is
  // still loading/erroring, or every one of `editingSkill`'s tools would
  // transiently read as "dropped" before `teachable` has a chance to
  // populate. There is no UI to re-check a dropped tool (its row simply
  // doesn't render), so it can never be un-dropped without a fresh fetch —
  // this list, not `checked`, is the honest source for what will actually
  // be omitted on save.
  const droppedTools =
    isEditing && !loadingTeachable && !loadError
      ? (editingSkill.tools ?? []).filter((t) => {
          const key = teachableToolKey(t.mcp_server_id, t.mcp_tool);
          return !teachable.some((server) =>
            server.tools.some((tt) => teachableToolKey(tt.mcp_server_id, tt.mcp_tool) === key)
          );
        })
      : [];

  // Tools are optional — a skill with none checked answers
  // from "What it should do" alone, without tool calls.
  const canSubmit = trimmedName.length > 0 && !submitting;

  async function handleSubmit() {
    if (!canSubmit) return;
    setSubmitting(true);
    setSubmitError(null);

    const tools = submittedTools;

    try {
      if (isEditing) {
        await client.updatePersonalSkill(editingSkill.id, {
          display_name: trimmedName,
          description: description.trim() || null,
          expects: expects.trim() || null,
          tools,
        });
      } else {
        await client.createPersonalSkill({
          display_name: trimmedName,
          description: description.trim() || null,
          expects: expects.trim() || null,
          persona_id: persona.id,
          tools,
        });
      }
      onSaved();
    } catch (err) {
      setSubmitError(
        apiErrorMessage(
          err,
          isEditing ? "Couldn't save your changes." : "Couldn't create the skill."
        )
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDelete() {
    if (!editingSkill) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await client.deletePersonalSkill(editingSkill.id);
      onSaved();
    } catch (err) {
      setDeleteError(apiErrorMessage(err, "Couldn't delete the skill."));
      setDeleting(false);
      setConfirmingDelete(false);
    }
  }

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
        width: "100%",
        background: "var(--color-ink)",
      }}
    >
      {/* Header — mirrors AutomationsScreen's header (a screen in the main panel) */}
      <div
        style={{
          height: 44,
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
      </div>

      <div style={{ flex: 1, overflowY: "auto", padding: "28px 0" }}>
        <div style={{ maxWidth: 680, margin: "0 auto", padding: "0 28px" }}>
          <div style={{ marginBottom: 22 }}>
            <div
              style={{
                fontSize: 20,
                fontWeight: 600,
                color: "var(--color-text-primary)",
                letterSpacing: "-0.01em",
              }}
            >
              {isEditing ? `Edit "${editingSkill.display_name}"` : `Teach ${persona.name} a skill`}
            </div>
            <div
              style={{
                fontSize: 13,
                color: "var(--color-text-secondary)",
                marginTop: 4,
                lineHeight: 1.5,
              }}
            >
              A personal skill — only you see it. It will be listed under {persona.name}; use it in
              your conversations with {persona.name} and in your automations.
            </div>
          </div>

          {/* Name */}
          <div style={{ display: "flex", flexDirection: "column", gap: 6, marginBottom: 18 }}>
            <label htmlFor="teach-skill-name" style={labelStyle}>
              Name
            </label>
            <input
              id="teach-skill-name"
              type="text"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="Weekly territory recap"
              className="chat-field"
              style={fieldStyle}
            />
          </div>

          {/* What it should do */}
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            <label htmlFor="teach-skill-description" style={labelStyle}>
              What it should do
            </label>
            <textarea
              id="teach-skill-description"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Summarise my accounts by territory: renewals first, then pipeline changes since last week."
              className="chat-field"
              style={{ ...fieldStyle, minHeight: 84, lineHeight: 1.6, resize: "vertical" }}
            />
          </div>
          <div style={footStyle}>The model reads this — describe the task, not the endpoints.</div>

          {/* Expects */}
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            <label htmlFor="teach-skill-expects" style={labelStyle}>
              Expects <span style={{ textTransform: "none", letterSpacing: 0 }}>· optional</span>
            </label>
            <input
              id="teach-skill-expects"
              type="text"
              value={expects}
              onChange={(e) => setExpects(e.target.value)}
              placeholder="a week or date range"
              className="chat-field"
              style={fieldStyle}
            />
          </div>
          <div style={footStyle}>
            A coarse hint — chat asks you for it; automations check the schedule or trigger supplies
            it.
          </div>

          {/* Tools it may use */}
          <div style={{ display: "flex", alignItems: "baseline", gap: 10, marginBottom: 8 }}>
            <span style={labelStyle}>Tools it may use</span>
            <span style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>
              the tools {persona.name} attaches — this can't add access
            </span>
          </div>

          {droppedTools.length > 0 && (
            <div
              role="status"
              style={{
                fontSize: 11,
                color: "var(--color-attention)",
                lineHeight: 1.5,
                marginBottom: 8,
              }}
            >
              {droppedTools.length} tool{droppedTools.length === 1 ? "" : "s"} this skill used{" "}
              {droppedTools.length === 1 ? "is" : "are"} no longer available to you and will be
              removed on save: {droppedTools.map((t) => t.mcp_tool).join(", ")}.
            </div>
          )}

          {loadingTeachable ? (
            <div style={{ fontSize: 11, color: "var(--color-text-secondary)", padding: "8px 0" }}>
              Loading…
            </div>
          ) : loadError ? (
            <div style={{ fontSize: 11, color: "var(--color-error)", padding: "8px 0" }}>
              {loadError}
            </div>
          ) : (
            <TeachableToolsChecklist
              servers={teachable}
              personaName={persona.name}
              checked={checked}
              onToggle={toggleTool}
            />
          )}
          {/* Only when there is a checklist to leave unchecked — with nothing
              teachable, the checklist's own empty state already says it. */}
          {!loadingTeachable &&
            !loadError &&
            teachable.length > 0 &&
            submittedTools.length === 0 && (
              <div data-testid="teach-skill-no-tools" style={{ ...footStyle, marginTop: 8 }}>
                No tools checked — this skill will answer from what it should do, without tool
                calls.
              </div>
            )}
          <div style={{ ...footStyle, marginBottom: 24 }}>
            Runs under your grants, checked per tool call — a personal skill packages instructions;
            it never expands what you can touch.
          </div>

          {submitError && (
            <div
              role="alert"
              style={{
                fontSize: 11,
                color: "var(--color-error)",
                marginBottom: 16,
                lineHeight: 1.5,
              }}
            >
              {submitError}
            </div>
          )}

          {/* Actions */}
          <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
            <button
              type="button"
              onClick={() => void handleSubmit()}
              disabled={!canSubmit}
              style={{
                ...chatButtonStyle("primary", { disabled: !canSubmit }),
                textTransform: "uppercase",
                letterSpacing: "0.08em",
                opacity: canSubmit ? 1 : 0.5,
              }}
            >
              {submitting ? "Saving…" : isEditing ? "Save changes" : "Create skill"}
            </button>
            <span
              style={{
                fontSize: 11,
                fontFamily: "var(--font-mono)",
                color: "var(--color-text-secondary)",
              }}
            >
              visible only to you · listed under {persona.name}
            </span>
            {isEditing && (
              <button
                type="button"
                onClick={() => setConfirmingDelete(true)}
                style={{
                  marginLeft: "auto",
                  background: "none",
                  border: "none",
                  padding: 0,
                  fontSize: 10,
                  color: "var(--color-error)",
                  cursor: "pointer",
                }}
              >
                Delete skill
              </button>
            )}
          </div>
          {deleteError && (
            <div role="alert" style={{ fontSize: 11, color: "var(--color-error)", marginTop: 10 }}>
              {deleteError}
            </div>
          )}
        </div>
      </div>

      {confirmingDelete && editingSkill && (
        <DeleteSkillModal
          skillName={editingSkill.display_name}
          automationCount={editingSkill.automation_count ?? 0}
          deleting={deleting}
          onCancel={() => setConfirmingDelete(false)}
          onConfirm={() => void handleDelete()}
        />
      )}
    </div>
  );
}

const labelStyle: React.CSSProperties = {
  fontSize: 11,
  fontWeight: 600,
  letterSpacing: "0.06em",
  color: "var(--color-text-secondary)",
  textTransform: "uppercase",
};

const fieldStyle: React.CSSProperties = { width: "100%", padding: "10px 12px", fontSize: 13 };

const footStyle: React.CSSProperties = {
  fontSize: 12,
  color: "var(--color-text-secondary)",
  lineHeight: 1.6,
  marginTop: 8,
  marginBottom: 18,
};
