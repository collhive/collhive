"use client";

import type { ServiceResponse } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import { Textarea } from "@/app/admin/_components/Textarea";
import { useClient } from "@/lib/client";
import { networkEntries, networkLineError, networkTextOf, serviceErrorText } from "@/lib/services";
import { TabSaveRow } from "./TabSaveRow";

type Mode = "none" | "allowlist" | "public_web";

const HELP =
  "Where the service may connect: host (ports 80 and 443, public addresses), *.host, host:port or ip:port. Only an entry with an explicit port may be an internal address.";
const NO_HOST = "Add at least one host, or choose No network.";
const PUBLIC_WEB_TEXT =
  "This service can reach any public website on ports 80 and 443. It cannot have secrets or employee credentials.";
const PUBLIC_WEB_BLOCKED = "Remove its secrets and set Auth to None first.";

const OPTIONS: { value: Mode; label: string; text: string | null }[] = [
  { value: "none", label: "No network", text: "This service cannot connect anywhere." },
  { value: "allowlist", label: "Listed hosts", text: null },
  { value: "public_web", label: "Any public website", text: PUBLIC_WEB_TEXT },
];

/**
 * The Network tab: what the service may reach, as a choice - no network, the
 * listed hosts (one entry per line), or any public website.
 * Any public website is off while the service has a secret or an auth mode
 * other than None (the credential guard: its allowlist is what keeps them from
 * being sent anywhere else). It is a setting, not part of a version: it applies
 * from the next call. The server checks every entry; a refusal of entry N is
 * shown under the textarea naming the line it is on.
 */
export function ServiceNetworkTab({
  service,
  onSaved,
  onDirtyChange,
}: {
  service: ServiceResponse;
  onSaved: (service: ServiceResponse) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const client = useClient();
  const [mode, setMode] = useState<Mode>(service.network_access);
  const [text, setText] = useState(() => networkTextOf(service.network_allowlist));
  const [error, setError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);

  const hasCredential = service.has_secrets || (service.auth_type ?? "none") !== "none";
  const entries = networkEntries(text).map((e) => e.entry);
  const stored = service.network_allowlist;
  const dirty =
    mode !== service.network_access ||
    (mode === "allowlist" &&
      (entries.length !== stored.length || entries.some((e, i) => e !== stored[i])));

  const onDirtyRef = useRef(onDirtyChange);
  onDirtyRef.current = onDirtyChange;
  useEffect(() => {
    onDirtyRef.current(dirty);
  }, [dirty]);

  function touched() {
    setError(null);
    setFormError(null);
    setSaved(false);
  }

  async function save() {
    if (mode === "allowlist" && entries.length === 0) {
      setError(NO_HOST);
      return;
    }
    setSaving(true);
    touched();
    try {
      const result = await client.admin.patchService(service.id, {
        network_access: mode,
        network_allowlist: mode === "allowlist" ? entries : [],
      });
      onSaved(result);
      setMode(result.network_access);
      setText(networkTextOf(result.network_allowlist));
      setSaved(true);
    } catch (e) {
      const line = networkLineError(e, text);
      if (line) setError(line);
      else setFormError(serviceErrorText(e, "Failed to save the network access"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <div
        role="radiogroup"
        aria-labelledby="service-network-access-label"
        className="flex flex-col gap-3"
      >
        <p
          id="service-network-access-label"
          className="mb-1 text-xs font-semibold"
          style={{ color: "var(--color-text-secondary)" }}
        >
          Network access
        </p>
        {OPTIONS.map(({ value, label, text: description }) => {
          const blocked =
            value === "public_web" && hasCredential && service.network_access !== value;
          const descriptionId = `service-network-${value}-help`;
          return (
            <div key={value} className="flex flex-col gap-1.5">
              <label
                className="flex items-center gap-2 text-sm"
                style={{
                  color: blocked ? "var(--color-text-muted)" : "var(--color-text-primary)",
                  cursor: blocked ? "not-allowed" : "pointer",
                }}
              >
                <input
                  type="radio"
                  name="service-network-access"
                  value={value}
                  checked={mode === value}
                  disabled={blocked}
                  aria-describedby={description ? descriptionId : undefined}
                  onChange={() => {
                    setMode(value);
                    touched();
                  }}
                  className="h-3.5 w-3.5"
                  style={{ accentColor: "var(--color-warm-authority)" }}
                />
                {label}
              </label>
              {description && (
                <p
                  id={descriptionId}
                  className="pl-5 text-xs"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  {description}
                  {blocked && <> {PUBLIC_WEB_BLOCKED}</>}
                </p>
              )}
              {value === "allowlist" && (
                <div className="pl-5">
                  <Textarea
                    id="service-network-allowlist"
                    label="Network allowlist"
                    rows={8}
                    value={text}
                    spellCheck={false}
                    autoComplete="off"
                    className="font-mono"
                    placeholder={"api.example.com\n*.internal.example.com\n10.0.0.5:8443"}
                    helper={HELP}
                    error={error ?? undefined}
                    onChange={(e) => {
                      setText(e.target.value);
                      // Typing a host is choosing Listed hosts.
                      setMode("allowlist");
                      touched();
                    }}
                  />
                </div>
              )}
            </div>
          );
        })}
      </div>
      <TabSaveRow
        agentId="btn-save-service-network"
        dirty={dirty}
        saving={saving}
        onSave={() => {
          save().catch(() => {});
        }}
        label="Save network access"
        error={formError}
        note={saved ? "Saved. It applies from the next call; no new version was created." : null}
      />
    </div>
  );
}
