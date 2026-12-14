"use client";

import type { ServiceResponse, ServiceSecretStatus, ServiceSecretsResponse } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { AddServiceSecret } from "./AddServiceSecret";
import { ClearServiceSecretModal } from "./ClearServiceSecretModal";
import { ServiceSecretValueForm } from "./ServiceSecretValueForm";

interface SecretRow {
  name: string;
  status: ServiceSecretStatus | null;
  referenced: boolean;
}

/** Every name that is set or that the code reads, A to Z. */
function rowsOf(data: ServiceSecretsResponse): SecretRow[] {
  const byName = new Map<string, SecretRow>();
  for (const s of data.secrets) byName.set(s.name, { name: s.name, status: s, referenced: false });
  for (const name of data.referenced) {
    const row = byName.get(name);
    if (row) row.referenced = true;
    else byName.set(name, { name, status: null, referenced: true });
  }
  return [...byName.values()].sort((a, b) => a.name.localeCompare(b.name));
}

export const PUBLIC_WEB_NO_SECRETS =
  "This service can reach any public website, so it cannot have secrets. Change Network first.";

export const SECRETS_EXPLANATION =
  'Values are encrypted and shown only as "Set" - nobody can read them back, you can only replace or clear them. Your code reads them as context.secrets["NAME"]. A change applies from the next call and creates no new version.';

/**
 * The Secrets tab: the service's own named secrets, inline (no dialog). Each
 * row is a name the draft code reads or one that is set: "Set" with when it
 * was last changed, or a "Missing" pill. A value is write-only - Set value /
 * Replace value open an inline password field that is emptied after saving;
 * Clear is a plain yes/no confirm. Nothing here ever holds a value longer
 * than the form being typed in.
 */
export function ServiceSecretsTab({
  service,
  onChanged,
}: {
  service: ServiceResponse;
  /** Something was set or cleared: the page re-reads the service (its missing-secrets list). */
  onChanged: () => void;
}) {
  const client = useClient();
  const [data, setData] = useState<ServiceSecretsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [clearing, setClearing] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await client.admin.listServiceSecrets(service.id));
      setError(null);
    } catch (e) {
      setError(apiErrorText(e, "Failed to load the secrets"));
    }
  }, [client, service.id]);

  // The code the names are read from changes with every saved version.
  // biome-ignore lint/correctness/useExhaustiveDependencies: reload when the source changes
  useEffect(() => {
    load().catch(() => {});
  }, [load, service.source_hash]);

  function changed() {
    setEditing(null);
    setClearing(null);
    load().catch(() => {});
    onChanged();
  }

  const publicWeb = service.network_access === "public_web";
  const rows = data ? rowsOf(data) : [];
  const missing = new Set(data?.missing ?? []);

  const columns: DataTableColumn<SecretRow>[] = [
    {
      key: "name",
      header: "Name",
      className: "font-mono text-xs",
      render: (r) => r.name,
    },
    {
      key: "state",
      header: "State",
      render: (r) =>
        r.status ? (
          <span className="flex flex-wrap items-center gap-2 text-xs">
            <Pill variant="success">Set</Pill>
            <span
              title={new Date(r.status.updated_at).toLocaleString()}
              style={{ color: "var(--color-text-muted)" }}
            >
              {relativeTime(r.status.updated_at)}
            </span>
            {!r.referenced && (
              <span style={{ color: "var(--color-text-muted)" }}>Not read by the code</span>
            )}
          </span>
        ) : (
          <Pill variant="warn">Missing</Pill>
        ),
    },
    {
      key: "actions",
      header: "",
      width: "220px",
      render: (r) => (
        <div className="flex gap-2">
          <Btn
            size="sm"
            variant="secondary"
            data-agent-id={`btn-set-secret-${r.name}`}
            aria-label={`${r.status ? "Replace" : "Set"} value for ${r.name}`}
            disabled={publicWeb}
            title={publicWeb ? PUBLIC_WEB_NO_SECRETS : undefined}
            onClick={() => setEditing(editing === r.name ? null : r.name)}
          >
            {r.status ? "Replace value" : "Set value"}
          </Btn>
          {r.status && (
            <Btn
              size="sm"
              variant="danger"
              data-agent-id={`btn-clear-secret-${r.name}`}
              aria-label={`Clear ${r.name}`}
              onClick={() => setClearing(r.name)}
            >
              Clear
            </Btn>
          )}
        </div>
      ),
    },
  ];

  return (
    <div className="flex flex-col gap-4">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        {SECRETS_EXPLANATION}
      </p>
      {error && (
        <p role="alert" className="text-sm" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <p
        data-testid="service-secrets-short-note"
        className="text-xs"
        style={{ color: "var(--color-text-muted)" }}
      >
        Values shorter than 4 characters are not scrubbed from a service's output or logs (they
        would mangle ordinary text): keep short values out of anything the code returns or logs.
      </p>
      {missing.size > 0 && (
        <p
          role="status"
          data-testid="service-secrets-missing"
          className="text-xs"
          style={{ color: "var(--color-attention)" }}
        >
          The code reads {[...missing].join(", ")}, which {missing.size === 1 ? "has" : "have"} no
          value yet.
        </p>
      )}
      {publicWeb && (
        <p
          role="status"
          data-testid="service-secrets-public-web"
          className="text-xs"
          style={{ color: "var(--color-attention)" }}
        >
          {PUBLIC_WEB_NO_SECRETS}
        </p>
      )}
      <DataTable
        aria-label="Secrets"
        columns={columns}
        rows={rows}
        getRowId={(r) => r.name}
        renderBelowRow={(r) =>
          editing === r.name ? (
            <ServiceSecretValueForm
              serviceId={service.id}
              name={r.name}
              replacing={r.status !== null}
              onDone={changed}
              onCancel={() => setEditing(null)}
            />
          ) : null
        }
        page={1}
        pageSize={Math.max(rows.length, 1)}
        totalCount={rows.length}
        onPageChange={() => {}}
        hideFooter
        loading={data === null && error === null}
        emptyMessage="No secrets yet. Add one below, then read it in your code as context.secrets[&quot;NAME&quot;]."
      />
      <AddServiceSecret
        serviceId={service.id}
        existing={rows.map((r) => r.name)}
        onAdded={changed}
        disabledReason={publicWeb ? PUBLIC_WEB_NO_SECRETS : undefined}
      />
      {clearing && (
        <ClearServiceSecretModal
          serviceId={service.id}
          name={clearing}
          onClose={() => setClearing(null)}
          onCleared={changed}
        />
      )}
    </div>
  );
}
