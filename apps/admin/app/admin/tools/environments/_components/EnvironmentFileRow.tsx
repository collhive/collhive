"use client";

import { Input } from "@/app/admin/_components/Input";
import { Select } from "@/app/admin/_components/Select";
import { type FileDraft, STRIP_CHOICES } from "@/lib/environmentFiles";
import type { EnvironmentErrors } from "@/lib/executionEnvironments";
import { CheckboxField } from "./CheckboxField";

/**
 * One pinned build-time file: its https address, SHA-256, path in the image, and
 * whether to unpack it (with how many leading folders to drop). Each field shows its own error
 * (a client check, or the server's `files[j].url` / `.sha256` / `.path` refusal) under it.
 */
export function EnvironmentFileRow({
  file,
  index,
  errors,
  disabled,
  onChange,
}: {
  file: FileDraft;
  index: number;
  errors: EnvironmentErrors;
  disabled?: boolean;
  onChange: (patch: Partial<FileDraft>) => void;
}) {
  const at = `files[${index}]`;
  const n = index + 1;
  return (
    <fieldset
      className="flex min-w-0 flex-col gap-2 border-0 p-0"
      data-agent-id={`environment-file-${index}`}
    >
      <legend className="sr-only">File {n}</legend>
      <Input
        id={`environment-file-${index}-url`}
        label={`File ${n} URL`}
        value={file.url}
        placeholder="https://"
        className="font-mono"
        spellCheck={false}
        autoComplete="off"
        error={errors[`${at}.url`]}
        disabled={disabled}
        onChange={(e) => onChange({ url: e.target.value })}
      />
      <Input
        id={`environment-file-${index}-sha256`}
        label={`File ${n} SHA-256`}
        value={file.sha256}
        className="font-mono"
        spellCheck={false}
        autoComplete="off"
        helper="`sha256sum <file>` prints it"
        error={errors[`${at}.sha256`]}
        disabled={disabled}
        onChange={(e) => onChange({ sha256: e.target.value })}
      />
      <Input
        id={`environment-file-${index}-path`}
        label={`File ${n} path in the image`}
        value={file.path}
        placeholder="/opt/<name>"
        className="font-mono"
        spellCheck={false}
        autoComplete="off"
        error={errors[`${at}.path`]}
        disabled={disabled}
        onChange={(e) => onChange({ path: e.target.value })}
      />
      <CheckboxField
        id={`environment-file-${index}-unpack`}
        label="Unpack (zip or tar archive) into this folder"
        checked={file.unpack}
        error={errors[`${at}.unpack`]}
        disabled={disabled}
        onChange={(unpack) =>
          onChange({ unpack, stripComponents: unpack ? file.stripComponents : 0 })
        }
      />
      {file.unpack && (
        <Select
          id={`environment-file-${index}-strip`}
          label={`File ${n} leading folders to drop`}
          value={String(file.stripComponents)}
          helper="Like tar --strip-components: 1 drops an archive's single top folder."
          error={errors[`${at}.strip_components`]}
          disabled={disabled}
          onChange={(e) => onChange({ stripComponents: Number(e.target.value) })}
        >
          {STRIP_CHOICES.map((choice) => (
            <option key={choice} value={String(choice)}>
              {choice}
            </option>
          ))}
        </Select>
      )}
    </fieldset>
  );
}
