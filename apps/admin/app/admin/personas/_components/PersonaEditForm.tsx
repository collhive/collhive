"use client";

import { ApiError } from "@collhive/api-client";
import type { PersonaPatch, PersonaResponse } from "@collhive/types";
import { Check, Loader2, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import { useClient } from "@/lib/client";
import { PersonaPromptField } from "./PersonaPromptField";

/**
 * Inline edit form for a persona's own fields (name/description/prompt/
 * enabled — a disabled persona drops out of every picker and
 * routing) — the content of the "Edit" `InlinePanel` under a persona's row
 * on `/admin/personas` (previously rendered in place of the
 * read view in a now-removed master/detail pane). No outer border/padding
 * of its own — `InlinePanel` already supplies both. The model setting
 * (`models`) is NOT here: it has its own "Models" panel,
 * `PersonaModelsForm`, and this form never sends it.
 */
/** The subset of persona fields this form reads/edits — satisfied by both
 * `PersonaListItem` (the row this panel is attached to) and `PersonaResponse`,
 * so the caller never needs a separate detail fetch just to open Edit. */
export interface PersonaEditableFields {
  id: string;
  name: string;
  description: string | null;
  prompt: string;
  enabled: boolean;
}

export function PersonaEditForm({
  persona,
  onSaved,
  onCancel,
  onDirtyChange,
}: {
  persona: PersonaEditableFields;
  onSaved: (p: PersonaResponse) => void;
  onCancel: () => void;
  /** Reports "does this form have
   * unsaved changes" up to the caller's own `InlinePanel dirty={...}`, so
   * an accidental Escape mid-edit is a no-op instead of silently
   * discarding typed input (Cancel/Save stay the explicit way out). */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const client = useClient();
  const [name, setName] = useState(persona.name);
  const [description, setDescription] = useState(persona.description ?? "");
  const [prompt, setPrompt] = useState(persona.prompt);
  const [enabled, setEnabled] = useState(persona.enabled);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);

  const dirty =
    name !== persona.name ||
    description !== (persona.description ?? "") ||
    prompt !== persona.prompt ||
    enabled !== persona.enabled;

  // biome-ignore lint/correctness/useExhaustiveDependencies: onDirtyChange's identity is the caller's concern — only the computed `dirty` VALUE should trigger a re-report
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty]);

  // A failed save left focus on <body> (the Save
  // button that triggered it stays enabled/rendered, but nothing moves
  // focus to the new error) — a keyboard/AT user got no announcement and
  // had to hunt for what went wrong. `role="alert"` below makes a screen
  // reader announce the text on mount; moving focus onto it too means a
  // sighted keyboard user's focus ring also lands there, not stranded on
  // whatever they'd tabbed to before Save.
  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  async function submit() {
    if (!name.trim()) {
      setError("Name is required.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const patch: PersonaPatch = {
        name,
        description: description || null,
        prompt,
        enabled,
      };
      const updated = await client.admin.patchPersona(persona.id, patch);
      onSaved(updated);
    } catch (e) {
      // 409: another persona already has this name,
      // case-insensitively — shown inline, same InlinePanel, no dialog.
      if (e instanceof ApiError && e.status === 409) {
        // `e.message` is `ApiError`'s own
        // `\`API error ${status}: ${detail}\`` wrapper (packages/api-client/
        // src/types.ts) — using it here rendered "API error 409: A persona
        // named 'Finance' already exists…", not the service's own clean
        // sentence. `e.detail` is the raw `{detail}` body FastAPI sent.
        setError(e.detail || "A persona with this name already exists.");
      } else {
        setError(e instanceof Error ? e.message : "Failed to save persona");
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <Input
        label="Name"
        id="form-persona-name"
        value={name}
        onChange={(e) => setName(e.target.value)}
      />
      <div className="flex flex-col gap-1.5">
        <label
          className="text-xs font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
          htmlFor="form-persona-description"
        >
          Description
        </label>
        <textarea
          id="form-persona-description"
          data-agent-id="form-persona-description"
          rows={3}
          className="rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
            resize: "none",
          }}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
        />
      </div>
      <PersonaPromptField id="form-persona-prompt" value={prompt} onChange={setPrompt} />
      <Toggle
        id={`form-persona-enabled-${persona.id}`}
        label="Enabled — offered to connected users and routable"
        checked={enabled}
        onChange={setEnabled}
      />
      {error && (
        <p
          ref={errorRef}
          role="alert"
          tabIndex={-1}
          className="text-xs outline-none"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          <X size={13} /> Cancel
        </Btn>
        <Btn variant="primary" size="sm" onClick={submit} disabled={saving}>
          {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />} Save
        </Btn>
      </div>
    </div>
  );
}
