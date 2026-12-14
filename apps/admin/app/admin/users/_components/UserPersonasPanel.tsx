"use client";

import { ApiError } from "@collhive/api-client";
import type { EffectivePersonaOut, PersonaListItem, UserPersonaConnection } from "@collhive/types";
import { Loader2, Plus } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Combobox } from "@/app/admin/_components/Combobox";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Pill } from "@/app/admin/_components/Pill";
import { useClient } from "@/lib/client";
import { hasGroupSource } from "../_lib/accessSources";
import { AccessSources } from "./AccessSources";

function errorText(e: unknown, fallback: string): string {
  if (e instanceof ApiError) return e.detail || fallback;
  return e instanceof Error ? e.message : fallback;
}

/**
 * The Personas panel under a user's row on `/admin/users` — an `InlinePanel`, no dialog. Lists the personas this user is
 * connected to (`user_personas`), each with a Disconnect row action, and
 * connects a new one through a searchable select of the ENABLED personas
 * they aren't connected to yet. A connection IS the access:
 * the persona appears in that employee's persona picker and its skills are
 * what they can reach.
 */
export function UserPersonasPanel({
  userId,
  userName,
  onClose,
  effectivePersonas,
  onChanged,
}: {
  userId: string;
  userName: string;
  onClose: () => void;
  /** Every persona the user reaches, with its sources; drawn only when a group grants one. */
  effectivePersonas?: EffectivePersonaOut[];
  /** Called after a connect or disconnect, so the page can refresh the effective list. */
  onChanged?: () => void;
}) {
  const client = useClient();
  const [connections, setConnections] = useState<UserPersonaConnection[]>([]);
  const [personas, setPersonas] = useState<PersonaListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    const [conns, all] = await Promise.all([
      client.admin.listUserPersonas(userId),
      client.admin.listPersonas(),
    ]);
    setConnections(conns);
    setPersonas(all);
  }, [client, userId]);

  useEffect(() => {
    load()
      .catch((e) => setError(errorText(e, "Failed to load personas")))
      .finally(() => setLoading(false));
  }, [load]);

  const connectedIds = new Set(connections.map((c) => c.persona_id));
  const options = personas
    .filter((p) => p.enabled && !connectedIds.has(p.id))
    .map((p) => ({ value: p.id, label: p.name, description: p.description ?? undefined }));

  async function connect() {
    if (!selected) return;
    setBusy("connect");
    setError(null);
    try {
      await client.admin.connectUserPersona(userId, selected);
      setSelected("");
      await load();
      onChanged?.();
    } catch (e) {
      setError(errorText(e, "Failed to connect persona"));
    } finally {
      setBusy(null);
    }
  }

  async function disconnect(personaId: string) {
    setBusy(personaId);
    setError(null);
    try {
      await client.admin.disconnectUserPersona(userId, personaId);
      await load();
      onChanged?.();
    } catch (e) {
      setError(errorText(e, "Failed to disconnect persona"));
    } finally {
      setBusy(null);
    }
  }

  return (
    <InlinePanel title={`Personas for ${userName}`} onClose={onClose} contentReady={!loading}>
      {loading ? (
        <Loader2 size={14} className="animate-spin" aria-label="Loading personas" />
      ) : (
        <div className="flex flex-col gap-3" data-agent-id={`user-personas-panel-${userId}`}>
          <div className="flex items-end gap-2">
            <div className="flex-1">
              <Combobox
                id={`user-persona-select-${userId}`}
                dataAgentId={`user-persona-select-${userId}`}
                value={selected}
                onChange={setSelected}
                options={options}
                allowCustom={false}
                placeholder={
                  options.length === 0 ? "No more personas to connect" : "Search personas…"
                }
                disabled={options.length === 0}
              />
            </div>
            <Btn
              size="sm"
              data-agent-id={`user-persona-connect-${userId}`}
              onClick={connect}
              disabled={!selected || busy !== null}
            >
              {busy === "connect" ? (
                <Loader2 size={13} className="animate-spin" />
              ) : (
                <Plus size={13} />
              )}{" "}
              Connect
            </Btn>
          </div>

          {connections.length === 0 ? (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Not connected to any persona yet.
            </p>
          ) : (
            <ul aria-label={`Personas connected to ${userName}`} className="flex flex-col">
              {connections.map((c) => (
                <li
                  key={c.persona_id}
                  className="flex items-center justify-between gap-3 border-t py-2 text-sm"
                  style={{ borderColor: "var(--color-border-dark)" }}
                >
                  <span className="inline-flex items-center gap-2">
                    <span style={{ color: "var(--color-text-primary)" }}>{c.name}</span>
                    {!c.enabled && <Pill variant="muted">Disabled</Pill>}
                  </span>
                  <Btn
                    variant="ghost"
                    size="sm"
                    data-agent-id={`user-persona-disconnect-${c.persona_id}`}
                    aria-label={`Disconnect ${c.name}`}
                    onClick={() => disconnect(c.persona_id)}
                    disabled={busy !== null}
                  >
                    Disconnect
                  </Btn>
                </li>
              ))}
            </ul>
          )}

          {effectivePersonas?.some((p) => hasGroupSource(p.sources)) && (
            <div className="flex flex-col gap-1">
              <p className="text-xs font-medium" style={{ color: "var(--color-text-secondary)" }}>
                All personas {userName} reaches
              </p>
              <ul aria-label={`Effective personas of ${userName}`} className="flex flex-col">
                {effectivePersonas.map((p) => (
                  <li
                    key={p.persona_id}
                    className="flex items-center gap-2 border-t py-1.5 text-sm"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  >
                    <span>
                      <span style={{ color: "var(--color-text-primary)" }}>{p.name}</span>{" "}
                      <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                        — <AccessSources sources={p.sources} />
                      </span>
                    </span>
                    {!p.enabled && <Pill variant="muted">Disabled</Pill>}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {error && (
            <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
              {error}
            </p>
          )}
        </div>
      )}
    </InlinePanel>
  );
}
