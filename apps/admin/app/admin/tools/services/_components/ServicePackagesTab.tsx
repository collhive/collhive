"use client";

import type { ServiceResponse } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import { PackagesEditor } from "@/app/admin/tools/environments/_components/PackagesEditor";
import { SpecListEditor } from "@/app/admin/tools/environments/_components/SpecListEditor";
import { useClient } from "@/lib/client";
import {
  ENVIRONMENT_MAX_NPM_PACKAGES,
  ENVIRONMENT_MAX_PIP_PACKAGES,
} from "@/lib/executionEnvironments";
import {
  changesImage,
  FORM_ERROR_KEY,
  type ServiceErrors,
  serviceErrorText,
  servicePackagesDraftOf,
  servicePackagesPatchOf,
  serviceRefusalOf,
  validateServicePackages,
} from "@/lib/services";
import { TabSaveRow } from "./TabSaveRow";

const INSTALL_SCRIPTS_NOTE =
  "Off: npm runs no install scripts and pip installs prebuilt wheels only. On: both may run package code while the image is built.";

/**
 * The Packages tab: the base image, the Debian (apt) packages and the pip
 * list (Python service) or npm list (Node.js service), plus the install
 * scripts switch. These are part of a version: saving sends only the fields
 * that changed, and a change to what the image is built from queues an image
 * build and a new version, which stays a draft until it is published.
 */
export function ServicePackagesTab({
  service,
  onSaved,
  onDirtyChange,
  onOpenStatus,
}: {
  service: ServiceResponse;
  onSaved: (service: ServiceResponse) => void;
  onDirtyChange: (dirty: boolean) => void;
  onOpenStatus: () => void;
}) {
  const client = useClient();
  const [draft, setDraft] = useState(() => servicePackagesDraftOf(service));
  const [attempted, setAttempted] = useState(false);
  const [serverErrors, setServerErrors] = useState<ServiceErrors>({});
  const [saving, setSaving] = useState(false);
  const [queued, setQueued] = useState(false);

  const python = service.runtime === "python";
  const stdio = service.runtime === "stdio_mcp";
  const mcpPackage = service.pip_packages[0] ?? service.npm_packages[0] ?? null;
  const dirty = Object.keys(servicePackagesPatchOf(draft, service)).length > 0;
  const errors = {
    ...serverErrors,
    ...(attempted ? validateServicePackages(draft, service.runtime) : {}),
  };

  const onDirtyRef = useRef(onDirtyChange);
  onDirtyRef.current = onDirtyChange;
  useEffect(() => {
    onDirtyRef.current(dirty);
  }, [dirty]);

  function update(patch: Partial<typeof draft>) {
    setDraft((d) => ({ ...d, ...patch }));
    setServerErrors({});
    setQueued(false);
  }

  async function save() {
    setAttempted(true);
    setServerErrors({});
    if (Object.keys(validateServicePackages(draft, service.runtime)).length > 0) return;
    const patch = servicePackagesPatchOf(draft, service);
    setSaving(true);
    try {
      const saved = await client.admin.patchService(service.id, patch);
      onSaved(saved);
      setDraft(servicePackagesDraftOf(saved));
      setAttempted(false);
      setQueued(changesImage(patch));
    } catch (e) {
      setServerErrors(
        serviceRefusalOf(e) ?? {
          [FORM_ERROR_KEY]: serviceErrorText(e, "Failed to save the packages"),
        }
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Packages and the base image are part of a version. Saving them queues an image build and a
        new version, which stays a draft until you publish it.
      </p>
      <Card header={{ title: "Image" }}>
        <Input
          id="service-base-image"
          label="Base image"
          value={draft.baseImage}
          className="font-mono"
          spellCheck={false}
          autoComplete="off"
          helper="Any registry; the image must be apt-based (Debian or Ubuntu)."
          error={errors.base_image}
          onChange={(e) => update({ baseImage: e.target.value })}
        />
      </Card>
      <Card header={{ title: "Packages" }}>
        <PackagesEditor
          packages={draft.packages}
          errors={errors}
          onChange={(packages) => update({ packages })}
        />
      </Card>
      <Card
        header={{
          title: stdio ? "MCP server package" : python ? "Python packages" : "Node.js packages",
        }}
      >
        <div className="flex flex-col gap-4">
          {stdio ? (
            <p
              className="text-xs"
              data-testid="service-mcp-package"
              style={{ color: "var(--color-text-secondary)" }}
            >
              <span className="font-mono">{mcpPackage ?? "—"}</span> — named in the launch spec on
              the Code tab, installed into the image when it is built.
            </p>
          ) : python ? (
            <SpecListEditor
              kind="pip"
              entries={draft.specs}
              errors={errors}
              max={ENVIRONMENT_MAX_PIP_PACKAGES}
              placeholder="requests==2.32.3"
              help="pip packages installed into the image: a name, optionally with a version (requests, requests==2.32.3, requests>=2,<3). Without a version the latest is taken when the image is built."
              onChange={(specs) => update({ specs })}
            />
          ) : (
            <SpecListEditor
              kind="npm"
              entries={draft.specs}
              errors={errors}
              max={ENVIRONMENT_MAX_NPM_PACKAGES}
              placeholder="lodash@4.17.21"
              help="npm packages installed globally into the image: a name, optionally scoped, optionally with a version or range (lodash, lodash@4.17.21, @types/node@^20). Without a version the latest is taken when the image is built."
              onChange={(specs) => update({ specs })}
            />
          )}
          <div className="flex flex-col gap-1">
            <Toggle
              id="service-allow-install-scripts"
              label="Allow install scripts"
              checked={draft.allowInstallScripts}
              onChange={(allowInstallScripts) => update({ allowInstallScripts })}
            />
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              {INSTALL_SCRIPTS_NOTE}
            </p>
          </div>
        </div>
      </Card>
      <TabSaveRow
        agentId="btn-save-service-packages"
        dirty={dirty}
        saving={saving}
        onSave={() => {
          save().catch(() => {});
        }}
        label="Save packages"
        error={errors[FORM_ERROR_KEY]}
        note={
          queued ? (
            <span>
              A new image is being built and a new version is queued.{" "}
              <Btn variant="ghost" size="sm" onClick={onOpenStatus}>
                See the Status tab
              </Btn>
            </span>
          ) : null
        }
      />
    </div>
  );
}
