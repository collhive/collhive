"use client";

import type { ServiceResponse } from "@collhive/types";
import { useEffect, useMemo, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { launchErrorsOf, launchFormOf, launchYamlOf } from "@/lib/launchSpec";
import type { ServiceErrors } from "@/lib/services";
import { DiscardYamlEditsModal } from "./DiscardYamlEditsModal";
import { ServiceCodeEditor } from "./ServiceCodeEditor";
import { ServiceLaunchForm } from "./ServiceLaunchForm";

/**
 * The Code tab of a service that runs an existing MCP server: the launch
 * spec as a form, or as YAML for whoever prefers to write it. The page holds the text that
 * is saved (`source`); the form edits it through `launchYamlOf`, so both views always save
 * the same thing and the server validates and stores the canonical form.
 *
 * The browser has no YAML parser, so the two views are not two-way: leaving YAML for the
 * form starts the form over from the last form state (the YAML edits are dropped, and the
 * editor says so). Text that arrives from outside - the Versions tab loading an older
 * version's code - opens the YAML view, where it is shown as it is.
 */
export function ServiceLaunchEditor({
  service,
  source,
  onSourceChange,
  errors,
  secretNames,
  textareaRef,
}: {
  service: ServiceResponse;
  source: string;
  onSourceChange: (source: string) => void;
  errors: ServiceErrors;
  secretNames: readonly string[];
  textareaRef?: React.Ref<HTMLTextAreaElement>;
}) {
  const [form, setForm] = useState(() => launchFormOf(service.launch));
  const [mode, setMode] = useState<"form" | "yaml">("form");
  const [confirmingDiscard, setConfirmingDiscard] = useState(false);
  const emitted = useRef(source);

  // Text that did not come from this editor (a version loaded into it) is shown as YAML.
  useEffect(() => {
    if (source !== emitted.current) {
      emitted.current = source;
      setMode("yaml");
    }
  }, [source]);

  function emit(text: string) {
    emitted.current = text;
    onSourceChange(text);
  }

  const placed = useMemo(() => launchErrorsOf(errors), [errors]);

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <Btn
          variant={mode === "form" ? "primary" : "secondary"}
          size="sm"
          aria-pressed={mode === "form"}
          onClick={() => {
            if (mode === "form") return;
            const text = launchYamlOf(form);
            if (text !== source) {
              setConfirmingDiscard(true); // asked first: the YAML cannot be read into the form
              return;
            }
            setMode("form");
          }}
        >
          Form
        </Btn>
        <Btn
          variant={mode === "yaml" ? "primary" : "secondary"}
          size="sm"
          aria-pressed={mode === "yaml"}
          onClick={() => setMode("yaml")}
        >
          YAML
        </Btn>
      </div>
      {confirmingDiscard && (
        <DiscardYamlEditsModal
          onCancel={() => setConfirmingDiscard(false)}
          onConfirm={() => {
            setConfirmingDiscard(false);
            emit(launchYamlOf(form));
            setMode("form");
          }}
        />
      )}
      {placed.other && (
        <p
          role="alert"
          data-testid="launch-other-error"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {placed.other}
        </p>
      )}
      {mode === "form" ? (
        <ServiceLaunchForm
          form={form}
          onChange={(next) => {
            setForm(next);
            emit(launchYamlOf(next));
          }}
          errors={placed.form}
          secretNames={secretNames}
        />
      ) : (
        <ServiceCodeEditor
          id="service-source"
          label="Launch spec (YAML)"
          value={source}
          textareaRef={textareaRef}
          rows={16}
          onChange={emit}
          helper="package, command, env and config_file. Values are templates: {{ credential.value }}, {{ credential.username }}, {{ credential.password }}, {{ oauth_token }}, {{ secrets.NAME }}, {{ user.id }}, {{ user.email }}; only {{ config_file }} may appear in the command."
        />
      )}
    </div>
  );
}
