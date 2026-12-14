"use client";

import { Input } from "@/app/admin/_components/Input";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import {
  ENVIRONMENT_MAX_PACKAGES,
  type EnvironmentErrors,
  listErrorId,
  newPackage,
  type PackageDraft,
} from "@/lib/executionEnvironments";
import { anchorProps } from "./anchorProps";

/** An apt package the build adds on its own, and why. */
export interface AutomaticPackage {
  name: string;
  reason: string;
}

/**
 * The environment's apt packages — an editable list on the shared
 * `OrderedListEditor`. Each row is one Debian package name; its error
 * (client check or a server `packages[j]` refusal) shows under it.
 */
export function PackagesEditor({
  packages,
  onChange,
  errors,
  disabled,
  automatic = [],
}: {
  /** The prerequisites of a checked Python / Node.js box, listed read-only. */
  automatic?: AutomaticPackage[];
  packages: PackageDraft[];
  onChange: (packages: PackageDraft[]) => void;
  errors: EnvironmentErrors;
  disabled?: boolean;
}) {
  return (
    <div className="flex flex-col gap-2" data-agent-id="environment-packages">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Debian packages installed into the image with apt (at most {ENVIRONMENT_MAX_PACKAGES}). The
        base image must be apt-based.
      </p>
      {automatic.length > 0 && (
        <ul
          className="flex flex-col gap-0.5 text-xs"
          data-testid="environment-automatic-packages"
          aria-label="Packages added automatically"
          style={{ color: "var(--color-text-muted)" }}
        >
          {automatic.map((a) => (
            <li key={a.name}>
              <span className="font-mono" style={{ color: "var(--color-text-primary)" }}>
                {a.name}
              </span>{" "}
              - {a.reason}
            </li>
          ))}
        </ul>
      )}
      {errors.packages && (
        <p
          id={listErrorId("packages")}
          role="alert"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {errors.packages}
        </p>
      )}
      <OrderedListEditor
        aria-label="Packages"
        items={packages}
        onChange={onChange}
        getKey={(p) => p.key}
        itemLabel={(p, j) => p.value || `package ${j + 1}`}
        createItem={() => newPackage()}
        addLabel="Add package"
        emptyMessage="No extra packages: the base image is used as it is."
        disabled={disabled}
        renderItem={(p, j) => (
          <Input
            id={`environment-package-${j}`}
            label={`Package ${j + 1}`}
            value={p.value}
            placeholder="python3"
            spellCheck={false}
            autoComplete="off"
            error={errors[`packages[${j}]`]}
            // The package-count error is reached through the first row.
            {...anchorProps(
              `environment-package-${j}`,
              errors[`packages[${j}]`],
              j === 0 && errors.packages ? listErrorId("packages") : undefined
            )}
            disabled={disabled}
            onChange={(e) =>
              onChange(packages.map((q) => (q.key === p.key ? { ...q, value: e.target.value } : q)))
            }
          />
        )}
      />
    </div>
  );
}
