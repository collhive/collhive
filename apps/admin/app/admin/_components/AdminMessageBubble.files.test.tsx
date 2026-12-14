/**
 * AdminMessageBubble with files: chips for what the admin attached on their
 * message, and download chips under the answer for what a tool produced. The chat-ui bubble is
 * real; only the download callback is a seam.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { AdminTurn } from "../_lib/adminTurn";
import { AdminMessageBubble } from "./AdminMessageBubble";

const turn = (over: Partial<AdminTurn> = {}): AdminTurn => ({
  id: "t1",
  userText: "import this",
  responseText: "Done.",
  status: "done",
  traceEvents: [],
  ...over,
});

const chip = (over = {}) => ({
  id: "f1",
  token: "<attachment:1>",
  name: "smb.zip",
  size: 2048,
  contentType: "application/zip",
  ...over,
});

describe("AdminMessageBubble — files", () => {
  it("lists the files the admin attached, and those a tool produced, as chips", () => {
    render(
      <AdminMessageBubble
        turn={turn({
          userFiles: [chip()],
          files: [chip({ id: "f2", name: "shares-1.0.0.zip", size: 900 })],
        })}
        detailedView={false}
      />
    );
    expect(screen.getByText("smb.zip")).toBeTruthy();
    expect(screen.getByText("shares-1.0.0.zip")).toBeTruthy();
  });

  it("downloads a produced file through the callback", () => {
    const onDownloadFile = vi.fn();
    render(
      <AdminMessageBubble
        turn={turn({ files: [chip({ id: "f2", name: "shares-1.0.0.zip" })] })}
        detailedView={false}
        onDownloadFile={onDownloadFile}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Download shares-1.0.0.zip" }));
    expect(onDownloadFile).toHaveBeenCalledWith(expect.objectContaining({ id: "f2" }));
  });

  it("marks an expired file and offers no download for it", () => {
    render(
      <AdminMessageBubble
        turn={turn({ files: [chip({ expired: true })] })}
        detailedView={false}
        onDownloadFile={vi.fn()}
      />
    );
    expect(screen.getByText("Expired")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Download/ })).toBeNull();
  });

  it("renders nothing extra for a turn without files", () => {
    const { container } = render(<AdminMessageBubble turn={turn()} detailedView={false} />);
    expect(container.querySelector('[aria-label="Attached files"]')).toBeNull();
    expect(container.querySelector('[aria-label="Files from the assistant"]')).toBeNull();
  });
});
