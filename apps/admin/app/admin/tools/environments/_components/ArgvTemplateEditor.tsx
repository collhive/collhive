"use client";

import { useRef } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Input } from "@/app/admin/_components/Input";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import {
  type ArgvItemDraft,
  argvPreview,
  type EnvironmentErrors,
  groupArgvItem,
  insertPlaceholder,
  isGroupDraft,
  listErrorId,
  newToken,
  PARAM_NAME_RE,
  type ParamDraft,
  safeInsertPosition,
  type TokenDraft,
  toolPath,
  ungroupArgvItem,
} from "@/lib/executionEnvironments";
import { ArgvGroupEditor } from "./ArgvGroupEditor";
import { anchorProps } from "./anchorProps";

/**
 * A tool's command as an argv list (with optional groups) —
 * never a shell line. The first item is the program (a fixed name, never a
 * placeholder, never starting with '-'); each later item is an argument (a
 * literal, or carrying `{param}` placeholders) or an "only when" group of
 * arguments, included only when its parameter is given (or, for a
 * true/false parameter, true). "Only when…" turns an argument into a group
 * holding it; "Make plain arguments" turns a group back. "Insert
 * parameter" puts `{name}` at the cursor of the argument last edited — a
 * group's included — or adds it as a new argument when the cursor was on
 * the program or nowhere yet. A true/false parameter is never a value, so
 * it is not offered there: it is a group's condition.
 */
export function ArgvTemplateEditor({
  toolIndex,
  toolLabel,
  items,
  params,
  errors,
  onChange,
}: {
  toolIndex: number;
  /** The tool's name (or "tool N"), for the list's and rows' labels. */
  toolLabel: string;
  items: ArgvItemDraft[];
  params: ParamDraft[];
  errors: EnvironmentErrors;
  onChange: (items: ArgvItemDraft[]) => void;
}) {
  const at = `${toolPath(toolIndex)}.argv_template`;
  // Where "Insert parameter" goes: the token last focused and its caret.
  const cursor = useRef<{ key: string; position: number } | null>(null);

  function remember(key: string, el: HTMLInputElement) {
    cursor.current = { key, position: el.selectionStart ?? el.value.length };
  }

  /** `items` with the token keyed `key` (top level or in a group) set to `value`. */
  function withToken(key: string, value: string): ArgvItemDraft[] {
    return items.map((item) =>
      isGroupDraft(item)
        ? item.tokens.some((t) => t.key === key)
          ? { ...item, tokens: item.tokens.map((t) => (t.key === key ? { ...t, value } : t)) }
          : item
        : item.key === key
          ? { ...item, value }
          : item
    );
  }

  /** The token keyed `key`, unless it is the program (index 0). */
  function editableToken(key: string): TokenDraft | null {
    for (const [k, item] of items.entries()) {
      if (isGroupDraft(item)) {
        const t = item.tokens.find((x) => x.key === key);
        if (t) return t;
      } else if (item.key === key) {
        return k === 0 ? null : item;
      }
    }
    return null;
  }

  function insert(name: string) {
    const target = cursor.current;
    const token = target ? editableToken(target.key) : null;
    if (target && token) {
      const pos = safeInsertPosition(token.value, target.position);
      const value = insertPlaceholder(token.value, pos, name);
      cursor.current = { key: token.key, position: pos + name.length + 2 };
      onChange(withToken(token.key, value));
      return;
    }
    const added = newToken(`{${name}}`);
    cursor.current = { key: added.key, position: added.value.length };
    onChange([...items, added]);
  }

  function tokenInput(t: TokenDraft, id: string, label: string, path: string, anchor?: string) {
    return (
      <Input
        id={id}
        label={label}
        value={t.value}
        placeholder={label === "Program" ? "python3" : "--out={path}"}
        spellCheck={false}
        autoComplete="off"
        className="font-mono"
        error={errors[path]}
        {...anchorProps(id, errors[path], anchor)}
        onFocus={(e) => remember(t.key, e.currentTarget)}
        onSelect={(e) => remember(t.key, e.currentTarget)}
        onChange={(e) => {
          remember(t.key, e.currentTarget);
          onChange(withToken(t.key, e.target.value));
        }}
      />
    );
  }

  const insertable = params.filter((p) => PARAM_NAME_RE.test(p.name) && p.type !== "boolean");
  const preview = argvPreview(items, params);
  const itemName = (item: ArgvItemDraft, k: number) =>
    k === 0
      ? "the program"
      : isGroupDraft(item)
        ? `argument group ${k}`
        : item.value || `argument ${k}`;

  return (
    <div className="flex flex-col gap-2" data-agent-id={`environment-tool-${toolIndex}-argv`}>
      {errors[at] && (
        <p
          id={listErrorId(at)}
          role="alert"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {errors[at]}
        </p>
      )}
      <OrderedListEditor
        aria-label={`Command arguments of ${toolLabel}`}
        items={items}
        onChange={(next) => {
          if (cursor.current && !next.some((i) => cursorIn(i, cursor.current?.key))) {
            cursor.current = null;
          }
          onChange(next);
        }}
        getKey={(i) => i.key}
        itemLabel={(i, k) => `${itemName(i, k)} of ${toolLabel}`}
        createItem={() => newToken()}
        addLabel="Add argument"
        minItems={1}
        renderItem={(item, k) => {
          const id = `environment-tool-${toolIndex}-argv-${k}`;
          if (isGroupDraft(item)) {
            return (
              <ArgvGroupEditor
                id={id}
                at={`${at}[${k}]`}
                label={`${itemName(item, k)} of ${toolLabel}`}
                group={item}
                params={params}
                errors={errors}
                anchorErrorId={k === 0 && errors[at] ? listErrorId(at) : undefined}
                renderToken={(t, m) =>
                  tokenInput(
                    t,
                    `${id}-token-${m}`,
                    `Group ${k} argument ${m + 1}`,
                    `${at}[${k}].tokens[${m}]`
                  )
                }
                onChange={(group) => onChange(items.map((x, i) => (i === k ? group : x)))}
                onUngroup={() => onChange(ungroupArgvItem(items, k))}
              />
            );
          }
          // An argv-level error ("use every parameter") is reached through
          // the program, the list's first control.
          const input = tokenInput(
            item,
            id,
            k === 0 ? "Program" : `Argument ${k}`,
            `${at}[${k}]`,
            k === 0 && errors[at] ? listErrorId(at) : undefined
          );
          if (k === 0) return input;
          return (
            <div className="flex items-end gap-2">
              <div className="min-w-0 flex-1">{input}</div>
              <Btn
                variant="secondary"
                size="sm"
                data-agent-id={`${id}-group`}
                aria-label={`Include argument ${k} of ${toolLabel} only when…`}
                onClick={() => onChange(groupArgvItem(items, k))}
              >
                Only when…
              </Btn>
            </div>
          );
        }}
      />
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          Insert parameter:
        </span>
        {insertable.length === 0 ? (
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {params.some((p) => p.type === "boolean")
              ? 'true/false parameters go in an "only when" group'
              : "add a parameter first"}
          </span>
        ) : (
          insertable.map(({ name }) => (
            <Btn
              key={name}
              variant="secondary"
              size="sm"
              aria-label={`Insert parameter ${name}`}
              data-agent-id={`environment-tool-${toolIndex}-insert-${name}`}
              // Keep the caret where the admin left it: no focus move on press.
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => insert(name)}
            >
              <span className="font-mono">{`{${name}}`}</span>
            </Btn>
          ))
        )}
      </div>
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Runs without a shell:{" "}
        <code className="font-mono" style={{ color: "var(--color-text-secondary)" }}>
          {preview || "—"}
        </code>
      </p>
    </div>
  );
}

/** Whether `item` is, or (a group) holds, the token keyed `key`. */
function cursorIn(item: ArgvItemDraft, key: string | undefined): boolean {
  if (!key) return false;
  return isGroupDraft(item) ? item.tokens.some((t) => t.key === key) : item.key === key;
}
