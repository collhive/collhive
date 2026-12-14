"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import { useState } from "react";
import { Card } from "@/app/admin/_components/Card";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import {
  ENVIRONMENT_MAX_NPM_PACKAGES,
  ENVIRONMENT_MAX_PIP_PACKAGES,
  type EnvironmentDraft,
  type EnvironmentErrors,
} from "@/lib/executionEnvironments";
import { CheckboxField } from "./CheckboxField";
import { SpecListEditor } from "./SpecListEditor";

type Box = "python" | "node";

const BOXES: Record<Box, { label: string; list: string; prerequisites: string }> = {
  python: { label: "Python", list: "pip", prerequisites: "python3, python3-venv" },
  node: { label: "Node.js", list: "npm", prerequisites: "nodejs, npm, ca-certificates" },
};

/** The note under the install-scripts switch. */
export const INSTALL_SCRIPTS_NOTE =
  "Off: npm runs no install scripts and pip installs prebuilt wheels only. On: both may run package code while the image is built.";

/**
 * The "Python and Node.js" card: a checkbox per language that
 * reveals its package list (installed into the image from the public pip /
 * npm registries, for the sandbox user), the "added for ..." apt
 * prerequisites, and - while either box is checked - the install-scripts
 * switch. Unchecking a box whose list is not empty asks first, then clears
 * the list (the API refuses a list whose box is off).
 */
export function LanguagePackagesCard({
  draft,
  errors,
  onChange,
}: {
  draft: EnvironmentDraft;
  errors: EnvironmentErrors;
  onChange: (patch: Partial<EnvironmentDraft>) => void;
}) {
  const [confirming, setConfirming] = useState<Box | null>(null);

  const state = {
    python: { on: draft.pythonEnabled, count: draft.pipPackages.length },
    node: { on: draft.nodeEnabled, count: draft.npmPackages.length },
  };

  function set(box: Box, on: boolean) {
    if (box === "python")
      onChange(on ? { pythonEnabled: true } : { pythonEnabled: false, pipPackages: [] });
    else onChange(on ? { nodeEnabled: true } : { nodeEnabled: false, npmPackages: [] });
  }

  function toggle(box: Box, on: boolean) {
    if (!on && state[box].count > 0) setConfirming(box);
    else set(box, on);
  }

  const asking = confirming ? BOXES[confirming] : null;
  return (
    <Card header={{ title: "Python and Node.js" }}>
      <div className="flex flex-col gap-4" data-agent-id="environment-languages">
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Install Python or Node.js into the image, with packages from the public PyPI and npm
          registries, ready for the sandbox user. The model is told how to run each and which
          versions were installed.
        </p>

        <div className="flex flex-col gap-3">
          <CheckboxField
            id="environment-python-enabled"
            label="Python"
            checked={draft.pythonEnabled}
            helper={
              draft.pythonEnabled
                ? undefined
                : "Adds python3 with a virtual environment and the pip package list."
            }
            onChange={(on) => toggle("python", on)}
          />
          {draft.pythonEnabled && (
            <div className="flex flex-col gap-2 pl-6" data-testid="environment-python-section">
              <p
                className="text-xs"
                data-testid="environment-python-added"
                style={{ color: "var(--color-text-muted)" }}
              >
                Added for Python: {BOXES.python.prerequisites} (apt).
              </p>
              <SpecListEditor
                kind="pip"
                entries={draft.pipPackages}
                errors={errors}
                max={ENVIRONMENT_MAX_PIP_PACKAGES}
                placeholder="pandas==2.2.3"
                help="pip packages installed into the image: a name, optionally with a version (pandas, pandas==2.2.3, pandas>=2,<3). Without a version the latest is taken when the image is built."
                onChange={(pipPackages) => onChange({ pipPackages })}
              />
            </div>
          )}
        </div>

        <div className="flex flex-col gap-3">
          <CheckboxField
            id="environment-node-enabled"
            label="Node.js"
            checked={draft.nodeEnabled}
            helper={
              draft.nodeEnabled ? undefined : "Adds nodejs and npm with the npm package list."
            }
            onChange={(on) => toggle("node", on)}
          />
          {draft.nodeEnabled && (
            <div className="flex flex-col gap-2 pl-6" data-testid="environment-node-section">
              <p
                className="text-xs"
                data-testid="environment-node-added"
                style={{ color: "var(--color-text-muted)" }}
              >
                Added for Node.js: {BOXES.node.prerequisites} (apt).
              </p>
              <SpecListEditor
                kind="npm"
                entries={draft.npmPackages}
                errors={errors}
                max={ENVIRONMENT_MAX_NPM_PACKAGES}
                placeholder="lodash@4.17.21"
                help="npm packages installed globally into the image: a name, optionally scoped, optionally with a version or range (lodash, lodash@4.17.21, @types/node@^20). Without a version the latest is taken when the image is built."
                onChange={(npmPackages) => onChange({ npmPackages })}
              />
            </div>
          )}
        </div>

        {(draft.pythonEnabled || draft.nodeEnabled) && (
          <div className="flex flex-col gap-1">
            <Toggle
              id="environment-allow-install-scripts"
              label="Allow install scripts"
              checked={draft.allowInstallScripts}
              onChange={(allowInstallScripts) => onChange({ allowInstallScripts })}
            />
            <p
              className="text-xs"
              data-testid="environment-install-scripts-note"
              style={{ color: "var(--color-text-muted)" }}
            >
              {INSTALL_SCRIPTS_NOTE}
            </p>
          </div>
        )}
      </div>

      {confirming && asking && (
        <ConfirmModal
          title={`Turn off ${asking.label}?`}
          description={`This clears the ${asking.list} package list (${state[confirming].count} ${
            state[confirming].count === 1 ? "package" : "packages"
          }). It takes effect when you save.`}
          onCancel={() => setConfirming(null)}
          onConfirm={() => {
            set(confirming, false);
            setConfirming(null);
          }}
          confirmLabel={`Turn off ${asking.label}`}
          busy={false}
          variant="danger"
          maxWidth={420}
          showCloseButton
        />
      )}
    </Card>
  );
}
