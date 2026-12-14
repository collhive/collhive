/**
 * The "Files" card: the helper, the empty state, adding rows, the fields of a row
 * (address, SHA-256, path, unpack with its leading-folder choice), the messages under them and
 * the server's own refusal text, and the build's "Files (N)".
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { newFile } from "@/lib/environmentFiles";
import {
  EMPTY_ENVIRONMENT_DRAFT,
  type EnvironmentDraft,
  type EnvironmentErrors,
  validateEnvironmentDraft,
} from "@/lib/executionEnvironments";
import { EnvironmentBuildFiles } from "./EnvironmentBuildFiles";
import { EnvironmentFilesCard } from "./EnvironmentFilesCard";

let last: EnvironmentDraft = EMPTY_ENVIRONMENT_DRAFT();

function Harness({
  initial,
  errors,
}: {
  initial?: Partial<EnvironmentDraft>;
  errors?: EnvironmentErrors;
}) {
  const [draft, setDraft] = useState({ ...EMPTY_ENVIRONMENT_DRAFT(), ...initial });
  last = draft;
  return (
    <EnvironmentFilesCard
      draft={draft}
      errors={errors ?? validateEnvironmentDraft(draft)}
      onChange={(patch) => setDraft((d) => ({ ...d, ...patch }))}
    />
  );
}

describe("EnvironmentFilesCard", () => {
  it("says what files are and starts empty", () => {
    render(<Harness errors={{}} />);
    expect(screen.getByText(/pinned by its SHA-256/)).toBeInTheDocument();
    expect(
      screen.getByText(/Nothing from these files runs while the image is built/)
    ).toBeInTheDocument();
    expect(screen.getByText("No files.")).toBeInTheDocument();
  });

  it("adds a file row with its four inputs and checks it as the admin types", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.click(screen.getByRole("button", { name: "Add file" }));
    const url = screen.getByLabelText("File 1 URL");
    await user.type(url, "http://x.example/a");
    expect(screen.getByText("Only https:// addresses.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("File 1 SHA-256"), "abc");
    expect(screen.getByText("A SHA-256 is 64 hex characters.")).toBeInTheDocument();
    const path = screen.getByLabelText("File 1 path in the image");
    expect(path).toHaveAttribute("placeholder", "/opt/<name>");
    await user.type(path, "/etc/x");
    expect(
      screen.getByText("Put files under /opt/ or /usr/local/share/ (not /opt/collhive/).")
    ).toBeInTheDocument();
    expect(last.files).toHaveLength(1);
    expect(last.files[0].url).toBe("http://x.example/a");
  });

  it("hints at how to get a hash until it has a problem to report", () => {
    render(<Harness initial={{ files: [newFile()] }} errors={{}} />);
    expect(screen.getByText("`sha256sum <file>` prints it")).toBeInTheDocument();
  });

  it("offers the leading-folder choice only while unpacking", async () => {
    const user = userEvent.setup();
    render(
      <Harness
        initial={{
          files: [
            newFile({ url: "https://e.com/r.tar.xz", sha256: "a".repeat(64), path: "/opt/b" }),
          ],
        }}
      />
    );
    expect(screen.queryByLabelText("File 1 leading folders to drop")).toBeNull();
    await user.click(
      screen.getByRole("checkbox", { name: "Unpack (zip or tar archive) into this folder" })
    );
    await user.selectOptions(screen.getByLabelText("File 1 leading folders to drop"), "1");
    expect(last.files[0]).toMatchObject({ unpack: true, stripComponents: 1 });
    await user.click(
      screen.getByRole("checkbox", { name: "Unpack (zip or tar archive) into this folder" })
    );
    expect(last.files[0]).toMatchObject({ unpack: false, stripComponents: 0 });
  });

  it("shows the server's refusal under the row's own input and a duplicate path", () => {
    const files = [
      newFile({ url: "https://e.com/a.bin", sha256: "a".repeat(64), path: "/opt/a" }),
      newFile({ url: "https://e.com/b.bin", sha256: "b".repeat(64), path: "/opt/a" }),
    ];
    render(<Harness initial={{ files }} errors={{ "files[0].sha256": "The server says no." }} />);
    expect(screen.getByText("The server says no.")).toBeInTheDocument();
  });

  it("reports a duplicate path from the client check", () => {
    const files = [
      newFile({ url: "https://e.com/a.bin", sha256: "a".repeat(64), path: "/opt/a" }),
      newFile({ url: "https://e.com/b.bin", sha256: "b".repeat(64), path: "/opt/a" }),
    ];
    render(<Harness initial={{ files }} />);
    expect(screen.getByText("Another file uses this path.")).toBeInTheDocument();
  });
});

describe("EnvironmentBuildFiles", () => {
  it("lists each file's name, size and path under Files (N)", () => {
    render(
      <EnvironmentBuildFiles
        files={[
          {
            url: "https://download.blender.org/release/blender-5.2.3.tar.xz",
            sha256: "a".repeat(64),
            path: "/opt/blender",
            unpack: true,
            strip_components: 1,
            size: 345_000_000,
          },
          {
            url: "https://e.com/Inter.ttf",
            sha256: "b".repeat(64),
            path: "/usr/local/share/f/Inter.ttf",
            unpack: false,
            strip_components: 0,
            size: null,
          },
        ]}
      />
    );
    expect(screen.getByText("Files (2)")).toBeInTheDocument();
    expect(screen.getByText("blender-5.2.3.tar.xz")).toBeInTheDocument();
    expect(screen.getByText("329 MiB")).toBeInTheDocument();
    expect(screen.getByText("/opt/blender")).toBeInTheDocument();
    expect(screen.getByText("Inter.ttf")).toBeInTheDocument();
  });

  it("renders nothing for a build without files", () => {
    const { container } = render(<EnvironmentBuildFiles files={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
