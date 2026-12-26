/**
 * Files in and out on a message. Reply files render as
 * download chips under the answer (and on reload), a user's sandbox-only
 * uploads as chips on the user bubble, and only raster images are ever
 * previewed. Real components; the only seams are the file actions (fetch/save)
 * and the object-URL API.
 */
import type { FileActions, Turn } from "@collhive/chat-core";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

const svg = { id: "f-svg", filename: "plan.svg", media_type: "image/svg+xml", byte_size: 12288 };
const png = { id: "f-png", filename: "chart.png", media_type: "image/png", byte_size: 2048 };

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t1",
    userText: "draw it",
    traceEvents: [],
    responseText: "Here you go",
    errorDetail: null,
    status: "done",
    persona: null,
    consentState: null,
    credentialState: null,
    ...over,
  };
}

function actions(over: Partial<FileActions> = {}): FileActions {
  return {
    download: vi.fn().mockResolvedValue(undefined),
    preview: vi.fn().mockResolvedValue(null),
    ...over,
  };
}

function renderBubble(t: Turn, fileActions?: FileActions) {
  return render(
    <MessageBubble
      turn={t}
      detailedView={false}
      appDisplayName="Acme"
      popupCount={0}
      onInlineConnect={vi.fn()}
      fileActions={fileActions}
    />
  );
}

let createObjectURL: ReturnType<typeof vi.fn>;
let revokeObjectURL: ReturnType<typeof vi.fn>;
beforeEach(() => {
  createObjectURL = vi.fn(() => "blob:thumb");
  revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", { createObjectURL, revokeObjectURL });
});
afterEach(() => vi.unstubAllGlobals());

describe("reply file chips", () => {
  it("shows each file as a button named with its filename and size", () => {
    renderBubble(turn({ files: [svg] }), actions());
    const chip = screen.getByRole("button", { name: "Download plan.svg, 12 KB" });
    expect(chip).toHaveTextContent("plan.svg");
    expect(chip).toHaveTextContent("12 KB");
  });

  it("shows a file the built-in download_file tool delivered as a card, and saves it on click only", async () => {
    // A built-in tool's file arrives as an ordinary reply file
    // (`response.files`), so it is the same persistent card — never an
    // automatic download.
    const csv = { id: "f-csv", filename: "report.csv", media_type: "text/csv", byte_size: 8 };
    const a = actions();
    renderBubble(turn({ files: [csv] }), a);
    const card = screen.getByRole("button", { name: "Download report.csv, 8 B" });
    expect(card).toHaveTextContent("report.csv");
    expect(card).toHaveTextContent("Download");
    expect(a.download).not.toHaveBeenCalled();
    expect(a.preview).not.toHaveBeenCalled(); // not a raster: nothing is fetched to show it
    await userEvent.click(card);
    expect(a.download).toHaveBeenCalledWith(csv);
  });

  it("downloads through the platform actions when clicked", async () => {
    const a = actions();
    renderBubble(turn({ files: [svg] }), a);
    await userEvent.click(screen.getByRole("button", { name: "Download plan.svg, 12 KB" }));
    expect(a.download).toHaveBeenCalledWith(svg);
  });

  it("says so when the download fails", async () => {
    const a = actions({ download: vi.fn().mockRejectedValue(new Error("nope")) });
    renderBubble(turn({ files: [svg] }), a);
    await userEvent.click(screen.getByRole("button", { name: "Download plan.svg, 12 KB" }));
    await waitFor(() => expect(screen.getByText("Download failed: plan.svg")).toBeInTheDocument());
  });

  it("never previews an SVG: no fetch for a preview, no object URL, no image", async () => {
    const a = actions();
    renderBubble(turn({ files: [svg] }), a);
    await Promise.resolve();
    expect(a.preview).not.toHaveBeenCalled();
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("previews a raster image as a thumbnail with its filename as alt text", async () => {
    const a = actions({
      preview: vi.fn().mockResolvedValue(new Blob(["p"], { type: "image/png" })),
    });
    renderBubble(turn({ files: [png] }), a);
    const img = await screen.findByRole("img", { name: "chart.png" });
    expect(img).toHaveAttribute("src", "blob:thumb");
    expect(a.preview).toHaveBeenCalledWith({ id: "f-png", byte_size: 2048 });
  });

  it("builds no object URL when the server's type for a claimed raster file is not raster", async () => {
    const a = actions({ preview: vi.fn().mockResolvedValue(null) });
    renderBubble(turn({ files: [png] }), a);
    await waitFor(() => expect(a.preview).toHaveBeenCalled());
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("revokes the thumbnail's object URL on unmount", async () => {
    const a = actions({ preview: vi.fn().mockResolvedValue(new Blob(["p"])) });
    const { unmount } = renderBubble(turn({ files: [png] }), a);
    await screen.findByRole("img", { name: "chart.png" });
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:thumb");
  });

  it("a reloaded message shows its files the same way", () => {
    renderBubble(turn({ id: "history-2", files: [svg, png] }), actions());
    expect(screen.getAllByRole("button", { name: /^Download / })).toHaveLength(2);
  });
});

describe("a user's sandbox-only uploads", () => {
  it("show as download chips on the user bubble, even with no text", () => {
    renderBubble(
      turn({
        userText: "",
        responseText: "ok",
        userFiles: [
          { id: "u1", filename: "plan.dxf", media_type: "application/dxf", byte_size: 900 },
        ],
      }),
      actions()
    );
    expect(screen.getByRole("button", { name: "Download plan.dxf, 900 B" })).toBeInTheDocument();
  });
});

describe("a user's image just sent", () => {
  it("renders from the file itself through an object URL, revoked on unmount", () => {
    const { unmount } = renderBubble(
      turn({
        userAttachments: [
          {
            blob: new Blob(["x"], { type: "image/png" }),
            media_type: "image/png",
            filename: "me.png",
          },
        ],
      })
    );
    expect(screen.getByRole("img", { name: "me.png" })).toHaveAttribute("src", "blob:thumb");
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:thumb");
  });
});

describe("the kept last frame of a live view", () => {
  it("is an ordinary image card under the answer, previewed like any raster file", async () => {
    const kept = {
      id: "f-live",
      filename: "live-view-browse.jpg",
      media_type: "image/jpeg",
      byte_size: 40960,
    };
    const preview = vi.fn().mockResolvedValue(new Blob(["x"], { type: "image/jpeg" }));
    renderBubble(turn({ files: [kept] }), actions({ preview }));
    expect(screen.getByRole("button", { name: /Download live-view-browse\.jpg/ })).toBeTruthy();
    await waitFor(() =>
      expect(preview).toHaveBeenCalledWith(expect.objectContaining({ id: "f-live" }))
    );
    await waitFor(() => expect(screen.getByRole("img")).toBeTruthy());
  });
});
