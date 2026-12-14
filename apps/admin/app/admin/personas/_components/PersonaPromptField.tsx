"use client";

import { Textarea } from "@/app/admin/_components/Textarea";

/** Help text under the Prompt field — exported so tests assert the copy. */
export const PERSONA_PROMPT_HELP =
  "Tone, how this persona introduces itself, and house rules. Task instructions belong to skills.";

/**
 * The persona's Prompt field — shared by the
 * create page and the inline Edit panel. `personas.prompt` opens the
 * persona's system prompt, ahead of its skills' own instructions; empty
 * keeps the default framing.
 */
export function PersonaPromptField({
  id,
  value,
  onChange,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <Textarea
      label="Prompt"
      id={id}
      rows={4}
      helper={PERSONA_PROMPT_HELP}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder="You are Ada, the finance teammate. Keep answers short and friendly…"
    />
  );
}
