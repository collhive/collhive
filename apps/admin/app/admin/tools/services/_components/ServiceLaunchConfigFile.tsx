"use client";

import { Input } from "@/app/admin/_components/Input";
import { Select } from "@/app/admin/_components/Select";
import { Textarea } from "@/app/admin/_components/Textarea";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import {
  CONFIG_FILE_PLACEHOLDER,
  type ConfigFileDraft,
  DEFAULT_CONFIG_FILENAME,
  emptyConfigFile,
} from "@/lib/launchSpec";
import type { ServiceErrors } from "@/lib/services";
import { PlaceholderSelect } from "./PlaceholderSelect";

/**
 * An optional config file for a server that reads its settings from a file rather than the
 * environment. It is written for each call, mode 0600, in the call's private directory, and
 * its path is handed over in a variable or, with `{{ config_file }}`, as an argument. The
 * template holds placeholders; the employee's credential is filled in per call.
 */
export function ServiceLaunchConfigFile({
  config,
  onChange,
  errors,
  secretNames,
}: {
  config: ConfigFileDraft | null;
  onChange: (config: ConfigFileDraft | null) => void;
  errors: ServiceErrors;
  secretNames: readonly string[];
}) {
  return (
    <div className="flex flex-col gap-3" data-agent-id="service-launch-config-file">
      <Toggle
        id="launch-config-enabled"
        label="Write a config file for each call"
        checked={config !== null}
        onChange={(on) => onChange(on ? emptyConfigFile() : null)}
      />
      {errors.config_file && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {errors.config_file}
        </p>
      )}
      {config && (
        <>
          <Textarea
            id="launch-config-template"
            label="File contents (a template)"
            rows={8}
            value={config.template}
            className="font-mono"
            spellCheck={false}
            placeholder={'{"token": "{{ credential.value }}"}'}
            onChange={(e) => onChange({ ...config, template: e.target.value })}
          />
          <PlaceholderSelect
            id="launch-config-picker"
            label="Insert a placeholder into the file"
            secretNames={secretNames}
            onInsert={(template) => onChange({ ...config, template: config.template + template })}
          />
          <Input
            id="launch-config-filename"
            label="File name"
            value={config.filename}
            className="font-mono"
            placeholder={DEFAULT_CONFIG_FILENAME}
            spellCheck={false}
            helper="Some servers care about the extension, for example server.json."
            onChange={(e) => onChange({ ...config, filename: e.target.value })}
          />
          <Select
            id="launch-config-path-mode"
            label="How the server finds the file"
            value={config.pathMode}
            onChange={(e) =>
              onChange({ ...config, pathMode: e.target.value === "arg" ? "arg" : "env" })
            }
          >
            <option value="env">The path is in an environment variable</option>
            <option value="arg">The path is an argument ({CONFIG_FILE_PLACEHOLDER})</option>
          </Select>
          {config.pathMode === "env" ? (
            <Input
              id="launch-config-env-name"
              label="Variable that holds the path"
              value={config.envName}
              className="font-mono"
              placeholder="CONFIG_PATH"
              spellCheck={false}
              onChange={(e) => onChange({ ...config, envName: e.target.value })}
            />
          ) : (
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Put {CONFIG_FILE_PLACEHOLDER} in one of the arguments above, for example{" "}
              <code>--config={CONFIG_FILE_PLACEHOLDER}</code>.
            </p>
          )}
        </>
      )}
    </div>
  );
}
