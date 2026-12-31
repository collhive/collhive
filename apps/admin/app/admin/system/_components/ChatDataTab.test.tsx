/**
 * Sociable tests for ChatDataTab.
 *
 * The cluster under test: ChatDataTab (pure presentational — no external seams).
 * No mocks needed: renders entirely from props, callbacks asserted via vi.fn().
 *
 * Behaviour verified:
 *   1. The tool-error-policy select renders all three options with their labels.
 *   2. It defaults to "retry_read_only" when systemDraft.tool_error_policy is unset.
 *   3. Selecting a new option calls onSystemDraftChange with the typed patch (not
 *      onDraftChange — this field lives on system_config, not tenant_config).
 *   4. Help text switches per selected value (terminate / retry_read_only / retry_all).
 *   5. The retry_all help text explicitly warns about re-applying a side effect.
 *   6. The unclassified-skills note is always visible, regardless of selection.
 *   7. Existing tenant_config fields (Detailed View Mode, retention) still round-trip
 *      through onDraftChange, unaffected by the new system_config field.
 *   8. The save-error message renders when present (the
 *      tab no longer owns its own Save button; that moved to the page-
 *      level StickySaveBar).
 */

import type { SystemConfigPatch, TenantConfigPatch } from "@collhive/types";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ChatDataTab } from "./ChatDataTab";

interface RenderProps {
  draft?: TenantConfigPatch;
  systemDraft?: SystemConfigPatch;
  saveError?: string | null;
  onDraftChange?: (patch: Partial<TenantConfigPatch>) => void;
  onSystemDraftChange?: (patch: Partial<SystemConfigPatch>) => void;
}

function renderTab({
  draft = {},
  systemDraft = {},
  saveError = null,
  onDraftChange = vi.fn(),
  onSystemDraftChange = vi.fn(),
}: RenderProps = {}) {
  return render(
    <ChatDataTab
      draft={draft}
      systemDraft={systemDraft}
      saveError={saveError}
      onDraftChange={onDraftChange}
      onSystemDraftChange={onSystemDraftChange}
    />
  );
}

describe("ChatDataTab — tool error policy select", () => {
  it("renders all three options with their labels", () => {
    renderTab();
    expect(screen.getByRole("option", { name: "Stop the turn" })).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Let the assistant retry read-only tools" })
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Let the assistant retry any tool" })
    ).toBeInTheDocument();
  });

  it("defaults to retry_read_only when systemDraft.tool_error_policy is unset", () => {
    renderTab({ systemDraft: {} });
    const select = screen.getByLabelText("When a tool call fails") as HTMLSelectElement;
    expect(select.value).toBe("retry_read_only");
  });

  it("reflects an explicit tool_error_policy value", () => {
    renderTab({ systemDraft: { tool_error_policy: "terminate" } });
    const select = screen.getByLabelText("When a tool call fails") as HTMLSelectElement;
    expect(select.value).toBe("terminate");
  });

  it("calls onSystemDraftChange (not onDraftChange) with the new value on selection", () => {
    const onSystemDraftChange = vi.fn();
    const onDraftChange = vi.fn();
    renderTab({ onSystemDraftChange, onDraftChange });

    fireEvent.change(screen.getByLabelText("When a tool call fails"), {
      target: { value: "retry_all" },
    });

    expect(onSystemDraftChange).toHaveBeenCalledWith({ tool_error_policy: "retry_all" });
    expect(onDraftChange).not.toHaveBeenCalled();
  });
});

describe("ChatDataTab — tool error policy help text", () => {
  it("shows the 'stop the turn' explanation for terminate", () => {
    renderTab({ systemDraft: { tool_error_policy: "terminate" } });
    expect(screen.getByText(/ends the turn immediately/i)).toBeInTheDocument();
  });

  it("shows the read-only-recovery explanation for retry_read_only", () => {
    renderTab({ systemDraft: { tool_error_policy: "retry_read_only" } });
    expect(screen.getByText(/recover from a bad argument/i)).toBeInTheDocument();
  });

  it("shows the re-applied-side-effect warning for retry_all", () => {
    renderTab({ systemDraft: { tool_error_policy: "retry_all" } });
    expect(screen.getByText(/may re-apply a side effect that already/i)).toBeInTheDocument();
  });

  it("always shows the unclassified-skills note, regardless of selection", () => {
    renderTab({ systemDraft: { tool_error_policy: "retry_all" } });
    expect(screen.getByText(/unclassified skills.*are treated as mutating/i)).toBeInTheDocument();

    renderTab({ systemDraft: { tool_error_policy: "terminate" } });
    expect(
      screen.getAllByText(/unclassified skills.*are treated as mutating/i).length
    ).toBeGreaterThan(0);
  });
});

describe("ChatDataTab — existing tenant_config fields unaffected", () => {
  it("still fires onDraftChange for Detailed View Mode", () => {
    const onDraftChange = vi.fn();
    renderTab({ onDraftChange });
    fireEvent.change(screen.getByLabelText("Detailed View Mode"), {
      target: { value: "locked_on" },
    });
    expect(onDraftChange).toHaveBeenCalledWith({ detailed_view_mode: "locked_on" });
  });

  it("still fires onDraftChange for conversation retention", () => {
    const onDraftChange = vi.fn();
    renderTab({ onDraftChange });
    fireEvent.change(screen.getByLabelText("Retain conversations for"), {
      target: { value: "90" },
    });
    expect(onDraftChange).toHaveBeenCalledWith({ conversation_retention_days: 90 });
  });
});

describe("ChatDataTab — save error display", () => {
  it("shows the save error message when present", () => {
    renderTab({ saveError: "Something went wrong" });
    expect(screen.getByText("Something went wrong")).toBeInTheDocument();
  });

  it("shows nothing when there is no save error", () => {
    renderTab();
    expect(screen.queryByText("Something went wrong")).toBeNull();
  });
});

describe("ChatDataTab — Ask before a tool runs", () => {
  it("renders the three options and defaults to Write tools", () => {
    renderTab();
    const select = screen.getByLabelText("Ask before a tool runs") as HTMLSelectElement;
    expect(select.value).toBe("write_tools");
    expect(screen.getByRole("option", { name: "Write tools" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Destructive tools only" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Never" })).toBeInTheDocument();
  });

  it("shows the stored value and says what the setting does", () => {
    renderTab({ systemDraft: { ask_before_tool: "never" } });
    expect((screen.getByLabelText("Ask before a tool runs") as HTMLSelectElement).value).toBe(
      "never"
    );
    expect(
      screen.getByText(/Applies to every tool left on Default\. Write tools asks before anything/)
    ).toBeInTheDocument();
  });

  it("patches only ask_before_tool through onSystemDraftChange", () => {
    const onSystemDraftChange = vi.fn();
    const onDraftChange = vi.fn();
    renderTab({ onSystemDraftChange, onDraftChange });
    fireEvent.change(screen.getByLabelText("Ask before a tool runs"), {
      target: { value: "destructive_only" },
    });
    expect(onSystemDraftChange).toHaveBeenCalledWith({ ask_before_tool: "destructive_only" });
    expect(onDraftChange).not.toHaveBeenCalled();
  });
});

describe("ChatDataTab — Allow automations to write", () => {
  it("is on by default and reads a stored off", () => {
    const { unmount } = renderTab();
    expect(screen.getByRole("switch", { name: "Allow automations to write" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    unmount();
    renderTab({ systemDraft: { automations_allow_writes: false } });
    expect(screen.getByRole("switch", { name: "Allow automations to write" })).toHaveAttribute(
      "aria-checked",
      "false"
    );
  });

  it("patches only automations_allow_writes through onSystemDraftChange", () => {
    const onSystemDraftChange = vi.fn();
    const onDraftChange = vi.fn();
    renderTab({ onSystemDraftChange, onDraftChange });
    fireEvent.click(screen.getByRole("switch", { name: "Allow automations to write" }));
    expect(onSystemDraftChange).toHaveBeenCalledWith({ automations_allow_writes: false });
    expect(onDraftChange).not.toHaveBeenCalled();
  });
});

describe("ChatDataTab — Phone and desktop notifications", () => {
  it("is on by default and reads a stored off", () => {
    const { unmount } = renderTab();
    expect(screen.getByRole("switch", { name: "Phone and desktop notifications" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    unmount();
    renderTab({ systemDraft: { push_notifications_enabled: false } });
    expect(screen.getByRole("switch", { name: "Phone and desktop notifications" })).toHaveAttribute(
      "aria-checked",
      "false"
    );
  });

  it("patches only push_notifications_enabled through onSystemDraftChange", () => {
    const onSystemDraftChange = vi.fn();
    const onDraftChange = vi.fn();
    renderTab({ onSystemDraftChange, onDraftChange });
    fireEvent.click(screen.getByRole("switch", { name: "Phone and desktop notifications" }));
    expect(onSystemDraftChange).toHaveBeenCalledWith({ push_notifications_enabled: false });
    expect(onDraftChange).not.toHaveBeenCalled();
  });
});
