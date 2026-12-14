"use client";

import type { McpServerResponse, SecurityProfileResponse } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { InlinePanel } from "../../_components/InlinePanel";
import { SecurityProfileEditor } from "./SecurityProfileEditor";

/**
 * The Edit panel under a profile's row: loads the full profile
 * (its lists and its current drift warnings), then renders the inline
 * editor. No dialog.
 */
export function EditSecurityProfilePanel({
  profileId,
  profileName,
  servers,
  onSaved,
  onClose,
}: {
  profileId: string;
  profileName: string;
  servers: McpServerResponse[];
  onSaved: (saved: SecurityProfileResponse) => void;
  onClose: () => void;
}) {
  const client = useClient();
  const [profile, setProfile] = useState<SecurityProfileResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);

  useEffect(() => {
    let cancelled = false;
    client.admin
      .getSecurityProfile(profileId)
      .then((p) => {
        if (!cancelled) setProfile(p);
      })
      .catch(() => {
        if (!cancelled) setError("This profile could not be loaded.");
      });
    return () => {
      cancelled = true;
    };
  }, [client, profileId]);

  return (
    <InlinePanel
      title={`Edit ${profileName}`}
      onClose={onClose}
      contentReady={profile !== null || error !== null}
      dirty={dirty}
    >
      {error ? (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      ) : profile === null ? (
        <Loader2 size={14} className="animate-spin" aria-label="Loading profile" />
      ) : (
        <SecurityProfileEditor
          profile={profile}
          servers={servers}
          onSaved={onSaved}
          onCancel={onClose}
          onDirtyChange={setDirty}
        />
      )}
    </InlinePanel>
  );
}
