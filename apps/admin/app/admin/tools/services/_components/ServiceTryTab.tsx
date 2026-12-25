"use client";

import type { ToolLive } from "@collhive/chat-core";
import { ToolLiveView } from "@collhive/chat-ui";
import type {
  ServiceResponse,
  ServiceRevisionSummary,
  ServiceToolResponse,
  ServiceTryFile,
  ServiceTryResponse,
} from "@collhive/types";
import { Loader2, Play } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Select } from "@/app/admin/_components/Select";
import { Textarea } from "@/app/admin/_components/Textarea";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import {
  attachmentToken,
  fileParametersOf,
  parseArguments,
  prettyJson,
  readFileAsBase64,
  SERVICE_FILES_MAX_BYTES,
  serviceErrorText,
  skeletonArguments,
} from "@/lib/services";
import { ConfirmTryRunModal } from "./ConfirmTryRunModal";
import { TryConnectPrompt } from "./TryConnectPrompt";
import { TryFileInputs } from "./TryFileInputs";
import { type SentFileInfo, TryResult } from "./TryResult";
import { TryToolInfo } from "./TryToolInfo";

const DRAFT = "draft";

/** How long Try it waits for its run's container to appear before giving up on a live view. */
export const LIVE_VIEW_START_WAIT_MS = 120_000;
const LIVE_VIEW_RETRY_MS = 500;

/**
 * Opens the run's live view. The run starts after the handle was minted and may first start
 * its container, so the relay answers 404 until the call is in flight: retry briefly. Any other
 * failure (or the wait running out) shows no view.
 */
export function openTryLiveView(
  open: (handle: string, signal: AbortSignal) => Promise<Response>,
  wait: (ms: number) => Promise<void> = (ms) => new Promise((r) => setTimeout(r, ms))
) {
  return async (handle: string, signal: AbortSignal): Promise<Response> => {
    const until = Date.now() + LIVE_VIEW_START_WAIT_MS;
    for (;;) {
      try {
        return await open(handle, signal);
      } catch (e) {
        const notYet = (e as { status?: number }).status === 404;
        if (!notYet || signal.aborted || Date.now() >= until) throw e;
        await wait(LIVE_VIEW_RETRY_MS);
        if (signal.aborted) throw e;
      }
    }
  };
}
const NO_TOOLS: ServiceToolResponse[] = [];

export const FILE_TOO_LARGE =
  "That file is larger than 16 MB, the most a service tool can read in one call.";

/** What one run sends: the arguments (a file parameter holds its token) and the files. */
interface PreparedRun {
  args: Record<string, unknown>;
  files: ServiceTryFile[];
  info: SentFileInfo[];
}

export const TRY_NOTE =
  "Runs as you, with your own credential or account - exactly like an employee's call. Nothing is stored: the logs exist only on this screen.";

/**
 * The Try it tab: run one tool of a version (the draft by default, or any
 * succeeded version) as the admin, with their own credential or account.
 * The arguments start from a skeleton built from the tool's input schema; a
 * tool that is not read-only asks first. The run is one request that can take
 * a while (a container may be starting), so Run is disabled and shows
 * "Running..." meanwhile. A run that needs the admin's own credential or
 * OAuth consent shows the Connect prompt employees get and runs again once
 * connected.
 */
export function ServiceTryTab({
  service,
  versionId,
  onVersionChange,
}: {
  service: ServiceResponse;
  /** "draft" or a version's id: lives on the page so the Versions tab can pick one. */
  versionId: string;
  onVersionChange: (versionId: string) => void;
}) {
  const client = useClient();
  const [revisions, setRevisions] = useState<ServiceRevisionSummary[]>([]);
  const [versionTools, setVersionTools] = useState<ServiceToolResponse[] | null>(null);
  const [toolsError, setToolsError] = useState<string | null>(null);
  const [toolName, setToolName] = useState("");
  const [argsText, setArgsText] = useState("{}");
  const [argsError, setArgsError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<PreparedRun | null>(null);
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [response, setResponse] = useState<ServiceTryResponse | null>(null);
  const [sent, setSent] = useState<PreparedRun>({ args: {}, files: [], info: [] });
  const [chosenFiles, setChosenFiles] = useState<Record<string, File>>({});
  const [fileErrors, setFileErrors] = useState<Record<string, string>>({});
  const [promptDismissed, setPromptDismissed] = useState(false);
  // The running call's live view (a tool that streams): its id and handle, minted before the run.
  const [liveView, setLiveView] = useState<ToolLive | null>(null);

  const isDraft = versionId === DRAFT;
  const succeeded = revisions.filter((r) => r.status === "succeeded");
  const draftNumber = service.draft_revision?.number ?? null;

  // biome-ignore lint/correctness/useExhaustiveDependencies: a new or finished version changes the list
  useEffect(() => {
    let cancelled = false;
    client.admin
      .listServiceRevisions(service.id)
      .then((list) => {
        if (!cancelled) setRevisions([...list].sort((a, b) => b.number - a.number));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [client, service.id, service.latest_revision?.id, service.latest_revision?.status]);

  // The tools of a chosen version: the draft's are on the service.
  useEffect(() => {
    if (isDraft) {
      setVersionTools(null);
      setToolsError(null);
      return;
    }
    let cancelled = false;
    setVersionTools(null);
    setToolsError(null);
    client.admin
      .getServiceRevision(service.id, versionId)
      .then((r) => {
        if (!cancelled) setVersionTools(r.tools ?? []);
      })
      .catch((e) => {
        if (!cancelled) setToolsError(apiErrorText(e, "Failed to load that version's tools"));
      });
    return () => {
      cancelled = true;
    };
  }, [client, service.id, versionId, isDraft]);

  const tools = isDraft ? service.tools : (versionTools ?? NO_TOOLS);
  const tool = tools.find((t) => t.name === toolName) ?? null;
  const fileParameters = tool ? fileParametersOf(tool.input_schema) : [];

  const chooseTool = useCallback((t: ServiceToolResponse | undefined) => {
    setToolName(t?.name ?? "");
    setArgsText(t ? prettyJson(skeletonArguments(t.input_schema)) : "{}");
    setArgsError(null);
    setResponse(null);
    setRunError(null);
    setChosenFiles({});
    setFileErrors({});
  }, []);

  function chooseFile(name: string, file: File | null) {
    setFileErrors((errors) => {
      const { [name]: _gone, ...rest } = errors;
      return file && file.size > SERVICE_FILES_MAX_BYTES
        ? { ...rest, [name]: FILE_TOO_LARGE }
        : rest;
    });
    setChosenFiles((files) => {
      const { [name]: _gone, ...rest } = files;
      return file && file.size <= SERVICE_FILES_MAX_BYTES ? { ...rest, [name]: file } : rest;
    });
  }

  // Keep the chosen tool valid for the chosen version: the first one when it vanishes.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only when the list of tools changes
  useEffect(() => {
    if (tools.length > 0 && !tools.some((t) => t.name === toolName)) chooseTool(tools[0]);
    if (tools.length === 0 && toolName) chooseTool(undefined);
  }, [tools]);

  async function run(prepared: PreparedRun) {
    setRunning(true);
    setRunError(null);
    setPromptDismissed(false);
    setSent(prepared);
    // A streaming tool's view is minted BEFORE the run (which answers only when it ends);
    // a failure to mint just means the run has no live view.
    let liveCallId: string | undefined;
    if (tool?.streams) {
      try {
        const minted = await client.admin.tryServiceLive(service.id);
        liveCallId = minted.call_id;
        setLiveView({
          callId: minted.call_id,
          tool: toolName,
          serverId: service.id,
          serverKind: "service",
          maxFps: service.stream_max_fps ?? 10,
          kinds: ["frame", "text"],
          handle: minted.handle,
        });
      } catch {
        liveCallId = undefined;
      }
    }
    try {
      const result = await client.admin.tryService(service.id, {
        tool: toolName,
        arguments: prepared.args,
        ...(liveCallId ? { live_call_id: liveCallId } : {}),
        ...(prepared.files.length > 0 ? { files: prepared.files } : {}),
        ...(isDraft ? {} : { revision_id: versionId }),
      });
      setResponse(result);
    } catch (e) {
      setResponse(null);
      setRunError(serviceErrorText(e, "The run could not be started"));
    } finally {
      setLiveView(null);
      setRunning(false);
    }
  }

  /** The arguments and files of this run, or null (with the reason shown) when it cannot start. */
  async function prepareRun(): Promise<PreparedRun | null> {
    const parsed = parseArguments(argsText);
    if (!parsed.ok) {
      setArgsError(parsed.error);
      return null;
    }
    setArgsError(null);
    const args = { ...parsed.value };
    const files: ServiceTryFile[] = [];
    const info: SentFileInfo[] = [];
    const missing: Record<string, string> = {};
    for (const p of fileParameters) {
      const file = chosenFiles[p.name];
      if (!file) {
        delete args[p.name];
        if (p.required) missing[p.name] = `Choose a file for "${p.name}".`;
        continue;
      }
      const token = attachmentToken(files.length);
      files.push({
        token,
        name: file.name,
        content_type: file.type || null,
        data_base64: await readFileAsBase64(file),
      });
      info.push({ token, name: file.name, size: file.size });
      args[p.name] = token;
    }
    setFileErrors(missing);
    return Object.keys(missing).length > 0 ? null : { args, files, info };
  }

  async function requestRun() {
    const prepared = await prepareRun();
    if (!prepared) return;
    if (tool && !tool.read_only) {
      setConfirming(prepared);
      return;
    }
    await run(prepared);
  }

  const needsConnect =
    response && (response.outcome === "needs_credential" || response.outcome === "needs_oauth");

  return (
    <div className="flex flex-col gap-4">
      <div className="grid gap-4 md:grid-cols-2">
        <Select
          id="try-version"
          label="Version"
          value={versionId}
          onChange={(e) => {
            onVersionChange(e.target.value);
            setResponse(null);
          }}
        >
          <option value={DRAFT}>
            {draftNumber ? `Draft (version ${draftNumber})` : "Draft (no version yet)"}
          </option>
          {succeeded
            .filter((r) => r.id !== service.draft_revision?.id)
            .map((r) => (
              <option key={r.id} value={r.id}>
                {`Version ${r.number}${service.published_revision?.id === r.id ? " (published)" : ""}`}
              </option>
            ))}
        </Select>
        <Select
          id="try-tool"
          label="Tool"
          value={toolName}
          disabled={tools.length === 0}
          onChange={(e) => chooseTool(tools.find((t) => t.name === e.target.value))}
        >
          {tools.length === 0 && <option value="">No tools</option>}
          {tools.map((t) => (
            <option key={t.name} value={t.name}>
              {t.name}
            </option>
          ))}
        </Select>
      </div>

      {toolsError && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {toolsError}
        </p>
      )}
      {tools.length === 0 && !toolsError && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {isDraft
            ? "The draft has no tools yet. Save the code and wait for its tools to be extracted."
            : "Loading the tools of that version…"}
        </p>
      )}

      {tool && (
        <div className="grid gap-4 md:grid-cols-2">
          <Textarea
            id="try-arguments"
            label="Arguments (JSON)"
            rows={10}
            value={argsText}
            spellCheck={false}
            className="font-mono"
            error={argsError ?? undefined}
            onChange={(e) => {
              setArgsText(e.target.value);
              setArgsError(null);
            }}
          />
          <TryToolInfo tool={tool} />
        </div>
      )}
      {tool && fileParameters.length > 0 && (
        <TryFileInputs
          parameters={fileParameters}
          chosen={chosenFiles}
          errors={fileErrors}
          onChoose={chooseFile}
        />
      )}

      <div className="flex flex-col gap-2">
        <div>
          <Btn
            data-agent-id="btn-try-run"
            icon={running ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />}
            disabled={running || !tool}
            onClick={() => {
              requestRun().catch(() => {});
            }}
          >
            {running ? "Running…" : "Run"}
          </Btn>
        </div>
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {TRY_NOTE}
        </p>
      </div>

      {running && liveView && (
        <ToolLiveView
          live={liveView}
          open={openTryLiveView((handle, signal) => client.openLiveView(handle, signal))}
        />
      )}

      {runError && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {runError}
        </p>
      )}

      {response && needsConnect && !promptDismissed && (
        <TryConnectPrompt
          service={service}
          response={response}
          onConnected={() => run(sent)}
          onDismiss={() => setPromptDismissed(true)}
        />
      )}
      {response && !needsConnect && (
        <TryResult response={response} sentArguments={sent.args} sentFiles={sent.info} />
      )}

      {confirming && tool && (
        <ConfirmTryRunModal
          toolName={tool.name}
          onCancel={() => setConfirming(null)}
          onConfirm={() => {
            const prepared = confirming;
            setConfirming(null);
            run(prepared).catch(() => {});
          }}
        />
      )}
    </div>
  );
}
