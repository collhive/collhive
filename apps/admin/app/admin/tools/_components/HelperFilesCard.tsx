"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { HelperFileSummary, HelperFilesResponse } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { formatBytes } from "@/lib/runningSandboxes";
import { CheckboxField } from "../environments/_components/CheckboxField";
import { ServiceCodeEditor } from "../services/_components/ServiceCodeEditor";

const muted = { color: "var(--color-text-muted)" } as const;

/** What a saved change does, per kind: shown under the title and after a save. */
const EFFECT = {
  workspace:
    "Saving a change queues an image build: the files are placed read-only under the folder below.",
  service:
    "Saving a change writes a new unpublished version: build it, then publish it. The files sit beside the code, read-only, so it can import them.",
} as const;

interface Editing {
  /** The path the file has now (null: a new file). */
  original: string | null;
  path: string;
  content: string;
  executable: boolean;
}

/**
 * The "Helper files" card of a workspace or a service draft: the text files its tools or code use
 * (a script a workspace tool runs, a module a service imports). A list with path, size and the
 * executable flag; add, edit (content, path, executable), and delete. The limits and the
 * folder they are placed in come from the API; a refused file shows the server's own sentence
 * (the file and the rule) inline. A workspace edit needs a rebuild and a service edit a build and
 * publish; `onChanged` lets the page re-read the record (its status follows).
 */
export function HelperFilesCard({
  kind,
  id,
  reloadSignal = 0,
  onChanged,
}: {
  kind: "workspace" | "service";
  id: string;
  /** Bump to refetch the list (the assistant changed a file). */
  reloadSignal?: number;
  onChanged?: () => void;
}) {
  const client = useClient();
  const [listing, setListing] = useState<HelperFilesResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Editing | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState<HelperFileSummary | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setListing(
        kind === "workspace"
          ? await client.admin.listEnvironmentHelperFiles(id)
          : await client.admin.listServiceHelperFiles(id)
      );
      setLoadError(null);
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load the helper files"));
    }
  }, [client, kind, id]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: reloadSignal re-runs the load on purpose.
  useEffect(() => {
    load();
  }, [load, reloadSignal]);

  const edit = async (file: HelperFileSummary) => {
    setError(null);
    setNote(null);
    try {
      const read =
        kind === "workspace"
          ? await client.admin.readEnvironmentHelperFile(id, file.path)
          : await client.admin.readServiceHelperFile(id, file.path);
      setEditing({
        original: read.path,
        path: read.path,
        content: read.content,
        executable: read.executable,
      });
    } catch (e) {
      setError(apiErrorText(e, "Failed to read the file"));
    }
  };

  const save = async () => {
    if (!editing) return;
    setBusy(true);
    setError(null);
    const target = editing.original ?? editing.path;
    const body = {
      content: editing.content,
      executable: editing.executable,
      rename_to:
        editing.original !== null && editing.path !== editing.original ? editing.path : null,
    };
    try {
      // Adding a file is a create: a file at that path already (any case) is a conflict shown
      // inline, never a silent replace. Editing replaces (and renames) the file being edited.
      const created = { content: body.content, executable: body.executable, path: target };
      const next =
        editing.original === null
          ? kind === "workspace"
            ? await client.admin.createEnvironmentHelperFile(id, created)
            : await client.admin.createServiceHelperFile(id, created)
          : kind === "workspace"
            ? await client.admin.writeEnvironmentHelperFile(id, target, body)
            : await client.admin.writeServiceHelperFile(id, target, body);
      setListing(next);
      setEditing(null);
      setNote(EFFECT[kind]);
      onChanged?.();
    } catch (e) {
      setError(apiErrorText(e, "Failed to save the file"));
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    if (!deleting) return;
    setBusy(true);
    setError(null);
    try {
      const next =
        kind === "workspace"
          ? await client.admin.deleteEnvironmentHelperFile(id, deleting.path)
          : await client.admin.deleteServiceHelperFile(id, deleting.path);
      setListing(next);
      setDeleting(null);
      setNote(EFFECT[kind]);
      onChanged?.();
    } catch (e) {
      setError(apiErrorText(e, "Failed to delete the file"));
      setDeleting(null);
    } finally {
      setBusy(false);
    }
  };

  const files = listing?.files ?? [];
  const full = listing !== null && files.length >= (listing.max_files ?? 32);

  return (
    <Card
      header={{
        title: "Helper files",
        action: (
          <Btn
            size="sm"
            variant="secondary"
            disabled={!listing || full || editing !== null}
            onClick={() => {
              setError(null);
              setNote(null);
              setEditing({ original: null, path: "", content: "", executable: false });
            }}
          >
            Add file
          </Btn>
        ),
      }}
    >
      <div className="flex flex-col gap-3" data-agent-id="helper-files">
        <p className="text-xs" style={muted}>
          Text files {kind === "workspace" ? "a tool of this workspace runs" : "this code imports"}.{" "}
          {EFFECT[kind]}
          {listing && (
            <>
              {" "}
              Placed at <span className="font-mono">{listing.placed_at}</span>. At most{" "}
              {listing.max_files} files, {formatBytes(listing.max_file_bytes ?? 0)} each,{" "}
              {formatBytes(listing.max_total_bytes ?? 0)} in all.
            </>
          )}
        </p>
        {loadError && (
          <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
            {loadError}
          </p>
        )}
        {error && (
          <p
            role="alert"
            data-testid="helper-files-error"
            className="text-xs"
            style={{ color: "var(--color-error)" }}
          >
            {error}
          </p>
        )}
        {note && !error && (
          <p role="status" className="text-xs" style={muted}>
            {note}
          </p>
        )}
        {listing && files.length === 0 && !editing && (
          <p className="text-sm" style={muted}>
            No helper files.
          </p>
        )}
        {listing && files.length > 0 && (
          <table className="w-full text-sm" aria-label="Helper files">
            <thead>
              <tr className="text-left text-xs" style={muted}>
                <th className="py-1 font-normal">Path</th>
                <th className="py-1 font-normal">Size</th>
                <th className="py-1 font-normal">Executable</th>
                <th className="py-1" />
              </tr>
            </thead>
            <tbody>
              {files.map((f) => (
                <tr key={f.path}>
                  <td className="py-1 font-mono text-xs">{f.path}</td>
                  <td className="py-1 text-xs">{formatBytes(f.size)}</td>
                  <td className="py-1 text-xs">{f.executable ? "yes" : "no"}</td>
                  <td className="flex justify-end gap-2 py-1">
                    <Btn size="sm" variant="ghost" onClick={() => edit(f)} disabled={busy}>
                      Edit
                    </Btn>
                    <Btn
                      size="sm"
                      variant="ghost"
                      onClick={() => setDeleting(f)}
                      disabled={busy}
                      aria-label={`Delete ${f.path}`}
                    >
                      Delete
                    </Btn>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {editing && (
          <div className="flex flex-col gap-3" data-testid="helper-file-editor">
            <Input
              id="helper-file-path"
              label="Path"
              value={editing.path}
              placeholder="tools/convert.py"
              helper="Relative, '/'-separated, at most 4 segments of letters, digits, '.', '_' and '-'."
              onChange={(e) => setEditing({ ...editing, path: e.target.value })}
            />
            <CheckboxField
              id="helper-file-executable"
              label="Executable"
              checked={editing.executable}
              onChange={(executable) => setEditing({ ...editing, executable })}
            />
            <ServiceCodeEditor
              id="helper-file-content"
              label="Content"
              value={editing.content}
              rows={16}
              onChange={(content) => setEditing({ ...editing, content })}
            />
            <div className="flex gap-2">
              <Btn size="sm" variant="primary" onClick={save} disabled={busy || !editing.path}>
                {busy ? "Saving…" : "Save file"}
              </Btn>
              <Btn size="sm" variant="ghost" onClick={() => setEditing(null)} disabled={busy}>
                Cancel
              </Btn>
            </div>
          </div>
        )}
      </div>
      {deleting && (
        <ConfirmModal
          title="Delete helper file"
          description={
            <span className="block">
              Delete{" "}
              <strong className="font-mono" style={{ color: "var(--color-text-primary)" }}>
                {deleting.path}
              </strong>
              ? {EFFECT[kind]}
            </span>
          }
          onCancel={() => setDeleting(null)}
          onConfirm={remove}
          confirmLabel="Delete"
          busyLabel="Deleting…"
          busy={busy}
          variant="danger"
          maxWidth={420}
          showCloseButton
        />
      )}
    </Card>
  );
}
