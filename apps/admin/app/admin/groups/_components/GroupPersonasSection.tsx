"use client";

import type { AdminGroupResponse, PersonaListItem } from "@collhive/types";
import { Loader2, Plus } from "lucide-react";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { Combobox } from "../../_components/Combobox";
import { Pill } from "../../_components/Pill";
import { apiErrorText } from "../_lib/apiErrorText";
import { GroupSectionHeading } from "./GroupSectionHeading";

/**
 * The personas a group attaches: every member reaches them, like a
 * connection made on the user's own row. Attach through a searchable picker of
 * the enabled personas not attached yet; Detach per row.
 */
export function GroupPersonasSection({
  group,
  onSaved,
}: {
  group: AdminGroupResponse;
  onSaved: (group: AdminGroupResponse) => void;
}) {
  const client = useClient();
  const [personas, setPersonas] = useState<PersonaListItem[] | null>(null);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    client.admin
      .listPersonas()
      .then(setPersonas)
      .catch(() => setPersonas([]));
  }, [client]);

  const attached = new Set(group.personas.map((p) => p.persona_id));
  const options = (personas ?? [])
    .filter((p) => p.enabled && !attached.has(p.id))
    .map((p) => ({ value: p.id, label: p.name, description: p.description ?? undefined }));

  async function run(key: string, call: () => Promise<{ group: AdminGroupResponse }>) {
    setBusy(key);
    setError(null);
    try {
      const result = await call();
      setSelected("");
      onSaved(result.group);
    } catch (e) {
      setError(apiErrorText(e, "Failed to change the group's personas"));
    } finally {
      setBusy(null);
    }
  }

  return (
    <section aria-label="Personas" className="flex flex-col gap-3">
      <GroupSectionHeading>Personas</GroupSectionHeading>
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Every member reaches these personas, on top of the ones connected to them directly.
      </p>
      {personas === null ? (
        <Loader2 size={14} className="animate-spin" aria-label="Loading personas" />
      ) : (
        <div className="flex max-w-xl items-end gap-2">
          <div className="flex-1">
            <Combobox
              id={`group-persona-select-${group.id}`}
              dataAgentId={`group-persona-select-${group.id}`}
              value={selected}
              onChange={setSelected}
              options={options}
              allowCustom={false}
              placeholder={options.length === 0 ? "No more personas to attach" : "Search personas…"}
              disabled={options.length === 0}
            />
          </div>
          <Btn
            size="sm"
            data-agent-id={`group-persona-attach-${group.id}`}
            icon={<Plus size={13} />}
            onClick={() => run("attach", () => client.admin.addGroupPersonas(group.id, [selected]))}
            disabled={!selected || busy !== null}
          >
            Attach
          </Btn>
        </div>
      )}
      {group.personas.length === 0 ? (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          No personas attached.
        </p>
      ) : (
        <ul aria-label={`Personas attached to ${group.name}`} className="flex max-w-xl flex-col">
          {group.personas.map((p) => (
            <li
              key={p.persona_id}
              className="flex items-center justify-between gap-3 border-t py-2 text-sm"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <span className="inline-flex items-center gap-2">
                <span style={{ color: "var(--color-text-primary)" }}>{p.name}</span>
                {!p.enabled && <Pill variant="muted">Disabled</Pill>}
              </span>
              <Btn
                variant="ghost"
                size="sm"
                data-agent-id={`group-persona-detach-${p.persona_id}`}
                aria-label={`Detach ${p.name}`}
                onClick={() =>
                  run(p.persona_id, () => client.admin.removeGroupPersona(group.id, p.persona_id))
                }
                disabled={busy !== null}
              >
                Detach
              </Btn>
            </li>
          ))}
        </ul>
      )}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </section>
  );
}
