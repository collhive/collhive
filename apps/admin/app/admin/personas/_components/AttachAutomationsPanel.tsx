"use client";

import type { BlueprintAdminListItem } from "@collhive/types";
import { Check, Loader2, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { blueprintErrorLines } from "@/app/admin/automations/workflows/_lib/blueprintErrors";
import { useClient } from "@/lib/client";

/**
 * "Attach automation" `InlinePanel` content, under a persona's row on
 * `/admin/personas` — replaces `AttachAutomationModal`.
 * Search, multi-select over the admin blueprint catalog, already-attached
 * rows show a working Detach button (mirrors `AttachSkillsPanel`'s own
 * deviation from the earlier "already attached"-only marker — see that
 * file's doc). The attachment governs: only employees
 * connected to the persona see and may enable the blueprint; the help line
 * at the top says so.
 */
export function AttachAutomationsPanel({
  personaId,
  onAttached,
  onChanged,
  onCancel,
}: {
  personaId: string;
  /** Called after a successful "Attach N blueprint(s)" — closes the panel. */
  onAttached: () => void;
  /** Called after any change (attach or detach) that should refresh the
   * main table's row counts WITHOUT closing the panel — e.g. a detach. */
  onChanged: () => void;
  onCancel: () => void;
}) {
  const client = useClient();
  const [blueprints, setBlueprints] = useState<BlueprintAdminListItem[]>([]);
  const [attachedIds, setAttachedIds] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);
  const [detachingId, setDetachingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function reload() {
    const [list, persona] = await Promise.all([
      client.admin.listBlueprints(),
      client.admin.getPersona(personaId),
    ]);
    setBlueprints(list);
    setAttachedIds(new Set(persona.automations.map((a) => a.id)));
  }

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    Promise.all([client.admin.listBlueprints(), client.admin.getPersona(personaId)])
      .then(([list, persona]) => {
        if (cancelled) return;
        setBlueprints(list);
        setAttachedIds(new Set(persona.automations.map((a) => a.id)));
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : "Failed to load blueprints");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, personaId]);

  const filtered = blueprints.filter((b) =>
    b.display_name.toLowerCase().includes(query.trim().toLowerCase())
  );

  function toggle(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function attachSelected() {
    if (selected.size === 0) return;
    setSaving(true);
    setError(null);
    let attachedAny = false;
    try {
      for (const blueprintId of selected) {
        await client.admin.attachAutomationToPersona(personaId, blueprintId);
        attachedAny = true;
        // Drop each succeeded id
        // from `selected` as it lands, so a retry after a partial
        // failure re-POSTs only the ones that actually failed.
        setSelected((prev) => {
          const next = new Set(prev);
          next.delete(blueprintId);
          return next;
        });
      }
      onAttached();
    } catch (e) {
      // A blueprint whose steps run as the
      // offering persona refuses a persona that lacks a step's skill (422)
      // — the server's sentence names the step and the skill.
      setError(blueprintErrorLines(e, "Failed to attach automations").join(" "));
      if (attachedAny) {
        await reload();
        onChanged();
      }
    } finally {
      setSaving(false);
    }
  }

  async function detach(blueprintId: string) {
    setDetachingId(blueprintId);
    setError(null);
    try {
      await client.admin.detachAutomationFromPersona(personaId, blueprintId);
      await reload();
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to detach automation");
    } finally {
      setDetachingId(null);
    }
  }

  return (
    <div>
      {/* The link governs — it is what lets an employee see and
          enable the blueprint, not a display tag. */}
      <p
        className="mb-3 text-xs"
        data-testid="attach-automations-help"
        style={{ color: "var(--color-text-muted)" }}
      >
        Employees connected to this persona can see and enable the automations it offers — no one
        else can. Detaching one stops offering it: an employee who already enabled it keeps their
        copy, but it stops running until another of their personas offers it.
      </p>
      <div
        className="mb-3 flex items-center gap-2 px-3 py-2 text-sm"
        style={{
          background: "var(--color-surface)",
          border: "1px solid var(--color-border-dark)",
          color: "var(--color-text-muted)",
        }}
      >
        <Search size={14} />
        <input
          data-agent-id="attach-automations-search"
          className="w-full bg-transparent text-[var(--color-text-primary)] outline-none placeholder:text-inherit"
          placeholder="Search blueprints…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          // biome-ignore lint/a11y/noAutofocus: this input is InlinePanel's own initial-focus target
          autoFocus
        />
      </div>

      <div
        className="max-h-64 overflow-y-auto"
        style={{ border: "1px solid var(--color-border-dark)" }}
      >
        {loading ? (
          <div className="flex h-20 items-center justify-center">
            <Loader2
              size={18}
              className="animate-spin"
              style={{ color: "var(--color-text-muted)" }}
            />
          </div>
        ) : filtered.length === 0 ? (
          <p className="p-4 text-sm" style={{ color: "var(--color-text-muted)" }}>
            {/* Distinguishes an
                empty catalogue from a search with no matches, rather than
                always blaming "no match" on a query the admin never typed. */}
            {query.trim() ? "No blueprints match." : "No blueprints yet."}
          </p>
        ) : (
          filtered.map((b) => {
            const attached = attachedIds.has(b.id);
            return (
              <div
                key={b.id}
                data-agent-id={`attach-automation-row-${b.id}`}
                className="flex w-full items-center gap-2.5 px-3.5 py-2.5 text-left"
                style={{
                  borderBottom: "1px solid var(--color-border-dark)",
                  background: selected.has(b.id)
                    ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
                    : "transparent",
                }}
              >
                <button
                  type="button"
                  disabled={attached}
                  onClick={() => toggle(b.id)}
                  className="min-w-0 flex-1 truncate text-left text-sm text-[var(--color-text-primary)] disabled:cursor-default"
                >
                  {b.display_name}
                </button>
                {attached ? (
                  <Btn
                    variant="ghost"
                    size="sm"
                    data-agent-id={`btn-detach-automation-${b.id}`}
                    onClick={() => detach(b.id)}
                    disabled={detachingId === b.id}
                  >
                    {detachingId === b.id ? (
                      <Loader2 size={12} className="animate-spin" />
                    ) : (
                      "Detach"
                    )}
                  </Btn>
                ) : selected.has(b.id) ? (
                  <Check size={14} style={{ color: "var(--color-accent-text)" }} />
                ) : null}
              </div>
            );
          })
        )}
      </div>

      {error && (
        <p
          data-testid="attach-automations-error"
          className="mt-3 text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}

      <div className="mt-3 flex items-center gap-2.5">
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {selected.size} selected
        </span>
        <span className="flex-1" />
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn
          variant="primary"
          size="sm"
          onClick={attachSelected}
          disabled={saving || selected.size === 0}
          data-agent-id={`btn-confirm-attach-automations-${personaId}`}
        >
          {saving ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />} Attach{" "}
          {selected.size} blueprint{selected.size === 1 ? "" : "s"}
        </Btn>
      </div>
    </div>
  );
}
