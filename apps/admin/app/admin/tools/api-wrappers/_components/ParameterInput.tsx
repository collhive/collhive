"use client";

const inputCls =
  "w-full rounded-none border bg-transparent px-2 py-1.5 text-xs text-[var(--color-text-primary)] outline-none placeholder:text-[var(--color-text-muted)]";
const inputStyle = { borderColor: "var(--color-border-dark)" };
const labelCls = "block text-xs font-medium mb-0.5";

export function ParameterInput({
  name,
  type,
  description,
  required,
  value,
  onChange,
}: {
  name: string;
  type: string;
  description: string;
  required: boolean;
  value: unknown;
  onChange: (v: unknown) => void;
}) {
  const placeholder = required ? `${name} (required)` : name;

  if (type === "boolean") {
    return (
      <div className="flex items-center gap-2">
        <input
          type="checkbox"
          id={`param-${name}`}
          checked={Boolean(value)}
          onChange={(e) => onChange(e.target.checked)}
          className="cursor-pointer"
        />
        <label htmlFor={`param-${name}`} className="text-xs text-[var(--color-text-primary)]">
          {name}
          {required && <span style={{ color: "var(--color-error)" }}> *</span>}
          {description && (
            <span className="ml-1" style={{ color: "var(--color-text-muted)" }}>
              — {description}
            </span>
          )}
        </label>
      </div>
    );
  }

  if (type === "integer" || type === "number") {
    return (
      <div>
        <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
          {name}
          {required && <span style={{ color: "var(--color-error)" }}> *</span>}
          {description && <span className="ml-1 font-normal opacity-60"> — {description}</span>}
        </p>
        <input
          type="number"
          value={value === undefined || value === null ? "" : String(value)}
          onChange={(e) => onChange(e.target.value === "" ? undefined : Number(e.target.value))}
          placeholder={placeholder}
          className={inputCls}
          style={inputStyle}
        />
      </div>
    );
  }

  if (type === "object" || type === "array") {
    return (
      <div>
        <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
          {name}
          {required && <span style={{ color: "var(--color-error)" }}> *</span>}
          <span className="ml-1 font-normal opacity-60">({type}, JSON)</span>
          {description && <span className="ml-1 font-normal opacity-60"> — {description}</span>}
        </p>
        <textarea
          value={value === undefined ? "" : JSON.stringify(value, null, 2)}
          onChange={(e) => {
            try {
              onChange(JSON.parse(e.target.value));
            } catch {
              onChange(e.target.value);
            }
          }}
          placeholder={type === "array" ? "[]" : "{}"}
          rows={3}
          className="w-full rounded-none border bg-transparent px-2 py-1.5 font-mono text-xs text-[var(--color-text-primary)] outline-none placeholder:text-[var(--color-text-muted)]"
          style={inputStyle}
        />
      </div>
    );
  }

  return (
    <div>
      <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
        {name}
        {required && <span style={{ color: "var(--color-error)" }}> *</span>}
        {description && <span className="ml-1 font-normal opacity-60"> — {description}</span>}
      </p>
      <input
        type="text"
        value={value === undefined || value === null ? "" : String(value)}
        onChange={(e) => onChange(e.target.value || undefined)}
        placeholder={placeholder}
        className={inputCls}
        style={inputStyle}
      />
    </div>
  );
}
