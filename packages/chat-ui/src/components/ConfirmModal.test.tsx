/**
 * Tests for the shared accessible ConfirmModal primitive.
 *
 * Covers exactly the four things that require proof: Escape closes,
 * focus trap wraps Tab/Shift+Tab, focus restore returns to the opener on
 * unmount, and the busy state disables both buttons and suppresses
 * Escape/backdrop-close.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import ConfirmModal from "./ConfirmModal";

/** Renders a real opener button + a togglable ConfirmModal, mirroring how every real caller uses it. */
function Harness({ onConfirm, onCancel }: { onConfirm?: () => void; onCancel?: () => void }) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button type="button" onClick={() => setOpen(true)}>
        Open
      </button>
      {open && (
        <ConfirmModal
          title="Delete this thing?"
          description="This can't be undone."
          onCancel={() => {
            onCancel?.();
            setOpen(false);
          }}
          onConfirm={() => {
            onConfirm?.();
            setOpen(false);
          }}
        />
      )}
    </div>
  );
}

describe("ConfirmModal", () => {
  it("renders with role=dialog, aria-modal, and aria-labelledby/aria-describedby wired to real elements", () => {
    render(
      <ConfirmModal
        title="Delete skill?"
        description="Cannot be undone."
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
      />
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveAttribute("aria-modal", "true");
    const labelledBy = dialog.getAttribute("aria-labelledby");
    const describedBy = dialog.getAttribute("aria-describedby");
    expect(labelledBy).toBeTruthy();
    expect(describedBy).toBeTruthy();
    expect(document.getElementById(labelledBy as string)).toHaveTextContent("Delete skill?");
    expect(document.getElementById(describedBy as string)).toHaveTextContent("Cannot be undone.");
  });

  it("Escape calls onCancel, even when focus is on the Confirm button deep inside the dialog", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(
      <ConfirmModal title="Delete?" onCancel={onCancel} onConfirm={vi.fn()} confirmLabel="Delete" />
    );

    // Deliberately focus something INSIDE the dialog first — the bug this
    // component replaces put Escape on the backdrop, which never fired once
    // the dialog (which stopPropagation's clicks/keys) had focus inside it.
    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Delete" }));

    await user.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("busy state disables Cancel and Confirm, and Escape is a no-op", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onConfirm = vi.fn();
    render(
      <ConfirmModal
        title="Deleting…"
        onCancel={onCancel}
        onConfirm={onConfirm}
        confirmLabel="Delete"
        busy
        busyLabel="Deleting…"
      />
    );
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Deleting…" })).toBeDisabled();

    await user.keyboard("{Escape}");
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("confirmDisabled disables only the Confirm button", () => {
    render(
      <ConfirmModal
        title="Type DELETE"
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
        confirmLabel="Delete all"
        confirmDisabled
      />
    );
    expect(screen.getByRole("button", { name: "Cancel" })).not.toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete all" })).toBeDisabled();
  });

  describe("focus management", () => {
    it("focuses the Cancel button by default on mount", () => {
      render(<ConfirmModal title="Delete?" onCancel={vi.fn()} onConfirm={vi.fn()} />);
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "Cancel" }));
    });

    it("leaves an already-focused child (e.g. an autoFocus input) alone", () => {
      render(
        <ConfirmModal
          title="Rename"
          onCancel={vi.fn()}
          footer={<button type="button">Save</button>}
        >
          {/** biome-ignore lint/a11y/noAutofocus: exercising the "child already has focus" branch */}
          <input autoFocus placeholder="name" />
        </ConfirmModal>
      );
      expect(document.activeElement).toBe(screen.getByPlaceholderText("name"));
    });

    it("traps Tab within the dialog: Tab from the last element wraps to the first", async () => {
      const user = userEvent.setup();
      render(
        <ConfirmModal
          title="Delete?"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          confirmLabel="Delete"
        />
      );
      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      const deleteBtn = screen.getByRole("button", { name: "Delete" });

      deleteBtn.focus();
      expect(document.activeElement).toBe(deleteBtn);
      await user.tab();
      expect(document.activeElement).toBe(cancelBtn);
    });

    it("traps Shift+Tab within the dialog: Shift+Tab from the first element wraps to the last", async () => {
      const user = userEvent.setup();
      render(
        <ConfirmModal
          title="Delete?"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          confirmLabel="Delete"
        />
      );
      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      const deleteBtn = screen.getByRole("button", { name: "Delete" });

      cancelBtn.focus();
      expect(document.activeElement).toBe(cancelBtn);
      await user.tab({ shift: true });
      expect(document.activeElement).toBe(deleteBtn);
    });

    it("restores focus to the opener element after the dialog closes", async () => {
      const user = userEvent.setup();
      render(<Harness />);

      const openBtn = screen.getByRole("button", { name: "Open" });
      await user.click(openBtn);
      expect(screen.getByRole("dialog")).toBeInTheDocument();
      expect(document.activeElement).not.toBe(openBtn);

      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(document.activeElement).toBe(openBtn);
    });

    // The trap previously only acted when `activeElement`
    // was EXACTLY the first or last focusable element. Clicking ordinary,
    // non-focusable dialog content (the description text) moves
    // `activeElement` to `body`, which is neither — the next Tab must
    // still land inside the dialog, not fall through to the page behind.
    it("Tab after clicking non-focusable dialog content lands inside the dialog, never on content behind the modal", async () => {
      const user = userEvent.setup();
      render(
        <div>
          {/* Represents real page content sitting behind the modal (so
              "activeElement after Tab = BehindTheModal" is detectable). */}
          <button type="button">Behind The Modal</button>
          <ConfirmModal
            title="Delete?"
            description="This can't be undone."
            onCancel={vi.fn()}
            onConfirm={vi.fn()}
            confirmLabel="Delete"
          />
        </div>
      );
      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      const deleteBtn = screen.getByRole("button", { name: "Delete" });
      const behindBtn = screen.getByRole("button", { name: "Behind The Modal" });
      const dialog = screen.getByRole("dialog");

      await user.click(screen.getByText("This can't be undone."));
      // Clicking non-focusable copy inside a `tabIndex={-1}` panel moves
      // focus to the panel itself (browser/jsdom default) — neither the
      // trap's `first` nor `last`, which is exactly the case the old
      // "only first/last" check missed.
      expect(document.activeElement).toBe(dialog);
      expect(document.activeElement).not.toBe(cancelBtn);
      expect(document.activeElement).not.toBe(deleteBtn);

      await user.tab();
      expect(document.activeElement).toBe(cancelBtn);
      expect(document.activeElement).not.toBe(behindBtn);
    });

    // The tests above are carried by the
    // panel's own `tabIndex={-1}` catching focus after a click on
    // non-focusable copy — they don't actually exercise the "outside the
    // trap" ROUTING BRANCH on its own. The branch's genuinely load-bearing
    // case is `activeElement === document.body` directly (no click, no
    // `tabIndex={-1}` panel involved) — e.g. an explicit `.blur()`, or a
    // dialog opened programmatically before anything inside it has ever
    // been focused.
    it("Tab and Shift+Tab from document.body itself (not the panel) both land inside the dialog, never behind it", async () => {
      const user = userEvent.setup();
      render(
        <div>
          <button type="button">Behind The Modal</button>
          <ConfirmModal
            title="Delete?"
            description="This can't be undone."
            onCancel={vi.fn()}
            onConfirm={vi.fn()}
            confirmLabel="Delete"
          />
        </div>
      );
      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      const deleteBtn = screen.getByRole("button", { name: "Delete" });
      const behindBtn = screen.getByRole("button", { name: "Behind The Modal" });

      // Forward Tab from document.body.
      (document.activeElement as HTMLElement | null)?.blur();
      expect(document.activeElement).toBe(document.body);
      await user.tab();
      expect(document.activeElement).toBe(cancelBtn);
      expect(document.activeElement).not.toBe(behindBtn);

      // Shift+Tab from document.body.
      (document.activeElement as HTMLElement | null)?.blur();
      expect(document.activeElement).toBe(document.body);
      await user.tab({ shift: true });
      expect(document.activeElement).toBe(deleteBtn);
      expect(document.activeElement).not.toBe(behindBtn);
    });

    it("Shift+Tab after activeElement is outside the trap's first/last pair routes to the last element, never past the modal", async () => {
      const user = userEvent.setup();
      render(
        <div>
          <button type="button">Behind The Modal</button>
          <ConfirmModal
            title="Delete?"
            description="This can't be undone."
            onCancel={vi.fn()}
            onConfirm={vi.fn()}
            confirmLabel="Delete"
          />
        </div>
      );
      const deleteBtn = screen.getByRole("button", { name: "Delete" });
      const behindBtn = screen.getByRole("button", { name: "Behind The Modal" });
      const dialog = screen.getByRole("dialog");

      await user.click(screen.getByText("This can't be undone."));
      expect(document.activeElement).toBe(dialog);

      await user.tab({ shift: true });
      expect(document.activeElement).toBe(deleteBtn);
      expect(document.activeElement).not.toBe(behindBtn);
    });

    // While `busy`, both built-in buttons are disabled —
    // no focusable descendant remains, so the trap must fall back to the
    // panel itself (`tabIndex={-1}`) rather than let focus (and the next
    // Tab) escape the dialog entirely.
    it("while busy, Tab falls back to the dialog panel itself when no focusable descendant remains", async () => {
      const user = userEvent.setup();
      const { rerender } = render(
        <ConfirmModal
          title="Delete?"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          confirmLabel="Delete"
        />
      );
      const deleteBtn = screen.getByRole("button", { name: "Delete" });
      deleteBtn.focus();
      expect(document.activeElement).toBe(deleteBtn);

      // Simulate the real sequence: Confirm is clicked, `busy` flips true,
      // both buttons become disabled. (A real browser also blurs a
      // focused element the instant it's disabled; jsdom's `disabled`
      // button keeps reporting itself as `activeElement` even after an
      // explicit `.blur()` call, so that intermediate state isn't
      // asserted here — the behavior under test is what Tab does next,
      // regardless of exactly where focus was left.)
      rerender(
        <ConfirmModal
          title="Deleting…"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          confirmLabel="Delete"
          busy
          busyLabel="Deleting…"
        />
      );

      const dialog = screen.getByRole("dialog");
      await user.tab();
      expect(document.activeElement).toBe(dialog);

      // Escape stays a no-op while busy (existing guarantee), even once
      // focus has fallen back onto the dialog panel itself.
      await user.keyboard("{Escape}");
      expect(document.activeElement).toBe(dialog);
    });

    it("the dialog panel carries tabIndex=-1 (out of the normal tab order, but a valid .focus() target)", () => {
      render(<ConfirmModal title="Delete?" onCancel={vi.fn()} onConfirm={vi.fn()} />);
      expect(screen.getByRole("dialog")).toHaveAttribute("tabIndex", "-1");
    });
  });

  it("clicking the backdrop calls onCancel; clicking inside the dialog does not", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(
      <div>
        <ConfirmModal title="Delete?" description="desc" onCancel={onCancel} onConfirm={vi.fn()} />
      </div>
    );
    await user.click(screen.getByText("desc"));
    expect(onCancel).not.toHaveBeenCalled();

    // The backdrop is the dialog's parent `role=presentation` element.
    const backdrop = screen.getByRole("dialog").parentElement as HTMLElement;
    await user.click(backdrop);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("showCloseButton renders an accessible 'Close' button wired to onCancel", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(<ConfirmModal title="New thing" onCancel={onCancel} showCloseButton footer={<div />} />);
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("a custom footer replaces the built-in Cancel/Confirm buttons", () => {
    render(
      <ConfirmModal
        title="Create"
        onCancel={vi.fn()}
        footer={<button type="button">Create it</button>}
      />
    );
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create it" })).toBeInTheDocument();
  });

  // Two mounted ConfirmModals each register their own
  // capture-phase `document` Escape listener. `stopPropagation` alone
  // does not stop OTHER listeners on the same node, so one Escape used
  // to close every open modal, not just the topmost.
  it("with two modals stacked, Escape closes exactly one of them, never both (stopImmediatePropagation)", async () => {
    const user = userEvent.setup();
    const onCancelOuter = vi.fn();
    const onCancelInner = vi.fn();
    render(
      <div>
        <ConfirmModal title="Outer" onCancel={onCancelOuter} onConfirm={vi.fn()} />
        <ConfirmModal title="Inner" onCancel={onCancelInner} onConfirm={vi.fn()} />
      </div>
    );

    await user.keyboard("{Escape}");

    // With plain `stopPropagation`, BOTH fired — capture-phase listeners on the identical `document` node
    // aren't stopped by each other's `stopPropagation`. Only
    // `stopImmediatePropagation` guarantees exactly one instance reacts;
    // which one depends on registration order, not asserted here.
    const totalCalls = onCancelOuter.mock.calls.length + onCancelInner.mock.calls.length;
    expect(totalCalls).toBe(1);
  });

  // `stopImmediatePropagation` alone only
  // ever guaranteed exactly ONE instance reacted — not which one. Capture-
  // phase listeners on the same `document` node fire in REGISTRATION
  // order, so without a mount-order stack, Escape always closed the
  // FIRST-mounted (outer, i.e. underneath) modal, never the one the user
  // is actually looking at (later-mounted, rendered on top). This test
  // pins down WHICH modal closes — the test above deliberately does
  // not.
  it("mount-order stack: with two modals stacked, Escape closes the TOPMOST (later-mounted) one, not the first-registered one", async () => {
    const user = userEvent.setup();
    const onCancelOuter = vi.fn();
    const onCancelInner = vi.fn();
    render(
      <div>
        <ConfirmModal title="Outer" onCancel={onCancelOuter} onConfirm={vi.fn()} />
        <ConfirmModal title="Inner" onCancel={onCancelInner} onConfirm={vi.fn()} />
      </div>
    );

    await user.keyboard("{Escape}");

    // Without the mount-order stack, `stopImmediatePropagation` alone
    // closes the FIRST-registered (Outer) listener, since capture-phase
    // listeners on the same document node run in registration order —
    // exactly backwards from "topmost wins".
    expect(onCancelInner).toHaveBeenCalledTimes(1);
    expect(onCancelOuter).not.toHaveBeenCalled();
  });

  it("mount-order stack: closing the topmost modal (unmount) hands Escape to the next-topmost still-open modal", async () => {
    const user = userEvent.setup();
    const onCancelOuter = vi.fn();
    const onCancelInner = vi.fn();
    const { rerender } = render(
      <div>
        <ConfirmModal title="Outer" onCancel={onCancelOuter} onConfirm={vi.fn()} />
        <ConfirmModal title="Inner" onCancel={onCancelInner} onConfirm={vi.fn()} />
      </div>
    );

    // Inner (topmost) unmounts — e.g. its own onConfirm/onCancel resolved.
    rerender(
      <div>
        <ConfirmModal title="Outer" onCancel={onCancelOuter} onConfirm={vi.fn()} />
      </div>
    );

    await user.keyboard("{Escape}");
    expect(onCancelOuter).toHaveBeenCalledTimes(1);
    expect(onCancelInner).not.toHaveBeenCalled();
  });

  // The mount-order stack's topmost gate used to
  // sit ONLY inside the Escape branch of the shared keydown listener, so
  // the Tab branch of a non-topmost instance's listener still ran on
  // every Tab keystroke — it saw focus outside its own dialog and
  // force-routed focus back to ITSELF, and because listeners run in
  // registration order (non-topmost first, topmost last), the
  // non-topmost's forced focus was immediately overridden right back by
  // the topmost's own routing — pinning focus so the topmost dialog's
  // 3+-button footer became untraversable. A
  // single modal's Tab cycles Cancel->Go->Cancel (proven by the existing
  // "traps Tab"/"traps Shift+Tab" tests above); with two stacked, the
  // topmost must show that same cycle — never mixing in the other
  // instance's buttons.
  it("with two modals stacked, Tab cycles within the topmost only, never the non-topmost instance", async () => {
    const user = userEvent.setup();
    render(
      <div>
        <ConfirmModal
          title="Outer"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          cancelLabel="OuterCancel"
          confirmLabel="OuterGo"
        />
        <ConfirmModal
          title="Inner"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          cancelLabel="InnerCancel"
          confirmLabel="InnerGo"
        />
      </div>
    );

    const innerCancel = screen.getByRole("button", { name: "InnerCancel" });
    const innerGo = screen.getByRole("button", { name: "InnerGo" });
    const outerCancel = screen.getByRole("button", { name: "OuterCancel" });
    const outerGo = screen.getByRole("button", { name: "OuterGo" });

    // Inner mounts last, so its own mount-time initial-focus effect runs
    // last and wins: it starts focused.
    expect(document.activeElement).toBe(innerCancel);

    await user.tab();
    expect(document.activeElement).toBe(innerGo);
    expect(document.activeElement).not.toBe(outerCancel);
    expect(document.activeElement).not.toBe(outerGo);

    // The wrap-around is where the old bug pinned focus — this Tab is the
    // one the topmost's OWN trap must handle, uncontested.
    await user.tab();
    expect(document.activeElement).toBe(innerCancel);

    await user.tab({ shift: true });
    expect(document.activeElement).toBe(innerGo);
    expect(document.activeElement).not.toBe(outerCancel);
    expect(document.activeElement).not.toBe(outerGo);
  });

  // The eight form modals with typed input opt
  // out of backdrop-dismiss (a stray click would otherwise silently
  // discard unsaved work) while keeping Escape, which "still closes" per
  // the documented contract.
  it("dismissOnBackdrop=false disables backdrop-close; Escape still closes", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(
      <ConfirmModal
        title="Rename"
        onCancel={onCancel}
        dismissOnBackdrop={false}
        footer={<button type="button">Save</button>}
      />
    );

    const backdrop = screen.getByRole("dialog").parentElement as HTMLElement;
    await user.click(backdrop);
    expect(onCancel).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  // SetupLinkModal's one-time link must not
  // vanish on a reflexive Escape press either — dismissOnBackdrop alone
  // never gated Escape, so a caller needs an independent
  // knob for it.
  it("dismissOnEscape=false disables Escape-close; backdrop-close is independent and still works by default", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(
      <ConfirmModal
        title="One-time setup link"
        onCancel={onCancel}
        footer={<button type="button">Done</button>}
        dismissOnEscape={false}
      />
    );

    await user.keyboard("{Escape}");
    expect(onCancel).not.toHaveBeenCalled();

    const backdrop = screen.getByRole("dialog").parentElement as HTMLElement;
    await user.click(backdrop);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("dismissOnEscape={false} + dismissOnBackdrop={false} together leave no implicit dismissal at all", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(
      <ConfirmModal
        title="One-time setup link"
        onCancel={onCancel}
        footer={<button type="button">Done</button>}
        dismissOnEscape={false}
        dismissOnBackdrop={false}
      />
    );

    await user.keyboard("{Escape}");
    const backdrop = screen.getByRole("dialog").parentElement as HTMLElement;
    await user.click(backdrop);
    expect(onCancel).not.toHaveBeenCalled();
  });

  // OperationTestModal/RefreshSpecDiffModal fire
  // outbound calls that can hang (a customer-supplied URL) — their Close/
  // X/Escape/backdrop must stay live throughout, unlike the default
  // (destructive-confirm) busy behavior. `busyBlocksClose={false}` scopes
  // `busy` down to disabling only the built-in Confirm button.
  it("busyBlocksClose=false keeps Escape/backdrop/close-button live while busy; only Confirm is disabled", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onConfirm = vi.fn();
    render(
      <ConfirmModal
        title="Testing…"
        onCancel={onCancel}
        onConfirm={onConfirm}
        confirmLabel="Run"
        busy
        busyLabel="Running…"
        busyBlocksClose={false}
        showCloseButton
      />
    );

    expect(screen.getByRole("button", { name: "Running…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).not.toBeDisabled();
    expect(screen.getByRole("button", { name: "Close" })).not.toBeDisabled();

    await user.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);

    const backdrop = screen.getByRole("dialog").parentElement as HTMLElement;
    await user.click(backdrop);
    expect(onCancel).toHaveBeenCalledTimes(2);
  });

  // The panel caps at 90vh and only the body
  // region (description+children) scrolls, so a tall body never pushes
  // the footer off-screen. jsdom doesn't do layout, so this asserts the
  // style attributes that produce that behavior in a real browser, plus
  // that the footer buttons stay present in the DOM regardless of body
  // content height.
  it("the panel caps at maxHeight 90vh and only the body region scrolls, keeping the footer visible", () => {
    render(
      <ConfirmModal title="Long form" onCancel={vi.fn()} onConfirm={vi.fn()} confirmLabel="Save">
        {Array.from({ length: 200 }, (_, i) => (
          // biome-ignore lint/suspicious/noArrayIndexKey: static fixed-size list, never reordered
          <p key={`row-${i}`}>Row {i}</p>
        ))}
      </ConfirmModal>
    );

    const panel = screen.getByRole("dialog");
    expect(panel).toHaveStyle({ maxHeight: "90vh", overflow: "hidden" });

    const body = screen.getByTestId("confirm-modal-body");
    expect(body).toHaveStyle({ overflowY: "auto" });
    expect(body.style.minHeight).toBe("0px");
    // The body must be the element with all 200 rows — not the panel —
    // so it's the one that scrolls, not the whole dialog.
    expect(body).toContainElement(screen.getByText("Row 199"));

    // Footer buttons stay in the DOM (and outside the scrolling body)
    // regardless of how tall the body's content is.
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
    expect(body).not.toContainElement(screen.getByRole("button", { name: "Cancel" }));
    expect(body).not.toContainElement(screen.getByRole("button", { name: "Save" }));
  });

  // A caller's own trailing `{error && …}` block,
  // if left inside `children`, sits inside the scroll region and can
  // scroll out of view under the now-pinned footer. The dedicated `error`
  // prop renders as a sibling of the scroll region and the footer instead.
  it("the error prop renders between the scroll region and the footer, never inside confirm-modal-body", () => {
    render(
      <ConfirmModal
        title="Long form"
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
        confirmLabel="Save"
        error="Something went wrong."
      >
        {Array.from({ length: 200 }, (_, i) => (
          // biome-ignore lint/suspicious/noArrayIndexKey: static fixed-size list, never reordered
          <p key={`row-${i}`}>Row {i}</p>
        ))}
      </ConfirmModal>
    );

    const body = screen.getByTestId("confirm-modal-body");
    const errorEl = screen.getByTestId("confirm-modal-error");
    expect(errorEl).toHaveTextContent("Something went wrong.");
    expect(body).not.toContainElement(errorEl);
  });

  // It's also not swallowed by a custom footer — it renders even when
  // `footer` is given (the custom-footer form modals are exactly the ones
  // where a trailing error would otherwise be lost).
  it("the error prop still renders alongside a custom footer", () => {
    render(
      <ConfirmModal
        title="Edit"
        onCancel={vi.fn()}
        error="Duplicate name."
        footer={<button type="button">Save</button>}
      >
        <p>form field</p>
      </ConfirmModal>
    );
    expect(screen.getByTestId("confirm-modal-error")).toHaveTextContent("Duplicate name.");
  });

  // The panel background swapped from a
  // bare --color-slate to --color-surface-elevated (so apps/admin's light
  // theme renders it correctly), but apps/desktop's own hand-duplicated
  // token file (apps/desktop/src/renderer/globals.css) didn't define
  // --color-surface-elevated until it was added — so a bare
  // `var(--color-surface-elevated)` would resolve to nothing (a
  // transparent dialog over the chat) for any consumer that hasn't picked
  // that token up. The CSS fallback form, `var(--a, var(--b))`, is what
  // makes this safe regardless of which tokens a given consumer's own
  // token file actually defines — assert it's really there, not just the
  // primary token, so a future edit can't drop the fallback silently.
  it("the panel background falls back to --color-slate if --color-surface-elevated is undefined", () => {
    render(<ConfirmModal title="Delete this thing?" onCancel={vi.fn()} onConfirm={vi.fn()} />);
    const panel = screen.getByRole("dialog");
    expect(panel.style.background).toBe("var(--color-surface-elevated, var(--color-slate))");
  });

  // The restyled dialog: sharp corners
  // and an outlined (not solid) danger Confirm button, both gated behind
  // CSS vars whose FALLBACK is this component's original, earlier
  // shape/colour — so a consumer that never defines these vars (every
  // apps/web/apps/desktop dialog) renders pixel-identical to before,
  // while apps/admin/app/globals.css's own override (asserted only by
  // this file's fallback-presence check, same idiom as the panel
  // background test above — the override's ACTUAL effect is exercised
  // live by apps/admin/e2e/primitives.spec.ts) gets the admin look.
  describe("sharp corners + danger variant, fallback-gated", () => {
    it("the panel radius falls back to the original 10px if --confirm-modal-radius is undefined", () => {
      render(<ConfirmModal title="Delete this thing?" onCancel={vi.fn()} onConfirm={vi.fn()} />);
      expect(screen.getByRole("dialog").style.borderRadius).toBe(
        "var(--confirm-modal-radius, 10px)"
      );
    });

    it("the footer buttons' radius falls back to the original 6px if --confirm-modal-button-radius is undefined", () => {
      render(<ConfirmModal title="Delete this thing?" onCancel={vi.fn()} onConfirm={vi.fn()} />);
      expect(screen.getByRole("button", { name: "Cancel" }).style.borderRadius).toBe(
        "var(--confirm-modal-button-radius, 6px)"
      );
      expect(screen.getByRole("button", { name: "Confirm" }).style.borderRadius).toBe(
        "var(--confirm-modal-button-radius, 6px)"
      );
    });

    it("danger Confirm falls back to the original solid error fill when --confirm-modal-danger-* is undefined", () => {
      render(
        <ConfirmModal
          title="Delete this thing?"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          variant="danger"
        />
      );
      const confirm = screen.getByRole("button", { name: "Confirm" });
      expect(confirm.style.background).toBe("var(--confirm-modal-danger-bg, var(--color-error))");
      expect(confirm.style.border).toBe("var(--confirm-modal-danger-border, none)");
      expect(confirm.style.color).toBe(
        "var(--confirm-modal-danger-color, var(--color-text-primary))"
      );
    });

    it("primary Confirm's text colour falls back to the original --color-ink when --confirm-modal-primary-color is undefined", () => {
      render(
        <ConfirmModal
          title="Rotate this credential?"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          variant="primary"
        />
      );
      const confirm = screen.getByRole("button", { name: "Confirm" });
      expect(confirm.style.color).toBe("var(--confirm-modal-primary-color, var(--color-ink))");
      // Unchanged from before this change: the primary fill itself is not
      // gated — only its TEXT colour needed a fallback, since the fill
      // was never the bug (see this file's own header comment).
      expect(confirm.style.background).toBe("var(--color-warm-authority)");
    });

    // The primary
    // button's BORDER was left ungated in the first version of this
    // restyle (a bare `"1px solid transparent"` literal, not the
    // earlier `"none"`) — vacuous exactly here, since every OTHER
    // primary/danger property already had its own fallback assertion.
    // A `1px solid <transparent>` border occupies a layout pixel that
    // `none` doesn't, which is precisely what silently grew the button
    // 30px -> 32px tall in apps/web (see this file's own comment on the
    // var for the measured numbers).
    it("primary Confirm's border falls back to the original 'none' when --confirm-modal-primary-border is undefined", () => {
      render(
        <ConfirmModal
          title="Rotate this credential?"
          onCancel={vi.fn()}
          onConfirm={vi.fn()}
          variant="primary"
        />
      );
      const confirm = screen.getByRole("button", { name: "Confirm" });
      expect(confirm.style.border).toBe("var(--confirm-modal-primary-border, none)");
    });

    it("Cancel always comes before Confirm in the footer (Cancel/Confirm order, unchanged by this restyle)", () => {
      render(<ConfirmModal title="Delete this thing?" onCancel={vi.fn()} onConfirm={vi.fn()} />);
      const buttons = screen.getAllByRole("button");
      const labels = buttons.map((b) => b.textContent);
      expect(labels.indexOf("Cancel")).toBeLessThan(labels.indexOf("Confirm"));
    });
  });
});
