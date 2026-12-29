"use client";

import type { BlockedSiteResponse, ExecutionEnvironmentResponse } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { checkSiteEntry, ENVIRONMENT_MAX_SITES } from "@/lib/networkAllowlist";

const muted = { color: "var(--color-text-muted)" } as const;

export const NO_BLOCKED_SITES_MESSAGE =
  "No site has been blocked yet. When a sandbox tries to reach a site that is not on the list, it shows up here.";

/**
 * The "Blocked sites" card of a workspace limited to a list of sites: the hosts its sandboxes
 * tried to reach that the list refused, newest first, with how many times. "Add to the list" is the
 * ordinary, audited save of the workspace with that host added; it applies to the next sandbox.
 * Only shown while the workspace has a list.
 */
export function EnvironmentBlockedSitesCard({
  environment,
  reloadSignal = 0,
  onSaved,
}: {
  environment: ExecutionEnvironmentResponse;
  /** Bump to refetch (the assistant changed the list). */
  reloadSignal?: number;
  /** The workspace as saved after a host was added. */
  onSaved: (saved: ExecutionEnvironmentResponse) => void;
}) {
  const client = useClient();
  const [sites, setSites] = useState<BlockedSiteResponse[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [problem, setProblem] = useState<{ host: string; text: string } | null>(null);
  const [adding, setAdding] = useState<string | null>(null);
  const list = environment.network_allowlist ?? null;

  const load = useCallback(async () => {
    try {
      setSites((await client.admin.getEnvironmentBlockedSites(environment.id)).sites);
      setError(null);
    } catch (e) {
      setError(apiErrorText(e, "Failed to load the blocked sites"));
    }
  }, [client, environment.id]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: reloadSignal and the list re-run the load on purpose.
  useEffect(() => {
    if (list !== null) load();
  }, [load, reloadSignal, list]);

  if (list === null) return null;

  async function add(host: string) {
    setProblem(null);
    const checked = checkSiteEntry(host);
    if (checked.error !== undefined) {
      setProblem({ host, text: `${host} cannot be added: ${checked.error}` });
      return;
    }
    setAdding(host);
    try {
      // The list on screen may be stale (another admin, the assistant): append to the current one.
      const fresh = await client.admin.getExecutionEnvironment(environment.id);
      const current = fresh.network_allowlist ?? null;
      if (current === null) {
        // The list was removed meanwhile: the page takes the current workspace (and this card
        // goes with the list); nothing is added.
        onSaved(fresh);
        return;
      }
      if (current.includes(host)) {
        onSaved(fresh);
        await load();
        return;
      }
      if (current.length >= ENVIRONMENT_MAX_SITES) {
        // A wildcard stands for one name in front of its domain: only a name with a parent that is
        // itself a domain (three labels or more) has a useful one.
        const labels = host.split(".");
        const parent = labels.length >= 3 ? labels.slice(1).join(".") : null;
        setProblem({
          host,
          text: `The list is full (${ENVIRONMENT_MAX_SITES} sites). Remove one${parent ? `, or replace several with a wildcard such as *.${parent}` : ""}.`,
        });
        return;
      }
      const saved = await client.admin.patchExecutionEnvironment(environment.id, {
        network_allowlist: [...current, host],
      });
      onSaved(saved);
      await load();
    } catch (e) {
      setProblem({ host, text: apiErrorText(e, `${host} could not be added.`) });
    } finally {
      setAdding(null);
    }
  }

  return (
    <Card header={{ title: "Blocked sites" }}>
      <div className="flex flex-col gap-2" data-agent-id="environment-blocked-sites">
        <p className="text-xs" style={muted}>
          Sites a sandbox of this workspace tried to reach that its list refused. Adding one takes
          effect in the next sandbox.
        </p>
        {error && (
          <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}
        {problem && (
          <p
            role="alert"
            data-testid="blocked-site-problem"
            className="text-xs"
            style={{ color: "var(--color-error)" }}
          >
            {problem.text}
          </p>
        )}
        {sites !== null && sites.length === 0 && (
          <p className="text-sm" data-testid="blocked-sites-empty" style={muted}>
            {NO_BLOCKED_SITES_MESSAGE}
          </p>
        )}
        {sites !== null && sites.length > 0 && (
          <table className="w-full text-sm" aria-label="Blocked sites">
            <thead>
              <tr className="text-left text-xs" style={muted}>
                <th className="py-1 font-normal">Site</th>
                <th className="py-1 font-normal">Times blocked</th>
                <th className="py-1 font-normal">Last seen</th>
                <th className="py-1" />
              </tr>
            </thead>
            <tbody>
              {sites.map((s) => (
                <tr key={s.host}>
                  <td className="py-1 font-mono">{s.host}</td>
                  <td className="py-1">{s.count}</td>
                  <td className="py-1" title={s.last_seen}>
                    {relativeTime(s.last_seen)}
                  </td>
                  <td className="py-1 text-right">
                    {s.allowed_now ? (
                      <span className="text-xs" style={muted}>
                        On the list
                      </span>
                    ) : (
                      <Btn
                        variant="secondary"
                        disabled={adding !== null}
                        aria-label={`Add ${s.host} to the list`}
                        onClick={() => add(s.host)}
                      >
                        Add to the list
                      </Btn>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </Card>
  );
}
