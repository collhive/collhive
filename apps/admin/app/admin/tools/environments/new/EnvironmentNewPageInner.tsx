"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { useClient } from "@/lib/client";
import { EMPTY_ENVIRONMENT_DRAFT } from "@/lib/executionEnvironments";
import { EnvironmentForm } from "../_components/EnvironmentForm";

/**
 * `/admin/tools/environments/new` — define a new execution environment. On success the admin lands on the new environment's edit
 * page, where its image and test status will live.
 */
export function EnvironmentNewPageInner() {
  const client = useClient();
  const router = useRouter();
  const [initial] = useState(EMPTY_ENVIRONMENT_DRAFT);

  return (
    <EnvironmentForm
      mode="create"
      initial={initial}
      header={
        <PageHeader
          title="New environment"
          description="A sandbox the persona's tools run in: a container image, its packages and the commands it exposes as tools."
        />
      }
      onCancel={() => router.push("/admin/tools/environments")}
      onSubmit={async (body) => {
        const created = await client.admin.createExecutionEnvironment(body);
        router.push(`/admin/tools/environments/${created.id}`);
        return undefined;
      }}
    />
  );
}
