/**
 * FileChip — a file of the Admin Assistant's conversation: its name and size,
 * and what the admin can do with it. Pure component, no seams.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { FileChip } from "./FileChip";

describe("FileChip", () => {
  it("shows the name and a readable size", () => {
    render(<FileChip name="smb.zip" size={2048} />);
    expect(screen.getByText("smb.zip")).toBeTruthy();
    expect(screen.getByText("2.0 KB")).toBeTruthy();
  });

  it("downloads when its name is pressed, if it can", () => {
    const onDownload = vi.fn();
    render(<FileChip name="smb.zip" size={10} onDownload={onDownload} />);
    fireEvent.click(screen.getByRole("button", { name: "Download smb.zip" }));
    expect(onDownload).toHaveBeenCalledTimes(1);
  });

  it("is plain text when there is nothing to do with it", () => {
    render(<FileChip name="smb.zip" size={10} />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("removes itself from the composer", () => {
    const onRemove = vi.fn();
    render(<FileChip name="smb.zip" size={10} onRemove={onRemove} />);
    fireEvent.click(screen.getByRole("button", { name: "Remove smb.zip" }));
    expect(onRemove).toHaveBeenCalledTimes(1);
  });

  it("says when it is uploading, failed, or past its retention - and cannot be downloaded then", () => {
    const onDownload = vi.fn();
    const { rerender } = render(<FileChip name="a.zip" size={10} state="uploading" />);
    expect(screen.getByText("Uploading…")).toBeTruthy();
    rerender(<FileChip name="a.zip" size={10} state="error" detail="Too big" />);
    expect(screen.getByRole("alert").textContent).toContain("Too big");
    rerender(<FileChip name="a.zip" size={10} state="expired" onDownload={onDownload} />);
    expect(screen.getByText("Expired")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Download a.zip" })).toBeNull();
  });
});
