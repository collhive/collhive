"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { SegmentedControl } from "@/app/admin/_components/SegmentedControl";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { useClient } from "@/lib/client";
import {
  emptyNewService,
  FORM_ERROR_KEY,
  type NewServiceDraft,
  newServiceBodyOf,
  RUNTIME_OPTIONS,
  type ServiceErrors,
  type ServiceRuntime,
  STARTER_SOURCE,
  serviceErrorText,
  serviceRefusalOf,
  validateNewService,
} from "@/lib/services";
import { ServiceCodeEditor } from "../_components/ServiceCodeEditor";

/**
 * `/admin/tools/services/new`: a name, the type (Python, Node.js, or
 * an existing MCP server run unchanged; fixed once the service is created) and the code
 * (for an MCP server its launch spec), pre-filled with a short working example. Creating makes a DRAFT: its tools are extracted
 * in the background and nothing is published - employees cannot use the
 * service until an admin publishes a version. On success the admin lands on
 * the service's page.
 *
 * Switching the language replaces the code with that language's starter only
 * while the code is still an untouched starter; code the admin wrote is never
 * overwritten.
 */
export function ServiceNewPageInner() {
  const client = useClient();
  const router = useRouter();
  const [draft, setDraft] = useState<NewServiceDraft>(emptyNewService);
  const [attempted, setAttempted] = useState(false);
  const [serverErrors, setServerErrors] = useState<ServiceErrors>({});
  const [saving, setSaving] = useState(false);

  const errors = { ...serverErrors, ...(attempted ? validateNewService(draft) : {}) };
  const stdio = draft.runtime === "stdio_mcp";

  function update(patch: Partial<NewServiceDraft>) {
    setDraft((d) => ({ ...d, ...patch }));
    setServerErrors({});
  }

  function chooseRuntime(runtime: ServiceRuntime) {
    const untouched = Object.values(STARTER_SOURCE).includes(draft.source);
    update({ runtime, ...(untouched ? { source: STARTER_SOURCE[runtime] } : {}) });
  }

  async function create() {
    setAttempted(true);
    setServerErrors({});
    if (Object.keys(validateNewService(draft)).length > 0) return;
    setSaving(true);
    try {
      const created = await client.admin.createService(newServiceBodyOf(draft));
      router.push(`/admin/tools/services/${created.id}`);
    } catch (e) {
      const refusal = serviceRefusalOf(e);
      const field = refusal ? Object.keys(refusal)[0] : null;
      // Only the name and the code have an input here; any other refusal is the form's.
      if (refusal && (field === "display_name" || field === "source")) setServerErrors(refusal);
      else if (refusal && field?.startsWith("source.")) setServerErrors({ source: refusal[field] });
      else
        setServerErrors({ [FORM_ERROR_KEY]: serviceErrorText(e, "Failed to create the service") });
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <div className="mx-auto flex w-full flex-col gap-5" style={{ maxWidth: 960 }}>
          <PageHeader
            title="New service"
            description="A tool you write once, or an existing MCP server you run unchanged. CollHive runs it as each employee in a sandbox. Creating a service saves a draft; nothing is published until you publish a version."
          />
          <Card header={{ title: "Service" }}>
            <div className="flex flex-col gap-4">
              <Input
                id="service-display-name"
                label="Name"
                value={draft.displayName}
                placeholder="Customer lookup"
                error={errors.display_name}
                onChange={(e) => update({ displayName: e.target.value })}
              />
              <div className="flex flex-col gap-1.5">
                <span
                  className="text-xs font-medium"
                  style={{ color: "var(--color-text-secondary)" }}
                >
                  Type
                </span>
                <SegmentedControl
                  aria-label="Type"
                  options={RUNTIME_OPTIONS}
                  value={draft.runtime}
                  onChange={chooseRuntime}
                />
                <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                  Fixed once the service is created.
                </span>
              </div>
            </div>
          </Card>
          <Card header={{ title: stdio ? "Launch spec" : "Code" }}>
            <ServiceCodeEditor
              id="service-source"
              label={stdio ? "Launch spec (YAML)" : "Code"}
              value={draft.source}
              onChange={(source) => update({ source })}
              error={errors.source}
              rows={stdio ? 10 : undefined}
              helper={
                stdio
                  ? "The existing MCP server to run: package (one exact version, npm name@1.2.3 or pip name==1.2.3), command (a command the package installs, then its fixed arguments), and optionally env and config_file. You can fill in the credential and the rest on the service's page, as a form."
                  : "The starter below is a working example. Each function marked as a tool becomes a tool employees can call."
              }
            />
          </Card>
          {errors[FORM_ERROR_KEY] && (
            <p
              role="alert"
              data-testid="service-form-error"
              className="text-sm"
              style={{ color: "var(--color-error)" }}
            >
              {errors[FORM_ERROR_KEY]}
            </p>
          )}
        </div>
      </div>
      <StickySaveBar
        mode="create"
        saving={saving}
        onCancel={() => router.push("/admin/tools/services")}
        onSave={create}
        saveLabel="Create service"
        savingLabel="Creating…"
        cancelAlwaysEnabled
        note="Nothing is created until you press Create."
      />
    </div>
  );
}
