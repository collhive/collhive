"use client";

import type { ServiceReadToolsResponse, ServiceResponse } from "@collhive/types";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { canReadToolsAsMe } from "@/lib/services";
import { TryConnectPrompt } from "./TryConnectPrompt";

/**
 * "Read tools as me": a server that will not list its tools without a real credential fails
 * the version when it is read with placeholder values. This starts the server once more with
 * the admin's OWN credential or account (the way Try it does) and stores the tools it lists as
 * that version's. The credential is used for that one run and kept nowhere; the page shows
 * the server's own (scrubbed) message when it still fails.
 */
export function ReadToolsAsMe({
  service,
  onChanged,
}: {
  service: Pick<ServiceResponse, "id" | "display_name" | "latest_revision" | "published_revision">;
  onChanged: () => void;
}) {
  const client = useClient();
  const [running, setRunning] = useState(false);
  const [answer, setAnswer] = useState<ServiceReadToolsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function read(): Promise<ServiceReadToolsResponse | null> {
    setRunning(true);
    setError(null);
    try {
      const result = await client.admin.readServiceToolsAsMe(
        service.id,
        service.latest_revision?.id
      );
      setAnswer(result);
      if (result.outcome === "ok") onChanged();
      return result;
    } catch (e) {
      setError(apiErrorText(e, "Failed to read the tools"));
      return null;
    } finally {
      setRunning(false);
    }
  }

  if (!canReadToolsAsMe(service)) {
    return (
      <p
        data-testid="read-tools-published"
        className="text-xs"
        style={{ color: "var(--color-text-muted)" }}
      >
        The tools of the published version change only through a new version: save a change, read
        its tools (Read tools as me), then publish it.
      </p>
    );
  }

  const needsConnect = answer?.outcome === "needs_credential" || answer?.outcome === "needs_oauth";

  return (
    <div className="flex flex-col gap-2" data-testid="read-tools-as-me">
      <div className="flex flex-wrap items-center gap-3">
        <Btn
          variant="secondary"
          size="sm"
          data-agent-id="btn-read-tools-as-me"
          disabled={running}
          onClick={() => {
            read().catch(() => {});
          }}
        >
          {running ? "Reading…" : "Read tools as me"}
        </Btn>
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Starts the server with your own credential and stores the tools it lists as this
          version's.
        </span>
      </div>
      {answer?.outcome === "ok" && (
        <p role="status" data-testid="read-tools-ok" className="text-xs">
          Read {(answer.tools ?? []).length} tool{(answer.tools ?? []).length === 1 ? "" : "s"} and
          stored {(answer.tools ?? []).length === 1 ? "it" : "them"} as version{" "}
          {answer.revision_number}.
        </p>
      )}
      {needsConnect && answer && (
        <TryConnectPrompt
          service={service}
          response={answer}
          intro={`To read the tools as yourself, connect your own account for ${answer.needs_credential?.server_name ?? service.display_name}. Employees get the same prompt.`}
          onConnected={read}
          onDismiss={() => setAnswer(null)}
        />
      )}
      {(answer?.outcome === "failed" || answer?.outcome === "not_runnable") && (
        <p
          role="alert"
          data-testid="read-tools-error"
          className="whitespace-pre-wrap break-words font-mono text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {answer.error}
        </p>
      )}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
