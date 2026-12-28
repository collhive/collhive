"use client";

import { Card } from "@/app/admin/_components/Card";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import { type DaemonDraft, ENVIRONMENT_MAX_DAEMONS, newDaemon } from "@/lib/environmentDaemons";
import {
  type EnvironmentDraft,
  type EnvironmentErrors,
  listErrorId,
} from "@/lib/executionEnvironments";
import { EnvironmentDaemonRow } from "./EnvironmentDaemonRow";

/**
 * The "Daemons" card: background processes started with every session's sandbox (a headless
 * browser, a local database), kept up between tool calls and stopped with the session. Each
 * session has its own, so one may hold that employee's state. Stopping a running command restarts
 * them (their state is lost); a command that times out leaves them alone.
 */
export function EnvironmentDaemonsCard({
  draft,
  errors,
  onChange,
}: {
  draft: EnvironmentDraft;
  errors: EnvironmentErrors;
  onChange: (patch: Partial<EnvironmentDraft>) => void;
}) {
  return (
    <Card header={{ title: "Daemons" }}>
      <div className="flex flex-col gap-2" data-agent-id="environment-daemons">
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Long-running processes started with each session's sandbox, kept up between tool calls and
          stopped with the session. Tools reach them on localhost. Each session has its own, so one
          may hold that employee's state (sign-ins, open pages). When an employee stops a running
          command the daemons restart and that state is lost; a command that times out leaves them
          running. Their memory and processes count inside the sandbox's own: at least 256 MiB and
          64 processes must stay free for commands. Saving a change rebuilds the image. At most{" "}
          {ENVIRONMENT_MAX_DAEMONS}.
        </p>
        {errors.daemons && (
          <p
            id={listErrorId("daemons")}
            role="alert"
            className="text-xs"
            style={{ color: "var(--color-error)" }}
          >
            {errors.daemons}
          </p>
        )}
        <OrderedListEditor<DaemonDraft>
          aria-label="Daemons"
          items={draft.daemons}
          onChange={(daemons) => onChange({ daemons })}
          getKey={(d) => d.key}
          itemLabel={(_d, j) => `Daemon ${j + 1}`}
          createItem={
            draft.daemons.length >= ENVIRONMENT_MAX_DAEMONS ? undefined : () => newDaemon()
          }
          reorderable={false}
          addLabel="Add daemon"
          emptyMessage="No daemons."
          renderItem={(d, j) => (
            <EnvironmentDaemonRow
              daemon={d}
              index={j}
              errors={errors}
              onChange={(patch) =>
                onChange({
                  daemons: draft.daemons.map((g) => (g.key === d.key ? { ...g, ...patch } : g)),
                })
              }
            />
          )}
        />
      </div>
    </Card>
  );
}
