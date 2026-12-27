"use client";

import type { ServiceResponse } from "@collhive/types";
import { useEffect, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { useClient } from "@/lib/client";
import { editableSource, secretNamesOf } from "@/lib/launchSpec";
import {
  isStdioMcp,
  lineRange,
  nextVersionNumber,
  runtimeLabel,
  type ServiceErrors,
  serviceErrorText,
  serviceRefusalOf,
  versionLabel,
} from "@/lib/services";
import { HelperFilesCard } from "../../_components/HelperFilesCard";
import { ServiceCodeEditor } from "./ServiceCodeEditor";
import { ServiceExtractionState } from "./ServiceExtractionState";
import { ServiceLaunchEditor } from "./ServiceLaunchEditor";
import { ServiceSourceWarnings } from "./ServiceSourceWarnings";

/** A request to select a line of the code (a "Go to line" button on another tab). */
export interface LineRequest {
  line: number;
  nonce: number;
}

/**
 * The Code tab: the draft's source in a plain textarea and **Save as new
 * version**, which sends only `source`. A save writes an unpublished version;
 * the tab says so, then shows the extraction of its tools (the page re-reads
 * the service while it runs). The text itself lives on the page, so unsaved
 * edits survive a switch to another tab; this component stays mounted while
 * hidden for the same reason, and takes a `lineRequest` to select the line an
 * error names once it is the visible tab.
 */
export function ServiceCodeTab({
  service,
  source,
  onSourceChange,
  active,
  lineRequest,
  onLineHandled,
  onSaved,
  onGoToLine,
  polling,
  onRefresh,
}: {
  service: ServiceResponse;
  source: string;
  onSourceChange: (source: string) => void;
  active: boolean;
  lineRequest: LineRequest | null;
  onLineHandled: (nonce: number) => void;
  onSaved: (service: ServiceResponse) => void;
  onGoToLine: (line: number) => void;
  polling: { stopped: boolean; error: string | null; resume: () => void };
  /** Re-read the service (a stdio MCP service: after "Read tools as me"). */
  onRefresh?: () => void;
}) {
  const client = useClient();
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<ServiceErrors>({});
  const [note, setNote] = useState<string | null>(null);

  const stdio = isStdioMcp(service);
  // A stdio MCP service's stored source is the server's canonical YAML; the editor works on
  // its own rendering of it, so "unsaved" compares with that.
  const dirty = source !== (stdio ? editableSource(service) : service.source);
  const next = nextVersionNumber(service);

  useEffect(() => {
    if (!active || !lineRequest) return;
    const el = textareaRef.current;
    if (el) {
      el.focus();
      const range = lineRange(el.value, lineRequest.line);
      if (range) {
        el.setSelectionRange(range[0], range[1]);
        const lineHeight = Number.parseFloat(getComputedStyle(el).lineHeight) || 18;
        el.scrollTop = Math.max(0, (lineRequest.line - 3) * lineHeight);
      }
    }
    onLineHandled(lineRequest.nonce);
  }, [active, lineRequest, onLineHandled]);

  async function save() {
    setSaving(true);
    setError(null);
    setFieldErrors({});
    setNote(null);
    const before = service.latest_revision?.id ?? null;
    try {
      const saved = await client.admin.patchService(service.id, { source });
      onSaved(saved);
      if (stdio) onSourceChange(editableSource(saved));
      const revision = saved.latest_revision;
      const published = saved.published_revision;
      if (!revision || revision.id === before) {
        setNote(
          revision
            ? `No change: the code is the same as version ${revision.number}.`
            : "Nothing was saved."
        );
      } else {
        setNote(
          published
            ? `Saved as version ${revision.number}. It is a draft: employees keep calling version ${published.number} until you publish it.`
            : `Saved as version ${revision.number}. It is a draft: nobody can call this service until you publish a version.`
        );
      }
    } catch (e) {
      // A stdio MCP service's refusals are placed on its form by field (the editor shows the
      // ones that name no field); anything else is the one error line.
      const refusal = stdio ? serviceRefusalOf(e) : null;
      if (refusal) setFieldErrors(refusal);
      else setError(serviceErrorText(e, "Failed to save the code"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {stdio ? (
        <ServiceLaunchEditor
          service={service}
          source={source}
          textareaRef={textareaRef}
          errors={fieldErrors}
          secretNames={secretNamesOf(service)}
          onSourceChange={(value) => {
            onSourceChange(value);
            setNote(null);
          }}
        />
      ) : (
        <ServiceCodeEditor
          id="service-source"
          label={`Code (${runtimeLabel(service.runtime)})`}
          value={source}
          textareaRef={textareaRef}
          onChange={(value) => {
            onSourceChange(value);
            setNote(null);
          }}
          error={error ?? undefined}
          helper={
            'Your tools receive a context: context.user (id, email, display_name), context.credential, context.oauth_token, context.secrets["NAME"] and context.log(...).'
          }
        />
      )}
      {stdio && error && (
        <p
          role="alert"
          data-testid="service-code-error"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Btn
          data-agent-id="btn-save-new-version"
          disabled={!dirty || saving}
          onClick={() => {
            save().catch(() => {});
          }}
        >
          {saving
            ? "Saving…"
            : next
              ? `Save as new version (${versionLabel(next)})`
              : "Save as new version"}
        </Btn>
        {dirty && (
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Unsaved changes
          </span>
        )}
      </div>
      {note && (
        <p
          role="status"
          data-testid="service-code-saved"
          className="text-xs"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {note}
        </p>
      )}
      <ServiceSourceWarnings warnings={service.source_warnings ?? []} onGoToLine={onGoToLine} />
      <ServiceExtractionState
        service={service}
        onGoToLine={onGoToLine}
        polling={polling}
        onRefresh={onRefresh}
      />
      {!stdio && <HelperFilesCard kind="service" id={service.id} onChanged={onRefresh} />}
    </div>
  );
}
