"use client";

import { SandboxRefusalLink } from "./SandboxRefusalLink";

/** A refusal's message, with the runner link after it when the refusal names a runner. */
export function SandboxRefusalText({
  message,
  runnerId,
}: {
  message: string;
  runnerId: string | null;
}) {
  return (
    <>
      {message}
      {runnerId && (
        <>
          {" "}
          <SandboxRefusalLink runnerId={runnerId} />
        </>
      )}
    </>
  );
}
