"use client";

import type { EnvironmentBuildFile } from "@collhive/types";
import { downloadSizeLabel, fileNameOf } from "@/lib/environmentFiles";
import { SubHeading } from "./SubHeading";

/**
 * The pinned build-time files of a build, frozen with its definition: each file's
 * name, the bytes it downloaded (once the build succeeded) and its path in the image. Renders
 * nothing for a build without files.
 */
export function EnvironmentBuildFiles({
  files,
}: {
  files: EnvironmentBuildFile[] | null | undefined;
}) {
  if (!files || files.length === 0) return null;
  return (
    <section className="flex flex-col gap-1" data-testid="environment-build-files">
      <SubHeading>Files ({files.length})</SubHeading>
      <ul
        className="flex flex-col gap-0.5 text-xs"
        style={{ color: "var(--color-text-secondary)" }}
      >
        {files.map((f) => (
          <li key={f.path} className="flex flex-wrap gap-x-3">
            <span>{fileNameOf(f.url)}</span>
            {f.size != null && <span>{downloadSizeLabel(f.size)}</span>}
            <span className="font-mono">{f.path}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
