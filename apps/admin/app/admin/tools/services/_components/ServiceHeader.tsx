"use client";

import type { ServiceResponse } from "@collhive/types";
import { Download, UploadCloud } from "lucide-react";
import { Btn } from "@/app/admin/_components/Btn";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { publishCheck, runtimeLabel, versionLabel } from "@/lib/services";

/**
 * The service page's header: the name, the language, what employees call
 * right now (the published version, or "not published") and the primary
 * Publish button for the draft. Publish is disabled, with the reason as its
 * title, while the draft has not succeeded or is already the published one.
 * `notice` is the page's stale-edits note.
 */
export function ServiceHeader({
  service,
  onPublish,
  onExport,
  notice,
}: {
  service: ServiceResponse;
  onPublish: () => void;
  /** Opens the Export definition panel. */
  onExport: () => void;
  notice?: React.ReactNode;
}) {
  const published = service.published_revision;
  const check = publishCheck(service);
  const draft = service.draft_revision;
  return (
    <PageHeader
      title={service.display_name}
      description={
        <span className="flex flex-col gap-1">
          <span className="flex flex-wrap items-center gap-2">
            <Pill variant="muted">{runtimeLabel(service.runtime)}</Pill>
            {published ? (
              <span data-testid="service-publish-state">
                Published: {versionLabel(published.number)}
                {service.published_at && (
                  <span
                    title={new Date(service.published_at).toLocaleString()}
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    {" "}
                    ({relativeTime(service.published_at)})
                  </span>
                )}
              </span>
            ) : (
              <span data-testid="service-publish-state">
                Not published - employees cannot use this service yet
              </span>
            )}
            {published && service.has_unpublished_changes && (
              <Pill variant="warn">Unpublished changes</Pill>
            )}
            {!service.enabled && <Pill variant="error">Disabled</Pill>}
          </span>
          {notice}
        </span>
      }
      actions={
        <>
          <Btn
            variant="secondary"
            data-agent-id="btn-export-definition"
            icon={<Download size={13} />}
            onClick={onExport}
          >
            Export definition
          </Btn>
          <Btn
            data-agent-id="btn-publish-service"
            icon={<UploadCloud size={13} />}
            disabled={!check.ok}
            title={check.ok && draft ? `Publish version ${draft.number}` : check.reason}
            onClick={onPublish}
          >
            Publish
          </Btn>
        </>
      }
    />
  );
}
