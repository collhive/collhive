"use client";

import { AutomationGraphComposer, useAutomationBlockCatalog } from "@collhive/chat-ui";
import type { AutomationOut, BlueprintAdminDetail } from "@collhive/types";
import { Loader2 } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { useClient } from "@/lib/client";
import { PersonaSkillReadinessBand } from "../_components/PersonaSkillReadinessBand";
import { makeBlueprintDraftClient, stepToAutomationStepOut } from "../_lib/blueprintAdapter";

/**
 * The admin blueprint composer host — a THIN host over the shared
 * `@collhive/chat-ui` composer: this
 * component supplies the data source (the blueprint API, via
 * `makeBlueprintDraftClient`) and the toolbar's published/draft status
 * vocabulary; everything else (Board/Canvas, the block picker, the step
 * config panel, Save/Validate, the confirm-required/conflict/other
 * save-error banners) is the shared component's own, unmodified behavior.
 *
 * Fetches the blueprint ONCE here (for the page's own title/published
 * chrome, and to 404 cleanly before mounting anything) — the composer
 * itself fetches it again internally for the graph, mirroring the
 * employee host's own two-tier fetch (list row -> composer's own detail
 * fetch); see that component's docstring.
 */
export function BlueprintComposerPageInner({ blueprintId }: { blueprintId: string }) {
  const client = useClient();
  const router = useRouter();
  const catalog = useAutomationBlockCatalog(client);
  const draftClient = useMemo(() => makeBlueprintDraftClient(client), [client]);

  const [blueprint, setBlueprint] = useState<BlueprintAdminDetail | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [loading, setLoading] = useState(true);

  // biome-ignore lint/correctness/useExhaustiveDependencies: blueprintId/client are fixed for this page's lifetime (a different blueprint is a different route/mount).
  useEffect(() => {
    let cancelled = false;
    client.admin
      .getBlueprint(blueprintId)
      .then((b) => {
        if (!cancelled) setBlueprint(b);
      })
      .catch(() => {
        if (!cancelled) setNotFound(true);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (loading || catalog.loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2 size={24} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    );
  }

  if (notFound || !blueprint) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8">
        <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
          This blueprint could not be found.
        </p>
        <Link href="/admin/automations/workflows" style={{ color: "var(--color-accent-text)" }}>
          ← Back to Automations
        </Link>
      </div>
    );
  }

  // the admin blueprint API rejects
  // ANY `delivery/webhook` step outright (`admin_blueprint_delivery_
  // webhook_unsupported` — a deferral: there is no per-enabler
  // `delivery_target_url` at authoring time) — offering it in the picker
  // is a guaranteed dead end (pick it, fill in a Target URL, Save, 422).
  // Filtered here, in the admin host only; the employee catalog
  // (`AutomationsScreen`'s own fetch) is untouched — a webhook delivery is
  // a fully supported USER-composed automation.
  const adminBlocksByColumn = {
    ...catalog.blocksByColumn,
    send: catalog.blocksByColumn.send.filter((b) => b.subtype !== "webhook"),
  };

  const readiness = blueprint.persona_skill_readiness;

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      {/* The persona health marker — shown only
          while a persona this blueprint is attached to misses a step's
          skill (runs through it are refused). */}
      {readiness && !readiness.ready && (
        <div
          className="flex shrink-0 flex-col gap-3 px-6 py-3"
          style={{ borderBottom: "1px solid var(--color-border-dark)" }}
        >
          <PersonaSkillReadinessBand readiness={readiness} />
        </div>
      )}
      <AutomationGraphComposer
        automationId={blueprintId}
        title={blueprint.display_name}
        // the lean blueprint fetch
        // above already carries `steps` — feeding it to the composer avoids
        // a flash of "0 steps · 0 triggers · 0 deliveries" while the
        // composer's own (separate) detail fetch for the graph is in flight.
        initialSteps={(blueprint.steps ?? []).map(stepToAutomationStepOut)}
        statusForDirty={(dirty) => (dirty ? "draft" : blueprint.published ? "published" : "draft")}
        blocksByColumn={adminBlocksByColumn}
        blockById={catalog.blockById}
        client={draftClient}
        backLabel="Automations"
        onBack={() => router.push("/admin/automations/workflows")}
        onServerAutomationChanged={(updated: AutomationOut) => {
          setBlueprint((prev) =>
            prev
              ? { ...prev, display_name: updated.display_name, published: updated.enabled }
              : prev
          );
          // A saved graph can change which skills its steps run — refresh
          // the readiness band.
          client.admin
            .getBlueprint(blueprintId)
            .then((fresh) =>
              setBlueprint((prev) =>
                prev ? { ...prev, persona_skill_readiness: fresh.persona_skill_readiness } : prev
              )
            )
            .catch(() => {});
        }}
      />
    </div>
  );
}
