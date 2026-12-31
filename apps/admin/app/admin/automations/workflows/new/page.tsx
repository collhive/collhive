"use client";

import { ApiError } from "@collhive/api-client";
import { Check } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { useClient } from "@/lib/client";

/**
 * `/admin/automations/workflows/new` (migrated off
 * `NewBlueprintModal`'s form dialog):
 * `NewBlueprintModal` has exactly one field, Name — everything else
 * (trigger, steps, delivery) is composed next. On Create, navigates
 * straight into the composer, matching the deleted modal's own
 * create-shell-then-composer flow.
 */
export default function BlueprintNewPage() {
  const client = useClient();
  const router = useRouter();
  const [displayName, setDisplayName] = useState("");
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function cancel() {
    router.push("/admin/automations/workflows");
  }

  async function submit() {
    if (!displayName.trim()) {
      setError("Name is required.");
      return;
    }
    setCreating(true);
    setError(null);
    try {
      const created = await client.admin.createBlueprint({
        display_name: displayName.trim(),
      });
      router.push(`/admin/automations/workflows/${created.id}`);
    } catch (e) {
      if (e instanceof ApiError) {
        setError(e.message || "Failed to create blueprint");
      } else {
        setError(e instanceof Error ? e.message : "Failed to create blueprint");
      }
    } finally {
      setCreating(false);
    }
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <PageHeader title="New automation blueprint" />

        <div className="max-w-[480px]">
          <Input
            label="Name"
            id="form-blueprint-new-name"
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            placeholder="Daily Digest"
            autoFocus
            helper="Everything else — trigger, steps, delivery — is composed next."
            onKeyDown={(e) => {
              if (e.key === "Enter") void submit();
            }}
          />
          {error && (
            <p
              data-agent-id="form-blueprint-new-error"
              className="mt-2 text-xs"
              style={{ color: "var(--color-error)" }}
            >
              {error}
            </p>
          )}
        </div>
      </div>

      <section
        aria-label="Save bar"
        className="flex shrink-0 items-center justify-end gap-3 px-8 py-4"
        style={{
          borderTop: "1px solid var(--color-border-dark)",
          background: "var(--color-surface)",
        }}
      >
        <span className="mr-auto text-[11px]" style={{ color: "var(--color-text-muted)" }}>
          Nothing is created until you press Create.
        </span>
        <Btn variant="ghost" onClick={cancel} disabled={creating}>
          Cancel
        </Btn>
        <Btn variant="primary" onClick={submit} disabled={creating} icon={<Check size={13} />}>
          {creating ? "Creating…" : "Create"}
        </Btn>
      </section>
    </div>
  );
}
