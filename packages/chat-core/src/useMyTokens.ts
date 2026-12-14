import type { createClient } from "@collhive/api-client";
import type { MeTokenOut } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

interface UseMyTokensResult {
  tokens: MeTokenOut[];
  loading: boolean;
  refetch: () => Promise<void>;
  disconnect: (serverId: string) => Promise<void>;
  /** Replaces a per-user static credential
   * in place (no disconnect needed first). Returns an error message
   * string on failure, or undefined on success. */
  setCredential: (serverId: string, credential: string) => Promise<string | undefined>;
}

export function useMyTokens(client: Client): UseMyTokensResult {
  const [tokens, setTokens] = useState<MeTokenOut[]>([]);
  const [loading, setLoading] = useState(false);

  const refetch = useCallback(async () => {
    if (!client) return;
    setLoading(true);
    try {
      const list = await client.listMyTokens();
      setTokens(list);
    } catch {
      // swallow — show stale list
    } finally {
      setLoading(false);
    }
  }, [client]);

  useEffect(() => {
    if (!client) return;
    void refetch();
  }, [client, refetch]);

  async function disconnect(serverId: string) {
    if (!client) return;
    await client.disconnectMyToken(serverId);
    await refetch();
  }

  async function setCredential(serverId: string, credential: string): Promise<string | undefined> {
    if (!client) return "Not connected — try again in a moment.";
    try {
      await client.setMyCredential(serverId, credential);
    } catch (err) {
      return err instanceof Error ? err.message : "Could not save this credential.";
    }
    await refetch();
    return undefined;
  }

  return { tokens, loading, refetch, disconnect, setCredential };
}
