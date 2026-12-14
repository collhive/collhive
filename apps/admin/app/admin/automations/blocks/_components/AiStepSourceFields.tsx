"use client";

import type { BackendSchemasSkillsSkillResponse } from "@collhive/types";
import { Check } from "lucide-react";
import { useState } from "react";

export type AiStepSourceValue = "library_skill" | "free_prompt" | "";

const labelClass = "mb-1.5 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-secondary)" };
const captionStyle = { color: "var(--color-text-muted)" };
const textareaClass =
  "w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none";
const textareaStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
  resize: "vertical" as const,
  minHeight: "96px",
};

/** `"accounts.list · invoices.status"` — the skill's declared tool names, in
 * declaration order, joined with a middle dot. Empty when a skill declares no tools (a tool-less skill
 * that answers from its instructions) — the caller renders "no tools". */
function toolTags(skill: BackendSchemasSkillsSkillResponse): string {
  return skill.tools.map((t) => t.mcp_tool).join(" · ");
}

function matchesQuery(skill: BackendSchemasSkillsSkillResponse, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (skill.display_name.toLowerCase().includes(q)) return true;
  return skill.tools.some((t) => t.mcp_tool.toLowerCase().includes(q));
}

/**
 * The ai_step "Source" section — a Library-skill/Free-prompt toggle plus the
 * mode-specific body. Replaces the earlier stopgap plain
 * `<select>` pair in the old `BlockFormModal` with the real picker: a search
 * box matching a skill's display name OR any of its declared tool names, and
 * (in free-prompt mode) the prompt textarea + the static "Input · context
 * envelope" explainer block.
 *
 * `skills` is the full admin skill catalog (`GET /api/admin/skills` — no new
 * endpoint needed) — filtering happens client-side
 * since the catalog is admin-wide and typically small.
 */
export function AiStepSourceFields({
  source,
  onSourceChange,
  sourceSkillId,
  onSourceSkillIdChange,
  promptTemplate,
  onPromptTemplateChange,
  skills,
}: {
  source: AiStepSourceValue;
  onSourceChange: (source: "library_skill" | "free_prompt") => void;
  sourceSkillId: string;
  onSourceSkillIdChange: (id: string) => void;
  promptTemplate: string;
  onPromptTemplateChange: (value: string) => void;
  skills: BackendSchemasSkillsSkillResponse[];
}) {
  const [query, setQuery] = useState("");
  const filtered = skills.filter((s) => matchesQuery(s, query));

  return (
    <div className="space-y-4">
      <div>
        <span className={labelClass} style={labelStyle}>
          Source
        </span>
        <div
          className="mb-1.5 inline-flex items-center gap-0.5 rounded-none border p-0.5"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <button
            type="button"
            data-agent-id="btn-source-library-skill"
            onClick={() => onSourceChange("library_skill")}
            className="rounded-none px-3.5 py-1.5 text-xs font-semibold"
            style={
              source === "library_skill"
                ? { background: "var(--color-warm-authority)", color: "var(--color-on-accent)" }
                : { color: "var(--color-text-secondary)" }
            }
          >
            Library skill
          </button>
          <button
            type="button"
            data-agent-id="btn-source-free-prompt"
            onClick={() => onSourceChange("free_prompt")}
            className="rounded-none px-3.5 py-1.5 text-xs font-semibold"
            style={
              source === "free_prompt"
                ? { background: "var(--color-warm-authority)", color: "var(--color-on-accent)" }
                : { color: "var(--color-text-secondary)" }
            }
          >
            Free prompt
          </button>
        </div>
        <p className="text-[11px] leading-relaxed" style={captionStyle}>
          The block&apos;s default source — each step in the composer can override it.
        </p>
      </div>

      {source === "library_skill" && (
        <div>
          <span className={labelClass} style={labelStyle}>
            Skill
          </span>
          <div
            className="overflow-hidden rounded-none border"
            style={{ borderColor: "var(--color-border-dark)" }}
          >
            <input
              type="text"
              data-agent-id="input-source-skill-search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search by skill or tool…"
              className="w-full px-3.5 py-2.5 text-xs text-[var(--color-text-primary)] outline-none"
              style={{
                background: "transparent",
                borderBottom: "1px solid var(--color-border-dark)",
              }}
            />
            {filtered.length === 0 ? (
              <p className="px-3.5 py-3 text-xs" style={captionStyle}>
                No skill matches &quot;{query}&quot;.
              </p>
            ) : (
              filtered.map((s, i) => {
                const isSelected = s.id === sourceSkillId;
                return (
                  <button
                    key={s.id}
                    type="button"
                    data-agent-id={`source-skill-option-${s.id}`}
                    data-selected={isSelected}
                    onClick={() => onSourceSkillIdChange(s.id)}
                    className="block w-full px-3.5 py-2.5 text-left"
                    style={{
                      background: isSelected
                        ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
                        : "transparent",
                      borderBottom:
                        i < filtered.length - 1 ? "1px solid var(--color-border-dark)" : "none",
                    }}
                  >
                    <div className="flex items-center gap-2">
                      <span
                        className="flex-1 truncate text-[12.5px]"
                        style={{
                          color: isSelected
                            ? "var(--color-text-primary)"
                            : "var(--color-text-secondary)",
                        }}
                      >
                        {s.display_name}
                      </span>
                      {isSelected && (
                        <Check size={12} style={{ color: "var(--color-accent-text)" }} />
                      )}
                    </div>
                    <div className="mt-0.5 truncate font-mono text-[9.5px]" style={captionStyle}>
                      {toolTags(s) || "no tools"} — expects · {s.expects ? s.expects : "—"}
                    </div>
                  </button>
                );
              })
            )}
          </div>
          <p className="mt-1.5 text-[11px] leading-relaxed" style={captionStyle}>
            Any library skill. Its{" "}
            <span className="font-mono" style={{ color: "var(--color-text-secondary)" }}>
              expects
            </span>{" "}
            hint is checked in the composer against what upstream steps supply.
          </p>
        </div>
      )}

      {source === "free_prompt" && (
        <>
          <div>
            <label className={labelClass} style={labelStyle} htmlFor="form-block-prompt-template">
              Prompt
            </label>
            <textarea
              id="form-block-prompt-template"
              data-agent-id="form-block-prompt-template"
              className={textareaClass}
              style={textareaStyle}
              value={promptTemplate}
              onChange={(e) => onPromptTemplateChange(e.target.value)}
              placeholder="Read the accounts in the context and write a two-paragraph health summary…"
            />
            <p className="mt-1.5 text-[11px] leading-relaxed" style={captionStyle}>
              A free prompt runs with{" "}
              <span className="font-semibold" style={{ color: "var(--color-text-secondary)" }}>
                no tools
              </span>{" "}
              — a pure model step (summarise, draft, decide) over the context envelope. Needs tools?
              Use a library skill — tool access only ever flows through skills.
            </p>
          </div>

          <div>
            <span className={labelClass} style={labelStyle}>
              Input
            </span>
            <div
              className="rounded-none border px-4 py-3.5"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <div className="flex items-center gap-2.5">
                {/* --pill-wash-info, not a
                    literal color-mix — same same-hue-wash contrast bug as
                    BlockForm.tsx's "trigger" kind badge; measured failing
                    at 4.15:1 in light. */}
                <span
                  className="rounded-none px-2 py-0.5 font-mono text-[10px]"
                  style={{
                    color: "var(--color-info)",
                    background: "var(--pill-wash-info)",
                  }}
                >
                  context envelope
                </span>
                <span className="text-[11px]" style={captionStyle}>
                  trigger payload + prior step outputs — no typed binding
                </span>
              </div>
              <p className="mt-2 text-[11px] leading-relaxed" style={captionStyle}>
                The step runs against whatever the envelope carries, the way it runs against a chat
                turn — an email trigger&apos;s attachment arrives here as a file would in chat.
              </p>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
