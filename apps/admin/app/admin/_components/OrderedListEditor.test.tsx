/**
 * OrderedListEditor — the shared ordered-list primitive: add,
 * remove, move up/down, the keyboard path, labelled buttons, edge
 * disabling, focus following the item, and the live announcement.
 *
 * No external seam: the editor is rendered under a real stateful harness
 * (the way every caller uses it — controlled), nothing is mocked.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect, useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { OrderedListEditor } from "./OrderedListEditor";

type Item = { key: string; name: string };

let counter = 0;

function Harness({
  initial,
  onChangeSpy,
  minItems,
  withAdd = true,
  disabled,
}: {
  initial: Item[];
  onChangeSpy?: (items: Item[]) => void;
  minItems?: number;
  withAdd?: boolean;
  disabled?: boolean;
}) {
  const [items, setItems] = useState(initial);
  return (
    <OrderedListEditor
      aria-label="Fruits"
      items={items}
      onChange={(next) => {
        onChangeSpy?.(next);
        setItems(next);
      }}
      getKey={(i) => i.key}
      itemLabel={(i) => i.name}
      renderItem={(i) => <input aria-label={`${i.name} value`} defaultValue={i.name} />}
      createItem={
        withAdd
          ? () => {
              counter += 1;
              return { key: `new-${counter}`, name: `New ${counter}` };
            }
          : undefined
      }
      addLabel="Add fruit"
      minItems={minItems}
      emptyMessage="No fruit."
      disabled={disabled}
    />
  );
}

const ABC: Item[] = [
  { key: "a", name: "Apple" },
  { key: "b", name: "Banana" },
  { key: "c", name: "Cherry" },
];

function order(): string[] {
  const list = screen.getByRole("list", { name: "Fruits" });
  return within(list)
    .getAllByRole("listitem")
    .map((li) => (within(li).getByRole("textbox") as HTMLInputElement).value);
}

describe("OrderedListEditor", () => {
  it("renders an ordered, labelled list with a cell and three labelled buttons per row", () => {
    render(<Harness initial={ABC} />);
    const list = screen.getByRole("list", { name: "Fruits" });
    expect(list.tagName).toBe("OL");
    expect(order()).toEqual(["Apple", "Banana", "Cherry"]);
    for (const name of ["Apple", "Banana", "Cherry"]) {
      expect(screen.getByRole("button", { name: `Move ${name} up` })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: `Move ${name} down` })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: `Remove ${name}` })).toBeInTheDocument();
    }
  });

  it("disables Move up on the first row and Move down on the last", () => {
    render(<Harness initial={ABC} />);
    expect(screen.getByRole("button", { name: "Move Apple up" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Move Apple down" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Move Cherry down" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Move Cherry up" })).toBeEnabled();
  });

  it("moves an item up and down, emitting the whole reordered list", async () => {
    const spy = vi.fn();
    render(<Harness initial={ABC} onChangeSpy={spy} />);
    await userEvent.click(screen.getByRole("button", { name: "Move Cherry up" }));
    expect(order()).toEqual(["Apple", "Cherry", "Banana"]);
    expect(spy).toHaveBeenLastCalledWith([ABC[0], ABC[2], ABC[1]]);
    await userEvent.click(screen.getByRole("button", { name: "Move Apple down" }));
    expect(order()).toEqual(["Cherry", "Apple", "Banana"]);
  });

  it("is operable by keyboard alone, and focus follows the moved item", async () => {
    render(<Harness initial={ABC} />);
    const up = screen.getByRole("button", { name: "Move Cherry up" });
    up.focus();
    await userEvent.keyboard("{Enter}");
    expect(order()).toEqual(["Apple", "Cherry", "Banana"]);
    // Still on Cherry's Move up — press again to reach the top.
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Move Cherry up" }));
    await userEvent.keyboard(" ");
    expect(order()).toEqual(["Cherry", "Apple", "Banana"]);
    // At the top Move up is disabled, so focus lands on its Move down.
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Move Cherry down" }));
  });

  it("announces a move and a removal politely", async () => {
    render(<Harness initial={ABC} />);
    await userEvent.click(screen.getByRole("button", { name: "Move Banana down" }));
    const live = document.querySelector('[aria-live="polite"]');
    expect(live?.textContent).toBe("Banana moved to position 3 of 3");
    await userEvent.click(screen.getByRole("button", { name: "Remove Apple" }));
    expect(live?.textContent).toBe("Apple removed");
  });

  it("removes an item and moves focus to the next row's Remove (else the previous)", async () => {
    render(<Harness initial={ABC} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove Banana" }));
    expect(order()).toEqual(["Apple", "Cherry"]);
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Remove Cherry" }));
    await userEvent.click(screen.getByRole("button", { name: "Remove Cherry" }));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Remove Apple" }));
  });

  it("Remove is disabled at minItems", async () => {
    render(<Harness initial={ABC.slice(0, 2)} minItems={1} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove Apple" }));
    expect(order()).toEqual(["Banana"]);
    expect(screen.getByRole("button", { name: "Remove Banana" })).toBeDisabled();
  });

  it("removing the last item shows the empty message and focuses Add", async () => {
    render(<Harness initial={[ABC[0]]} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove Apple" }));
    expect(screen.getByText("No fruit.")).toBeInTheDocument();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Add fruit" }));
  });

  it("Add appends a created item and focuses its cell", async () => {
    const spy = vi.fn();
    render(<Harness initial={ABC.slice(0, 1)} onChangeSpy={spy} />);
    await userEvent.click(screen.getByRole("button", { name: "Add fruit" }));
    const items = spy.mock.lastCall?.[0] as Item[];
    expect(items).toHaveLength(2);
    expect(items[0]).toEqual(ABC[0]);
    expect(document.activeElement).toBe(
      screen.getByRole("textbox", { name: `${items[1].name} value` })
    );
  });

  it("hides Add without createItem, and disables every control when disabled", () => {
    const { unmount } = render(<Harness initial={ABC} withAdd={false} />);
    expect(screen.queryByRole("button", { name: "Add fruit" })).toBeNull();
    unmount();
    render(<Harness initial={ABC} disabled />);
    for (const b of screen.getAllByRole("button")) expect(b).toBeDisabled();
  });

  // Removing down to minItems disables
  // the remaining row's Remove — focus must not fall to <body>.
  it("a remove that reaches minItems focuses the remaining row's control, never <body>", async () => {
    render(<Harness initial={ABC.slice(0, 2)} minItems={1} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove Banana" }));
    expect(order()).toEqual(["Apple"]);
    // Apple's Remove is disabled (minItems) and a lone row has no enabled
    // move button, so focus goes to the row's own control.
    expect(screen.getByRole("button", { name: "Remove Apple" })).toBeDisabled();
    expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Apple value" }));
    expect(document.activeElement).not.toBe(document.body);
  });

  it("at minItems with an enabled move button left, focus lands on it", async () => {
    render(<Harness initial={ABC} minItems={2} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove Banana" }));
    expect(order()).toEqual(["Apple", "Cherry"]);
    // Cherry's Remove is disabled; its Move up is the first enabled button.
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Move Cherry up" }));
  });

  it("Add focuses the new row's control once its cell renders it, if it arrives late", async () => {
    function LateCell({ name }: { name: string }) {
      const [ready, setReady] = useState(false);
      useEffect(() => {
        const t = setTimeout(() => setReady(true), 20);
        return () => clearTimeout(t);
      }, []);
      return ready ? <input aria-label={`${name} value`} /> : <span>Loading…</span>;
    }
    function LateHarness() {
      const [items, setItems] = useState<Item[]>([]);
      return (
        <OrderedListEditor
          aria-label="Fruits"
          items={items}
          onChange={setItems}
          getKey={(i) => i.key}
          itemLabel={(i) => i.name}
          renderItem={(i) => <LateCell name={i.name} />}
          createItem={() => ({ key: "late", name: "Late" })}
          addLabel="Add fruit"
        />
      );
    }
    render(<LateHarness />);
    await userEvent.click(screen.getByRole("button", { name: "Add fruit" }));
    const input = await screen.findByRole("textbox", { name: "Late value" });
    await waitFor(() => expect(document.activeElement).toBe(input));
  });
});
