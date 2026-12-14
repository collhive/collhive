import type { DetailSectionData } from "./eventDetails";

/** One labelled section of the Event Details panel: a heading over label/value lines. */
export function DetailSection({ section }: { section: DetailSectionData }) {
  const headingId = `event-details-${section.title.toLowerCase().replace(/\W+/g, "-")}`;
  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-1">
      <h4
        id={headingId}
        className="text-xs font-medium uppercase tracking-wide"
        style={{ color: "var(--color-text-muted)" }}
      >
        {section.title}
      </h4>
      <dl className="grid grid-cols-[9rem_1fr] gap-x-3 gap-y-1 text-sm">
        {section.rows.map((row) => (
          <div key={row.label} className="contents">
            <dt style={{ color: "var(--color-text-secondary)" }}>{row.label}</dt>
            <dd
              className={
                row.mono ? "whitespace-pre-wrap break-all font-mono text-xs" : "break-words"
              }
              style={{ color: row.error ? "var(--color-error)" : "var(--color-text-primary)" }}
            >
              {row.value}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
