"use client";

import { X } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { emptyArgRow, type LaunchForm } from "@/lib/launchSpec";
import type { ServiceErrors } from "@/lib/services";
import { ServiceLaunchConfigFile } from "./ServiceLaunchConfigFile";
import { ServiceLaunchEnvRows } from "./ServiceLaunchEnvRows";

/**
 * The form behind a stdio MCP service's Code tab: the one pinned package
 * CollHive installs when the image is built, the program (a bin of that package) and its fixed
 * arguments, the environment and an optional config file. The server's refusals arrive in
 * `errors` keyed `package`, `program`, `arg:<i>`, `env`, `env:<NAME>` and `config_file`.
 */
export function ServiceLaunchForm({
  form,
  onChange,
  errors,
  secretNames,
}: {
  form: LaunchForm;
  onChange: (form: LaunchForm) => void;
  errors: ServiceErrors;
  secretNames: readonly string[];
}) {
  return (
    <div className="flex flex-col gap-4">
      <Card header={{ title: "Package" }}>
        <Input
          id="launch-package"
          label="Package, pinned to one exact version"
          value={form.pkg}
          className="font-mono"
          placeholder="@modelcontextprotocol/server-memory@2.0.1  or  mcp-server-time==2025.7.1"
          spellCheck={false}
          autoComplete="off"
          helper="npm: name@1.2.3. pip: name==1.2.3. It is installed into the image when it is built, never fetched at call time, so an upgrade is always your decision."
          error={errors.package}
          onChange={(e) => onChange({ ...form, pkg: e.target.value })}
        />
      </Card>
      <Card header={{ title: "Command" }}>
        <div className="flex flex-col gap-3">
          <Input
            id="launch-program"
            label="Program (a command the package installs)"
            value={form.program}
            className="font-mono"
            placeholder="mcp-server-time"
            spellCheck={false}
            autoComplete="off"
            error={errors.program}
            onChange={(e) => onChange({ ...form, program: e.target.value })}
          />
          {form.args.map((arg, i) => (
            <div key={arg.key} className="flex items-start gap-2">
              <div className="flex-1">
                <Input
                  id={`launch-arg-${i}`}
                  label={`Argument ${i + 1}`}
                  value={arg.value}
                  className="font-mono"
                  spellCheck={false}
                  autoComplete="off"
                  error={errors[`arg:${i}`]}
                  onChange={(e) =>
                    onChange({
                      ...form,
                      args: form.args.map((a) =>
                        a.key === arg.key ? { ...a, value: e.target.value } : a
                      ),
                    })
                  }
                />
              </div>
              <Btn
                variant="ghost"
                size="sm"
                aria-label={`Remove argument ${i + 1}`}
                onClick={() =>
                  onChange({ ...form, args: form.args.filter((a) => a.key !== arg.key) })
                }
              >
                <X size={14} />
              </Btn>
            </div>
          ))}
          <div>
            <Btn
              variant="secondary"
              size="sm"
              onClick={() => onChange({ ...form, args: [...form.args, emptyArgRow()] })}
            >
              Add argument
            </Btn>
          </div>
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Fixed arguments only, with no shell. A credential never goes on the command line (every
            process in the sandbox can read it): use the environment or a config file.
          </p>
        </div>
      </Card>
      <Card header={{ title: "Environment" }}>
        <ServiceLaunchEnvRows
          rows={form.env}
          onChange={(env) => onChange({ ...form, env })}
          errors={errors}
          secretNames={secretNames}
        />
      </Card>
      <Card header={{ title: "Config file" }}>
        <ServiceLaunchConfigFile
          config={form.configFile}
          onChange={(configFile) => onChange({ ...form, configFile })}
          errors={errors}
          secretNames={secretNames}
        />
      </Card>
    </div>
  );
}
