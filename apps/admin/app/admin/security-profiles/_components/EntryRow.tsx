"use client";

import { X } from "lucide-react";
import { Btn } from "../../_components/Btn";
import { SegmentedControl } from "../../_components/SegmentedControl";
import type { Effect } from "../_lib/profileDraft";
import { EFFECT_OPTIONS } from "../_lib/profileDraft";

/**
 * One entry of a security profile's server, tool or skill list: its label,
 * an optional marker (e.g. "not in manifest"), an Allow/Deny toggle and a
 * Remove button.
 */
export function EntryRow({
  label,
  marker,
  effect,
  onEffectChange,
  onRemove,
  agentId,
}: {
  label: React.ReactNode;
  marker?: React.ReactNode;
  effect: Effect;
  onEffectChange: (effect: Effect) => void;
  onRemove: () => void;
  agentId: string;
}) {
  const text = typeof label === "string" ? label : "entry";
  return (
    <li
      className="flex items-center justify-between gap-3 border-t py-2 text-sm"
      style={{ borderColor: "var(--color-border-dark)" }}
      data-agent-id={agentId}
    >
      <span className="inline-flex min-w-0 items-center gap-2">
        <span className="truncate" style={{ color: "var(--color-text-primary)" }}>
          {label}
        </span>
        {marker}
      </span>
      <span className="inline-flex items-center gap-2">
        <SegmentedControl
          aria-label={`Effect for ${text}`}
          options={EFFECT_OPTIONS}
          value={effect}
          onChange={onEffectChange}
        />
        <Btn
          variant="ghost"
          size="sm"
          aria-label={`Remove ${text}`}
          data-agent-id={`${agentId}-remove`}
          onClick={onRemove}
        >
          <X size={13} />
        </Btn>
      </span>
    </li>
  );
}
