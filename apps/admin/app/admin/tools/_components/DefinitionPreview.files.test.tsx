/** A definition's pinned build-time files in the preview. */
import type { DefinitionPreviewResponse } from "@collhive/types";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DefinitionPreview } from "./DefinitionPreview";

function preview(files: unknown[]): DefinitionPreviewResponse {
  return {
    kind: "workspace",
    id: "blender",
    name: "Blender",
    version: "1.1.0",
    description: "",
    compatible: true,
    incompatible: null,
    files: [],
    source: null,
    entry: null,
    needs: {
      pip_packages: [],
      npm_packages: [],
      packages: [],
      allow_install_scripts: false,
      network_allowlist: [],
      secrets: [],
      tools: [],
      internet_access: false,
      files,
    },
  } as unknown as DefinitionPreviewResponse;
}

describe("DefinitionPreview downloads", () => {
  it("lists each file as name, host and path", () => {
    render(
      <DefinitionPreview
        preview={preview([
          {
            url: "https://download.blender.org/release/Blender5.2/blender-5.2.3-linux-x64.tar.xz",
            sha256: "a".repeat(64),
            path: "/opt/blender",
            unpack: true,
            strip_components: 1,
          },
          {
            url: `https://extensions.blender.org/download/sha256:${"b".repeat(64)}/add-on-looptools-v4.7.7.zip`,
            sha256: "b".repeat(64),
            path: "/opt/blender/5.2/extensions/system/looptools",
            unpack: true,
            strip_components: 0,
          },
        ])}
      />
    );
    const box = screen.getByTestId("definition-downloads");
    expect(within(box).getByText(/Downloads 2 files when the image is built/)).toBeInTheDocument();
    expect(
      within(box).getByText("blender-5.2.3-linux-x64.tar.xz · download.blender.org · /opt/blender")
    ).toBeInTheDocument();
    expect(
      within(box).getByText(
        "add-on-looptools-v4.7.7.zip · extensions.blender.org · /opt/blender/5.2/extensions/system/looptools"
      )
    ).toBeInTheDocument();
  });

  it("says nothing for a definition without files", () => {
    render(<DefinitionPreview preview={preview([])} />);
    expect(screen.queryByTestId("definition-downloads")).toBeNull();
  });
});
