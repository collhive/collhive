"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import type { AdminGroupDeletePreview, AdminGroupListItem } from "@collhive/types";
import { Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { useConfirmAction } from "@/app/admin/_lib/useConfirmAction";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { apiErrorText } from "../_lib/apiErrorText";
import { deletePreviewLines } from "../_lib/deletePreviewLines";

/**
 * Confirm for deleting a group. It loads the delete preview
 * first and says, in plain words, what the members lose. If deleting would
 * leave the workspace with no admin, it says so and offers no delete.
 */
export function DeleteGroupModal({
  group,
  onClose,
  onDeleted,
}: {
  group: AdminGroupListItem;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const client = useClient();
  const [preview, setPreview] = useState<AdminGroupDeletePreview | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    client.admin
      .getGroupDeletePreview(group.id)
      .then((p) => {
        if (!cancelled) setPreview(p);
      })
      .catch((e) => {
        if (!cancelled)
          setLoadError(apiErrorText(e, "Could not check what deleting would change."));
      });
    return () => {
      cancelled = true;
    };
  }, [client, group.id]);

  const { busy, error, confirm } = useConfirmAction(() => client.admin.deleteGroup(group.id), {
    onSuccess: onDeleted,
    fallbackMessage: "Failed to delete the group",
    mapError: (e) => apiErrorText(e, "Failed to delete the group"),
  });

  const title = `Delete ${group.name}`;

  if (preview?.would_leave_no_admin) {
    return (
      <ConfirmModal
        title={title}
        description={
          <>
            <strong style={{ color: "var(--color-text-primary)" }}>{group.name}</strong> can't be
            deleted: its members are the only admins who can sign in, and deleting it would leave
            none. Make another user an admin first.
          </>
        }
        onCancel={onClose}
        footer={
          <Btn variant="ghost" size="sm" onClick={onClose}>
            Close
          </Btn>
        }
        maxWidth={420}
        showCloseButton
      />
    );
  }

  if (preview?.would_remove_own_admin) {
    return (
      <ConfirmModal
        title={title}
        description={
          <>
            You can't delete{" "}
            <strong style={{ color: "var(--color-text-primary)" }}>{group.name}</strong>: it is what
            makes you an admin, and deleting it would remove your own admin rights. Another admin
            has to delete it.
          </>
        }
        onCancel={onClose}
        footer={
          <Btn variant="ghost" size="sm" onClick={onClose}>
            Close
          </Btn>
        }
        maxWidth={420}
        showCloseButton
      />
    );
  }

  return (
    <ConfirmModal
      title={title}
      description={
        <>
          Delete <strong style={{ color: "var(--color-text-primary)" }}>{group.name}</strong>? Its
          members stay as users but lose what only this group gave them.
        </>
      }
      onCancel={onClose}
      onConfirm={confirm}
      confirmLabel="Delete"
      busyLabel="Deleting…"
      busy={busy}
      confirmDisabled={preview === null}
      variant="danger"
      maxWidth={420}
      showCloseButton
    >
      {loadError ? (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      ) : preview === null ? (
        <Loader2 size={14} className="animate-spin" aria-label="Checking what changes" />
      ) : (
        <ul
          aria-label="What deleting this group changes"
          className="flex list-disc flex-col gap-1 pl-4 text-sm"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {deletePreviewLines(preview).map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </ConfirmModal>
  );
}
