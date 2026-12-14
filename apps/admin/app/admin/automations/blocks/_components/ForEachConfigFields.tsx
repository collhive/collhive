"use client";

// Config editor for a `for_each` block. The
// loop primitive's admin config carries only two knobs — a default per-run
// item cap (`config.default_item_cap`) and a hard safety ceiling
// (`caps.hard_ceiling`); the user binds the actual list to iterate (and an
// optional per-run item_cap override) in the STEP's params at compose time
// (see backend/automations/graph_runner.py's cap-resolution comment: R —
// `min(user item_cap ?? block default_item_cap, block hard_ceiling)`).
// Leaving either field blank here reproduces the engine's own never-raise
// fallback exactly (`DEFAULT_AUTOMATION_LOOP_ITEM_CAP=10` /
// `DEFAULT_AUTOMATION_LOOP_HARD_CEILING=100`, backend/constants.py) — shown
// below as placeholders, not pre-filled values, so an admin who leaves both
// blank gets byte-identical behaviour to the seeded "For Each" block
// (backend/db/seed.py, `config={"default_item_cap": 10}` /
// `caps={"hard_ceiling": 100}`).

const labelClass = "mb-1.5 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-muted)" };
const inputClass =
  "w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export type ForEachConfigValue = {
  defaultItemCap: string;
  hardCeiling: string;
};

export function ForEachConfigFields({
  value,
  onChange,
  error,
}: {
  value: ForEachConfigValue;
  onChange: (value: ForEachConfigValue) => void;
  error?: string | null;
}) {
  return (
    <div className="space-y-3">
      <div>
        <label
          className={labelClass}
          style={labelStyle}
          htmlFor="form-block-for-each-default-item-cap"
        >
          Default Item Cap (optional)
        </label>
        <input
          id="form-block-for-each-default-item-cap"
          data-agent-id="form-block-for-each-default-item-cap"
          className={inputClass}
          style={inputStyle}
          value={value.defaultItemCap}
          onChange={(e) => onChange({ ...value, defaultItemCap: e.target.value })}
          placeholder="10"
          inputMode="numeric"
        />
        <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Per-run iteration cap used when a composed automation doesn't set its own item_cap. Leave
          blank to use the engine's own fallback (10).
        </p>
      </div>
      <div>
        <label className={labelClass} style={labelStyle} htmlFor="form-block-for-each-hard-ceiling">
          Hard Ceiling (optional)
        </label>
        <input
          id="form-block-for-each-hard-ceiling"
          data-agent-id="form-block-for-each-hard-ceiling"
          className={inputClass}
          style={inputStyle}
          value={value.hardCeiling}
          onChange={(e) => onChange({ ...value, hardCeiling: e.target.value })}
          placeholder="100"
          inputMode="numeric"
        />
        <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Absolute safety ceiling — a composed automation's own item_cap can never exceed this.
          Leave blank to use the engine's own fallback (100).
        </p>
      </div>
      {error && (
        <p className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
