import OptionsMenu, { type OptionsMenuItem } from "./OptionsMenu";

export type ConversationMenuItem = OptionsMenuItem;

interface Props {
  items: ConversationMenuItem[];
  /** Right offset (px) of the ⋯ button inside the row. */
  right: number;
}

/** The conversation row's ⋯ menu (see `OptionsMenu` for the keyboard pattern). */
export default function ConversationMenu({ items, right }: Props) {
  return (
    <OptionsMenu
      items={items}
      label="Conversation options"
      wrapperStyle={{ position: "absolute", top: "50%", right, transform: "translateY(-50%)" }}
    />
  );
}
