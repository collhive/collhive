"use client";

import { Card } from "@/app/admin/_components/Card";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import { ENVIRONMENT_MAX_FILES, type FileDraft, newFile } from "@/lib/environmentFiles";
import {
  type EnvironmentDraft,
  type EnvironmentErrors,
  listErrorId,
} from "@/lib/executionEnvironments";
import { EnvironmentFileRow } from "./EnvironmentFileRow";

/**
 * The "Files" card: files the image build downloads, each pinned by its SHA-256.
 * A mismatch fails the build, and nothing from these files runs while the image is built. The
 * order matters: a later file may be unpacked inside an earlier archive's folder.
 */
export function EnvironmentFilesCard({
  draft,
  errors,
  onChange,
}: {
  draft: EnvironmentDraft;
  errors: EnvironmentErrors;
  onChange: (patch: Partial<EnvironmentDraft>) => void;
}) {
  return (
    <Card header={{ title: "Files" }}>
      <div className="flex flex-col gap-2" data-agent-id="environment-files">
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Files downloaded when the image is built, each pinned by its SHA-256. A download that
          doesn't match fails the build. Nothing from these files runs while the image is built.
          They are applied in this order, so a later file may be unpacked inside an earlier one's
          folder. Saving a change rebuilds the image. At most {ENVIRONMENT_MAX_FILES}.
        </p>
        {errors.files && (
          <p
            id={listErrorId("files")}
            role="alert"
            className="text-xs"
            style={{ color: "var(--color-error)" }}
          >
            {errors.files}
          </p>
        )}
        <OrderedListEditor<FileDraft>
          aria-label="Files"
          items={draft.files}
          onChange={(files) => onChange({ files })}
          getKey={(f) => f.key}
          itemLabel={(_f, j) => `File ${j + 1}`}
          createItem={() => newFile()}
          addLabel="Add file"
          emptyMessage="No files."
          renderItem={(f, j) => (
            <EnvironmentFileRow
              file={f}
              index={j}
              errors={errors}
              onChange={(patch) =>
                onChange({
                  files: draft.files.map((g) => (g.key === f.key ? { ...g, ...patch } : g)),
                })
              }
            />
          )}
        />
      </div>
    </Card>
  );
}
