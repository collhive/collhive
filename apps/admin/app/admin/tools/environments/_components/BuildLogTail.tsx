"use client";

import { ChevronDown, ChevronRight } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";

/**
 * A build's log tail (up to 64 KiB from the runner),
 * collapsed behind "Show log". Open, it is a bounded, scrollable mono
 * block scrolled to its end, where a failure's cause usually is.
 */
export function BuildLogTail({ log }: { log: string }) {
  const [open, setOpen] = useState(false);
  const logId = useId();
  const scrollRef = useRef<HTMLElement>(null);

  // Opened, or the log replaced while open (a rebuild): show its end.
  // biome-ignore lint/correctness/useExhaustiveDependencies: `log` is the trigger, read through the DOM.
  useEffect(() => {
    if (open && scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [open, log]);

  return (
    <div className="flex flex-col gap-2">
      <span>
        <Btn
          variant="ghost"
          size="sm"
          aria-expanded={open}
          aria-controls={logId}
          icon={open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          onClick={() => setOpen((o) => !o)}
        >
          {open ? "Hide log" : "Show log"}
        </Btn>
      </span>
      {open && (
        <section
          id={logId}
          ref={scrollRef}
          aria-label="Build log"
          // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard to be scrolled.
          tabIndex={0}
          className="max-h-64 overflow-auto rounded-none p-3"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
          }}
        >
          <pre
            data-testid="environment-build-log"
            className="whitespace-pre-wrap break-all font-mono text-[11px] leading-relaxed"
            style={{ color: "var(--color-text-secondary)" }}
          >
            {log}
          </pre>
        </section>
      )}
    </div>
  );
}
