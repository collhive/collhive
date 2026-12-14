import type { ProviderKind, ProviderKindInfo } from "@collhive/types";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";

/**
 * The kind pre-selected on `/admin/providers/new` for a typed name — exactly migration 0113's backfill rule, so a provider added under
 * an old-style name gets the SDK it would have had before the kind existed:
 * exactly "anthropic" → anthropic; contains "google", or exactly "gemini" →
 * google; anything else → the generic openai_compatible. Case-insensitive,
 * untrimmed (as the old rule). Only a default: the admin picks the kind.
 */
export function kindFromName(name: string): ProviderKind {
  const n = name.toLowerCase();
  if (n === "anthropic") return "anthropic";
  if (n.includes("google") || n === "gemini") return "google";
  return "openai_compatible";
}

/** The default model-list URL for `baseUrl` under `info` — the backend's
 * `default_discovery_url` rule (`{base_url}{discovery_path}`, trailing slash
 * ignored), computed from `GET /api/admin/providers/kinds`' template so the
 * create page can show it before anything is saved. `null` when the kind has
 * no default listing or no Base URL is typed yet. */
export function discoveryUrlFor(
  info: ProviderKindInfo | undefined,
  baseUrl: string
): string | null {
  const base = baseUrl.trim().replace(/\/+$/, "");
  if (!info?.discovery_path || !base) return null;
  return `${base}${info.discovery_path}`;
}

/** `GET /api/admin/providers/kinds`, once per mount. `kinds` is `null`
 * until it resolves; a failed load leaves it `null` and sets `error`. */
export function useProviderKinds(): { kinds: ProviderKindInfo[] | null; error: string | null } {
  const client = useClient();
  const [kinds, setKinds] = useState<ProviderKindInfo[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    client.admin
      .listProviderKinds()
      .then((k) => {
        if (live) setKinds(k);
      })
      .catch((e: unknown) => {
        if (live) setError(e instanceof Error ? e.message : "Failed to load provider kinds");
      });
    return () => {
      live = false;
    };
  }, [client]);
  return { kinds, error };
}
