"use client";

import type { ServiceResponse } from "@collhive/types";
import { Trash2, TriangleAlert } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import {
  measuredAgoText,
  SERVICE_STORAGE_MB_MAX,
  SERVICE_STORAGE_MB_MIN,
  type ServiceErrors,
  type ServiceSettingsDraft,
  storageBytesText,
  storageUsedPercent,
} from "@/lib/services";
import { DeleteServiceStorageModal } from "./DeleteServiceStorageModal";

const MUTED = { color: "var(--color-text-muted)" } as const;

/**
 * The Settings tab's "Storage" card: the service's persistent data folder. The switch and the
 * size (MB) are part of the tab's own save; usage, the "full" state and the delete action
 * are what the runner last reported (`storage_*` on the service), read-only. A full folder is
 * read-only for the service's calls: they still run and can read it, but a write fails.
 * "Delete stored data" asks first and says how much is stored; it stops the service's warm
 * containers and the next call starts with an empty folder. Turning storage off keeps the data.
 */
export function ServiceStorageCard({
  service,
  draft,
  errors,
  onChange,
  onDeleted,
  now,
}: {
  service: ServiceResponse;
  draft: ServiceSettingsDraft;
  errors: ServiceErrors;
  onChange: (patch: Partial<ServiceSettingsDraft>) => void;
  onDeleted: (service: ServiceResponse) => void;
  /** For the "measured N min ago" text; tests pass a fixed time. */
  now?: number;
}) {
  const [deleting, setDeleting] = useState(false);
  const used = service.storage_used_bytes ?? null;
  const limitMb = service.storage_size_mb ?? 0;
  const measured = service.storage_measured_at ?? null;
  const hasData = used !== null && used > 0;
  const percent = used === null ? 0 : storageUsedPercent(used, limitMb);
  const full = service.storage_locked === true;
  // Storage is on but the published version cannot remove a deleted employee's data itself.
  const pendingForgets = service.pending_forget_jobs ?? 0;
  const parkedForgets = service.forget_jobs_without_hook ?? 0;
  const keepsDeletedData =
    service.storage_enabled === true && service.forget_user_hook !== true && parkedForgets === 0;

  return (
    <Card header={{ title: "Storage" }}>
      <div className="flex flex-col gap-4" data-testid="service-storage">
        <div className="flex flex-col gap-1">
          <Toggle
            id="service-storage-enabled"
            label="Persistent data folder"
            checked={draft.storageEnabled}
            onChange={(storageEnabled) => onChange({ storageEnabled })}
          />
          <p className="text-xs" style={MUTED}>
            Gives the service a folder that keeps its files between calls, versions and restarts.
            One folder for the whole service, shared by every employee&apos;s calls. Turning it off
            keeps the data until you delete it.
          </p>
        </div>
        <div className="grid gap-4 md:grid-cols-2">
          <Input
            id="service-storage-size"
            label="Size (MB)"
            inputMode="numeric"
            value={draft.storageSize}
            helper={`${SERVICE_STORAGE_MB_MIN} to ${SERVICE_STORAGE_MB_MAX}. When the folder holds more, it becomes read-only for the service's calls.`}
            error={errors.storage_size_mb}
            onChange={(e) => onChange({ storageSize: e.target.value })}
          />
        </div>
        {(service.storage_enabled || measured !== null) && (
          <div className="flex flex-col gap-1" data-testid="service-storage-usage">
            <meter
              className="sr-only"
              aria-label="Storage used"
              min={0}
              max={100}
              value={percent}
            />
            <div
              aria-hidden="true"
              className="h-2 w-full border"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <div
                className="h-full"
                style={{
                  width: `${percent}%`,
                  background: full ? "var(--color-error)" : "var(--color-accent)",
                }}
              />
            </div>
            <p className="text-xs" style={MUTED} data-testid="service-storage-usage-text">
              {used === null || measured === null
                ? `Not measured yet. Limit ${limitMb} MB.`
                : `${storageBytesText(used)} of ${limitMb} MB used · ${measuredAgoText(measured, now)}`}
            </p>
          </div>
        )}
        {full && (
          <p
            role="alert"
            data-testid="service-storage-full"
            className="flex items-start gap-1.5 border px-3 py-2 text-xs"
            style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
          >
            <TriangleAlert
              size={13}
              className="mt-px shrink-0"
              style={{ color: "var(--color-warning)" }}
            />
            <span>
              Storage is full: the service can read its data but not write. Raise the size or delete
              stored data.
            </span>
          </p>
        )}
        {keepsDeletedData && (
          <p
            role="note"
            data-testid="service-storage-no-forget-hook"
            className="flex items-start gap-1.5 border px-3 py-2 text-xs"
            style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
          >
            <TriangleAlert
              size={13}
              className="mt-px shrink-0"
              style={{ color: "var(--color-warning)" }}
            />
            <span>
              This service does not delete a removed employee&apos;s data. Data of deleted employees
              stays in its storage until you delete it.
            </span>
          </p>
        )}
        {parkedForgets > 0 && (
          <p
            role="alert"
            data-testid="service-storage-forget-parked"
            className="flex items-start gap-1.5 border px-3 py-2 text-xs"
            style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
          >
            <TriangleAlert
              size={13}
              className="mt-px shrink-0"
              style={{ color: "var(--color-warning)" }}
            />
            <span>
              The published version has no forget_user hook: {parkedForgets}{" "}
              {parkedForgets === 1 ? "deletion" : "deletions"} of removed employees&apos; data
              cannot run. Publish a version with the hook, or delete the stored data.
            </span>
          </p>
        )}
        {pendingForgets > 0 && (
          <p
            role="alert"
            data-testid="service-storage-forget-pending"
            className="flex items-start gap-1.5 border px-3 py-2 text-xs"
            style={{ borderColor: "var(--color-warning)", color: "var(--color-text-primary)" }}
          >
            <TriangleAlert
              size={13}
              className="mt-px shrink-0"
              style={{ color: "var(--color-warning)" }}
            />
            <span>
              {pendingForgets} {pendingForgets === 1 ? "deletion" : "deletions"} of removed
              employees&apos; data {pendingForgets === 1 ? "is" : "are"} pending (last error:{" "}
              {service.forget_user_last_error ?? "none recorded"}). They are retried until they
              succeed.
            </span>
          </p>
        )}
        <div className="flex items-center justify-between gap-4">
          <p className="text-xs" style={MUTED}>
            Deleting the stored data cannot be undone. The service starts again with an empty
            folder.
          </p>
          <Btn
            variant="danger"
            icon={<Trash2 size={13} />}
            data-agent-id="btn-delete-service-storage"
            disabled={!hasData && used !== null}
            onClick={() => setDeleting(true)}
          >
            Delete stored data
          </Btn>
        </div>
      </div>
      {deleting && (
        <DeleteServiceStorageModal
          service={service}
          onClose={() => setDeleting(false)}
          onDeleted={(updated) => {
            setDeleting(false);
            onDeleted(updated);
          }}
        />
      )}
    </Card>
  );
}
