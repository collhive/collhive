"use client";

import { Input } from "@/app/admin/_components/Input";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import { SegmentedControl } from "@/app/admin/_components/SegmentedControl";
import {
  type EnvironmentDraft,
  type EnvironmentErrors,
  listErrorId,
  newPackage,
} from "@/lib/executionEnvironments";
import { checkSiteEntry, ENVIRONMENT_MAX_SITES } from "@/lib/networkAllowlist";
import { anchorProps } from "./anchorProps";

/** The note under "Internet access" (egress): what it allows. */
export const INTERNET_ACCESS_NOTE =
  "Through CollHive's egress proxy: public addresses on ports 80 and 443 only.";

/** What the list may hold, and when it applies. */
export const SITES_HELP =
  "Only these sites can be reached. A host name (portal.example.com) allows that name; " +
  "*.example.com allows any one name in front of example.com (cdn.example.com, not " +
  "a.b.example.com and not example.com itself). No ports and no IP addresses. A page often " +
  "loads fonts or scripts from other sites: the Blocked sites card shows what was refused.";

export const SITES_NEXT_SESSION_NOTE =
  "A change applies to the next sandbox; a sandbox that is already running keeps the sites it started with.";

type Mode = "off" | "public" | "sites";

const OPTIONS: readonly { value: Mode; label: string }[] = [
  { value: "off", label: "Off" },
  { value: "public", label: "Public web" },
  { value: "sites", label: "Only these sites" },
];

function modeOf(draft: EnvironmentDraft): Mode {
  if (!draft.internetAccess) return "off";
  return draft.sitesOnly ? "sites" : "public";
}

/**
 * A workspace's internet access, three states: off, the whole public web, or only a list of sites
 * (host names, `*.host` for one name in front). The list is edited here and checked as it is
 * typed with the server's own rule; the server checks again.
 */
export function InternetAccessField({
  draft,
  errors,
  onChange,
}: {
  draft: EnvironmentDraft;
  errors: EnvironmentErrors;
  onChange: (
    patch: Partial<Pick<EnvironmentDraft, "internetAccess" | "sitesOnly" | "sites">>
  ) => void;
}) {
  const mode = modeOf(draft);
  return (
    <div className="flex flex-col gap-2" data-agent-id="environment-internet-access">
      <span className="text-sm" style={{ color: "var(--color-text-primary)" }}>
        Internet access
      </span>
      <SegmentedControl<Mode>
        aria-label="Internet access"
        options={OPTIONS}
        value={mode}
        onChange={(next) =>
          onChange({
            internetAccess: next !== "off",
            sitesOnly: next === "sites",
            // The first time the list is chosen, one empty row to type in.
            ...(next === "sites" && draft.sites.length === 0 ? { sites: [newPackage()] } : {}),
          })
        }
      />
      <p
        className="text-xs"
        data-testid="environment-internet-note"
        style={{ color: "var(--color-text-muted)" }}
      >
        {INTERNET_ACCESS_NOTE}
      </p>
      {mode === "sites" && (
        <div className="flex flex-col gap-2" data-testid="environment-sites">
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {SITES_HELP} At most {ENVIRONMENT_MAX_SITES}.
          </p>
          <p
            className="text-xs"
            data-testid="environment-sites-note"
            style={{ color: "var(--color-text-muted)" }}
          >
            {SITES_NEXT_SESSION_NOTE}
          </p>
          {errors.network_allowlist && (
            <p
              id={listErrorId("network_allowlist")}
              role="alert"
              className="text-xs"
              style={{ color: "var(--color-error)" }}
            >
              {errors.network_allowlist}
            </p>
          )}
          <OrderedListEditor
            aria-label="Sites"
            items={draft.sites}
            onChange={(sites) => onChange({ sites })}
            getKey={(s) => s.key}
            itemLabel={(s, j) => s.value || `site ${j + 1}`}
            createItem={() => newPackage()}
            addLabel="Add site"
            emptyMessage="No sites yet."
            renderItem={(s, j) => {
              const typed = s.value.trim() ? checkSiteEntry(s.value).error : undefined;
              const error = errors[`network_allowlist[${j}]`] ?? typed;
              return (
                <Input
                  id={`environment-site-${j}`}
                  label={`Site ${j + 1}`}
                  value={s.value}
                  placeholder="portal.example.com"
                  spellCheck={false}
                  autoComplete="off"
                  error={error}
                  {...anchorProps(
                    `environment-site-${j}`,
                    error,
                    j === 0 && errors.network_allowlist
                      ? listErrorId("network_allowlist")
                      : undefined
                  )}
                  onChange={(e) =>
                    onChange({
                      sites: draft.sites.map((t) =>
                        t.key === s.key ? { ...t, value: e.target.value } : t
                      ),
                    })
                  }
                />
              );
            }}
          />
        </div>
      )}
    </div>
  );
}
