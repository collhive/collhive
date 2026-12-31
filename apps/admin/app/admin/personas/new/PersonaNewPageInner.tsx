"use client";

import { ApiError } from "@collhive/api-client";
import type { ModelListEntry, PersonaCreate } from "@collhive/types";
import { Check, ChevronLeft, X } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { ModelSetting } from "@/app/admin/_components/ModelSetting";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { useAllModels } from "@/hooks/useAllModels";
import { useClient } from "@/lib/client";
import { completeEntries, type ModelSettingErrorCode, modelSettingErrorOf } from "@/lib/modelList";
import { PersonaAvatar } from "../_components/PersonaAvatar";
import { PersonaPromptField } from "../_components/PersonaPromptField";

/**
 * Full-page persona create form — a
 * SEPARATE route (not an inline panel state on `/admin/personas`), with its
 * own distinct top bar (no list rail, no "N defined" pill).
 *
 * Deviation from the design, settled here (documented in UX.md): the
 * design draws an "Upload an icon" affordance, but nothing in this change's
 * backend accepts an image upload — `PersonaCreate.icon_url` is a plain
 * URL string. This form uses a real, working "Icon URL" text input instead
 * of a non-functional upload button; the avatar preview still falls back
 * to initials when it's left blank.
 *
 * **`PageHeader`, not a hand-rolled `<h1>` + its own mini breadcrumb**
 *this page used to render its OWN
 * "Personas › New persona" breadcrumb link directly above the `<h1>`,
 * duplicating what `AdminShell`'s own top-bar breadcrumb now shows for
 * free the moment this page publishes a title via `PageHeader` (see
 * `pageTitleContext.ts`) — keeping both would have shown the same trail
 * twice, so the hand-rolled one was deleted.
 *
 * **The back-LINK is restored, the breadcrumb TEXT is not.** Deleting the hand-rolled
 * "Personas › New persona" also deleted its one real `<Link
 * href="/admin/personas">` — `AdminShell`'s own breadcrumb (the thing
 * that now shows the same "Personas / New persona" trail) is plain text
 * sitewide, never a link, so nothing on the page could navigate back to
 * Personas by anything other than scrolling to the bottom `Cancel`
 * button. A small "‹ Back to Personas" link above `PageHeader` restores
 * the click target without repeating "New persona" (already the `<h1>`)
 * or "Personas" as inert text (already the breadcrumb) — it names only
 * the ONE thing it does that neither of those already does.
 */
export function PersonaNewPageInner() {
  const client = useClient();
  const router = useRouter();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [prompt, setPrompt] = useState("");
  const [iconUrl, setIconUrl] = useState("");
  // The new persona's model list: `models`, entry 1 the
  // first choice. Starts as one blank first-choice row; the first model
  // loaded fills it (below) unless the admin got there first.
  const [model, setModel] = useState<ModelListEntry[]>([{ model_id: "" }]);
  const { options: modelOptions } = useAllModels();
  const prefilled = useRef(false);
  useEffect(() => {
    if (prefilled.current || modelOptions.length === 0) return;
    prefilled.current = true;
    setModel((current) =>
      current.length === 1 && "model_id" in current[0] && !current[0].model_id
        ? [{ model_id: modelOptions[0].id }]
        : current
    );
  }, [modelOptions]);
  const [modelError, setModelError] = useState<ModelSettingErrorCode | null>(null);
  // The optional Answer check list: empty = the persona offers no answer check.
  const [checkModels, setCheckModels] = useState<ModelListEntry[]>([]);
  const [checkError, setCheckError] = useState<ModelSettingErrorCode | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);

  // Same reasoning as PersonaEditForm — move
  // focus onto the error on every failed submit (blank-name/model
  // validation included, not just the 409) so a keyboard/AT user isn't
  // left on <body> with no announcement.
  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  async function submit() {
    if (!name.trim() || completeEntries(model).length === 0) {
      setError("Name and a model are required.");
      return;
    }
    setSaving(true);
    setError(null);
    setModelError(null);
    setCheckError(null);
    try {
      const body: PersonaCreate = {
        name,
        description: description || null,
        prompt,
        icon_url: iconUrl || null,
        models: completeEntries(model),
        check_models: completeEntries(checkModels),
      };
      const created = await client.admin.createPersona(body);
      router.push(`/admin/personas?persona=${created.id}`);
    } catch (e) {
      // A refused model setting (422) — inline at the setting.
      const refusal = modelSettingErrorOf(e);
      if (refusal) {
        if (refusal.setting === "check_models") setCheckError(refusal.code);
        else setModelError(refusal.code);
        return;
      }
      // 409: another persona already has this name,
      // case-insensitively — shown inline on this page, no dialog.
      if (e instanceof ApiError && e.status === 409) {
        // `e.message` is `ApiError`'s own
        // `\`API error ${status}: ${detail}\`` wrapper (packages/api-client/
        // src/types.ts) — using it here rendered "API error 409: A persona
        // named 'Finance' already exists…", not the service's own clean
        // sentence. `e.detail` is the raw `{detail}` body FastAPI sent.
        setError(e.detail || "A persona with this name already exists.");
      } else {
        setError(e instanceof Error ? e.message : "Failed to create persona");
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex-1 overflow-y-auto p-4 sm:p-8">
      <div className="w-full max-w-md">
        <Link
          href="/admin/personas"
          data-agent-id="persona-new-back-link"
          className="mb-3 inline-flex items-center gap-1 text-xs transition-opacity hover:opacity-80"
          style={{ color: "var(--color-text-muted)" }}
        >
          <ChevronLeft size={12} /> Back to Personas
        </Link>
        <PageHeader title="New persona" />

        <div className="mb-6 flex items-center gap-3.5">
          <PersonaAvatar name={name || "?"} size={44} />
          <p className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
            Initials are used when no icon URL is set.
          </p>
        </div>

        <div className="flex flex-col gap-4.5">
          <Input
            label="Name"
            id="form-persona-new-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Marketing"
          />

          <div className="flex flex-col gap-1.5">
            <label
              className="text-xs font-semibold uppercase tracking-wider"
              style={{ color: "var(--color-text-secondary)" }}
              htmlFor="form-persona-new-description"
            >
              Description
            </label>
            <textarea
              id="form-persona-new-description"
              data-agent-id="form-persona-new-description"
              rows={3}
              className="rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                border: "1px solid var(--color-border-dark)",
                resize: "none",
              }}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Drafts campaign briefs, keeps content on schedule…"
            />
          </div>

          <PersonaPromptField id="form-persona-new-prompt" value={prompt} onChange={setPrompt} />

          <Input
            label="Icon URL (optional)"
            id="form-persona-new-icon-url"
            value={iconUrl}
            onChange={(e) => setIconUrl(e.target.value)}
            placeholder="https://…"
          />

          <ModelSetting
            id="form-persona-new-model"
            label="Models"
            description="The persona's first choice, then the models tried in order if it fails. A chain stands for its models."
            value={model}
            onChange={(v) => {
              prefilled.current = true;
              setModel(v);
              setModelError(null);
            }}
            required
            emptyMessage="No models — a persona needs at least one."
            error={modelError}
            disabled={saving}
          />

          <ModelSetting
            id="form-persona-new-check-model"
            label="Answer check"
            description="The models that review an answer this persona wrote when an employee clicks “Check this answer”. Leave empty to turn the answer check off for this persona."
            value={checkModels}
            onChange={(v) => {
              setCheckModels(v);
              setCheckError(null);
            }}
            emptyMessage="No models — this persona offers no answer check."
            error={checkError}
            disabled={saving}
          />

          <p
            className="border-t pt-5 text-[11px] leading-relaxed"
            style={{ color: "var(--color-text-muted)", borderColor: "var(--color-border-dark)" }}
          >
            Skills and automations are attached after creation, from the shared library. Nobody can
            talk to this persona until you connect users to it on the Users page.
          </p>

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

          <div className="flex gap-2.5">
            <Btn onClick={submit} disabled={saving}>
              <Check size={13} /> Create persona
            </Btn>
            <Btn variant="ghost" onClick={() => router.push("/admin/personas")} disabled={saving}>
              <X size={13} /> Cancel
            </Btn>
          </div>
        </div>
      </div>
    </div>
  );
}
