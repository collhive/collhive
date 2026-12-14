import type { FileActions, TurnFile } from "@collhive/chat-core";
import FileDownloadChip from "./FileDownloadChip";

interface Props {
  files: TurnFile[] | undefined;
  actions?: FileActions;
  label: string;
}

/** The files of a message as download chips (reply files, or a user's sandbox-only uploads). */
export default function TurnFileList({ files, actions, label }: Props) {
  if (!files || files.length === 0) return null;
  return (
    <ul
      aria-label={label}
      style={{
        listStyle: "none",
        margin: "8px 0 0",
        padding: 0,
        display: "flex",
        flexWrap: "wrap",
        gap: 8,
      }}
    >
      {files.map((f) => (
        <li key={f.id}>
          <FileDownloadChip file={f} actions={actions} />
        </li>
      ))}
    </ul>
  );
}
