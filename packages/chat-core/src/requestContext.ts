/**
 * The DEBUG view of what a model call was sent (the `llm_request_payload` trace
 * row). One reader and one text form for the employee chat and the Studio Assistant, so the two
 * cannot drift. The payload is stream-only: it exists on a live turn with DEBUG on and is
 * never stored.
 */

export interface RequestToolView {
  name: string;
  description: string;
  /** The parameter schema, pretty-printed; "" when the tool has none. */
  schema: string;
}

export interface RequestEntryView {
  kind: string;
  /** "Employee", "Model", "Model called <tool>" ... */
  label: string;
  text: string;
}

export interface RequestSizesView {
  characters: number;
  estimatedTokens: number;
  contextWindow: number | null;
  answerReserve: number | null;
  roomTokens: number | null;
}

export interface RequestContextView {
  /** The payload's `agent_purpose`, readable ("Tool loop"). */
  purpose: string;
  actor: string;
  /** The model's display name, else its provider identifier. */
  model: string;
  /** The provider's identifier, when different from `model`. */
  identifier: string | null;
  provider: string | null;
  /** "Primary", "Backup 2" */
  role: string;
  callIndex: number | null;
  /** This call's purpose can write the employee's answer (see `finalAnswerCallSequence`). */
  finalAnswerCandidate: boolean;
  /** Null: none was sent, or it could not be read - `systemPromptMissing` says which. */
  systemPrompt: string | null;
  systemPromptMissing: string;
  tools: RequestToolView[];
  outputTools: RequestToolView[];
  history: RequestEntryView[];
  message: string;
  /** The run's own steps after this message: the model's tool calls and what came back. */
  afterMessage: RequestEntryView[];
  sizes: RequestSizesView | null;
}

const PURPOSE_LABELS: Record<string, string> = {
  tool_loop: "Persona run",
  route: "Routing",
  synthesise: "Answer",
  admin_assistant: "Studio Assistant",
  policy_guard: "Policy guard",
  conversation_summary: "Conversation summary",
  title_generation: "Title",
};

/** "tool_loop" -> "Persona run"; an unknown purpose is made readable, never hidden. */
export function describeRequestPurpose(purpose: string | undefined | null): string {
  if (!purpose) return "Model call";
  if (PURPOSE_LABELS[purpose]) return PURPOSE_LABELS[purpose];
  const words = purpose.replace(/_/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "Model call";
}

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function json(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2) ?? "";
  } catch {
    return String(value);
  }
}

function emptySchema(schema: unknown): boolean {
  const record = asRecord(schema);
  if (!record) return true;
  const properties = asRecord(record.properties);
  return !properties || Object.keys(properties).length === 0;
}

function tools(raw: unknown): RequestToolView[] {
  if (!Array.isArray(raw)) return [];
  const out: RequestToolView[] = [];
  for (const item of raw) {
    const tool = asRecord(item);
    if (!tool || typeof tool.name !== "string") continue;
    out.push({
      name: tool.name,
      description: str(tool.description),
      schema: emptySchema(tool.parameters_json_schema) ? "" : json(tool.parameters_json_schema),
    });
  }
  return out;
}

function entries(raw: unknown): RequestEntryView[] {
  if (!Array.isArray(raw)) return [];
  const out: RequestEntryView[] = [];
  for (const item of raw) {
    const entry = asRecord(item);
    if (!entry) continue;
    const kind = str(entry.kind);
    const cut = typeof entry.chars === "number" ? ` [cut; ${entry.chars} characters in full]` : "";
    switch (kind) {
      case "user":
        out.push({ kind, label: "Employee", text: str(entry.content) });
        break;
      case "assistant":
        out.push({ kind, label: "Model", text: str(entry.content) + cut });
        break;
      case "thinking":
        out.push({ kind, label: "Model (reasoning)", text: str(entry.content) + cut });
        break;
      case "tool_call":
        out.push({
          kind,
          label: `Model called ${str(entry.tool_name) || "a tool"}`,
          text: typeof entry.args === "string" ? entry.args : json(entry.args ?? {}),
        });
        break;
      case "tool_return":
        out.push({
          kind,
          label: `Result of ${str(entry.tool_name) || "a tool"}`,
          text: str(entry.content) + cut,
        });
        break;
      case "retry_feedback":
        out.push({
          kind,
          label: entry.tool_name ? `Retry feedback for ${str(entry.tool_name)}` : "Retry feedback",
          text: str(entry.feedback),
        });
        break;
      default:
        out.push({ kind: kind || "unknown", label: kind || "Unknown", text: json(entry) });
    }
  }
  return out;
}

const parsed = new WeakMap<object, RequestContextView>();

/** The payload of an `llm_request_payload` row as a view; null for anything that is not one.
 * Read once per payload object: the block and the final-answer lookup share the result. */
export function parseRequestPayload(payload: unknown): RequestContextView | null {
  const p = asRecord(payload);
  if (!p) return null;
  const cached = parsed.get(p);
  if (cached) return cached;
  const view = readRequestPayload(p);
  parsed.set(p, view);
  return view;
}

function readRequestPayload(p: Record<string, unknown>): RequestContextView {
  const display = str(p.model_display_name);
  const identifier = str(p.model_name);
  const role =
    str(p.role) === "backup" ? `Backup ${num(p.backup_position) ?? ""}`.trim() : "Primary";
  const sizesRaw = asRecord(p.sizes);
  const systemPrompt = typeof p.system_prompt === "string" ? p.system_prompt : null;
  return {
    purpose: describeRequestPurpose(str(p.agent_purpose)),
    actor: str(p.actor),
    model: display || identifier || "unknown model",
    identifier: display && identifier && display !== identifier ? identifier : null,
    provider: str(p.provider) || null,
    role,
    callIndex: num(p.call_index),
    finalAnswerCandidate: p.final_answer === true,
    systemPrompt,
    systemPromptMissing:
      systemPrompt !== null
        ? ""
        : str(p.system_prompt_missing) === "unreadable"
          ? "The system prompt could not be read."
          : "No system prompt was sent.",
    tools: tools(p.tools),
    outputTools: tools(p.output_tools),
    history: entries(p.history),
    message: str(p.message),
    afterMessage: entries(p.after_message),
    sizes: sizesRaw
      ? {
          characters: num(sizesRaw.characters) ?? 0,
          estimatedTokens: num(sizesRaw.estimated_tokens) ?? 0,
          contextWindow: num(sizesRaw.context_window),
          answerReserve: num(sizesRaw.answer_reserve),
          roomTokens: num(sizesRaw.room_tokens),
        }
      : null,
  };
}

/**
 * The sequence of the trace row whose call wrote the final answer: the newest request payload
 * of a purpose that can write the answer (a persona run, a synthesis, the Studio Assistant).
 * Null when the turn has none (a routing call alone).
 */
export function finalAnswerCallSequence(
  events: ReadonlyArray<{ event_type: string; sequence: number; payload?: unknown }>
): number | null {
  let found: number | null = null;
  for (const event of events) {
    if (event.event_type !== "llm_request_payload") continue;
    if (asRecord(event.payload)?.final_answer === true) found = event.sequence;
  }
  return found;
}

function formatInt(value: number): string {
  return value.toLocaleString("en-US");
}

/** One-line sizes: "12,345 characters, about 3,086 tokens; room left about 90,000 of 128,000". */
export function describeRequestSizes(sizes: RequestSizesView): string {
  const base = `${formatInt(sizes.characters)} characters sent, about ${formatInt(sizes.estimatedTokens)} tokens`;
  if (sizes.contextWindow === null) return `${base}; the model's context window is not recorded`;
  const room =
    sizes.roomTokens === null ? "" : `, about ${formatInt(sizes.roomTokens)} tokens of room left`;
  return `${base}; context window ${formatInt(sizes.contextWindow)} tokens${room}`;
}

/** The block's title: "Persona run · Claude Sonnet" (+ the call number, the backup, the answer mark). */
export function describeRequestTitle(view: RequestContextView, isFinalAnswer: boolean): string {
  const parts = [`${view.purpose} · ${view.model}`];
  if (view.role !== "Primary") parts.push(view.role.toLowerCase());
  if (view.callIndex !== null) parts.push(`call ${view.callIndex}`);
  if (isFinalAnswer) parts.push("wrote the answer");
  return parts.join(" · ");
}

function section(title: string, body: string): string {
  return `## ${title}\n${body}`;
}

function entryLines(list: RequestEntryView[]): string {
  return list.map((e) => `[${e.label}]\n${e.text}`).join("\n\n");
}

/** The whole block as plain readable text - what the Copy button copies. */
export function formatRequestContext(view: RequestContextView, isFinalAnswer: boolean): string {
  const model = [
    `Model: ${view.model}${view.identifier ? ` (${view.identifier})` : ""}`,
    view.provider ? `Provider: ${view.provider}` : null,
    `Purpose: ${view.purpose}${view.actor ? ` (${view.actor})` : ""}`,
    `Role: ${view.role}`,
    view.callIndex !== null ? `Call: ${view.callIndex}` : null,
    isFinalAnswer ? "This call wrote the final answer." : null,
  ].filter((line): line is string => line !== null);

  const toolText = (list: RequestToolView[]) =>
    list
      .map(
        (t) =>
          `- ${t.name}${t.description ? `: ${t.description}` : ""}${
            t.schema ? `\n  Parameters:\n${t.schema.replace(/^/gm, "    ")}` : ""
          }`
      )
      .join("\n");

  const blocks = [
    `# ${describeRequestTitle(view, isFinalAnswer)}`,
    section("Model", model.join("\n")),
    section("System prompt", view.systemPrompt ?? view.systemPromptMissing),
    section(
      `Tools (${view.tools.length})`,
      view.tools.length ? toolText(view.tools) : "No tools were sent."
    ),
  ];
  if (view.outputTools.length) {
    blocks.push(section(`Output tools (${view.outputTools.length})`, toolText(view.outputTools)));
  }
  blocks.push(
    section("History", view.history.length ? entryLines(view.history) : "No earlier messages."),
    section(
      "This message",
      [view.message, view.afterMessage.length ? entryLines(view.afterMessage) : ""]
        .filter(Boolean)
        .join("\n\n")
    )
  );
  if (view.sizes) blocks.push(section("Sizes", describeRequestSizes(view.sizes)));
  return blocks.join("\n\n");
}
