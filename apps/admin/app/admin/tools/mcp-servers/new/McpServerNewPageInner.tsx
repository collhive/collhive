"use client";

import type { LocalMcpServerResponse, McpServerResponse } from "@collhive/types";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { LocalServerForm } from "@/app/admin/tools/local-mcp-servers/_components/LocalServerForm";
import { WrapperCreateView } from "@/app/admin/tools/mcp-servers/_components/WrapperCreateView";
import { useAdminFeatures } from "@/hooks/useAdminFeatures";
import { NativeServerForm } from "../_components/NativeServerForm";
import { AfterRegisterCard } from "./_components/AfterRegisterCard";
import { KindCard } from "./_components/KindCard";

type Kind = "native_mcp" | "local" | "wrapper";

/**
 * The "Add server" flow, now a route page — replaces
 * `AddServerModal` + `AddServerKindPicker` (the shipped two-step
 * `McpServersPageInner` flow, which swapped the whole detail pane into a
 * kind-specific create view). The three kind cards stay visible above the form instead of
 * disappearing once picked, so the choice is still legible; the page
 * header is the shared `PageHeader` primitive
 * (this file used to hand-roll a breadcrumb + `<h1>` + `<p>`).
 *
 * Native's own fields (Name/Base URL, `NativeServerForm`) are shown
 * alongside the design's own "After you register" card. Authentication is
 * not chosen here: registering redirects to
 * `/admin/tools/mcp-servers?server=<id>`, which opens that server's Edit panel,
 * where its Authentication section sets it. Local (`LocalServerForm`) and API Wrapper
 * (`WrapperCreateView`, its own two-step OpenAPI/manual picker, reused
 * with `embedded` — see below) render their own real, larger field sets
 * below the cards when selected — not part of the original design, which showed only the
 * common fields.
 *
 * **The save bar's note** ("Nothing is created until you press
 * Register.") is `StickySaveBar` in `mode="create"` with BOTH
 * `onSave`/`onCancel` omitted (hand-rolled before that
 * mode was added; a SINGLE page-level action never
 * fit here): this route has THREE
 * different forms with three genuinely different submit shapes (a
 * single click for Native/Local, a multi-step picker for API Wrapper),
 * so there is no ONE action for a shared bar's own button to trigger —
 * each kind's form keeps its own Register/Continue button, and this bar
 * surfaces only the note (`StickySaveBar` renders no buttons at all when
 * both handlers are omitted — see that primitive's own doc).
 */
export function McpServerNewPageInner() {
  const router = useRouter();
  const [kind, setKind] = useState<Kind>("native_mcp");
  // A local server runs on an employee's machine through the desktop app,
  // which is parked: the Local kind is offered only when the backend says so.
  const localOffered = useAdminFeatures()?.local_mcp_servers === true;

  function goToList(serverId?: string) {
    router.push(
      serverId ? `/admin/tools/mcp-servers?server=${serverId}` : "/admin/tools/mcp-servers"
    );
  }

  function handleNativeCreated(server: McpServerResponse) {
    goToList(server.id);
  }

  function handleLocalCreated(server: LocalMcpServerResponse) {
    goToList(server.id);
  }

  function handleWrapperCreated() {
    goToList();
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <div className="mx-auto w-full" style={{ maxWidth: 1180 }}>
          <PageHeader
            title="Add a server"
            description={
              localOffered
                ? "Connect a new MCP server, local process, or API wrapper."
                : "Connect a new MCP server or API wrapper."
            }
          />

          <div className="mb-6 flex flex-wrap gap-3">
            <KindCard
              kind="native_mcp"
              label="Native MCP"
              description="A server speaking the MCP protocol directly. Tools are discovered automatically."
              selected={kind === "native_mcp"}
              onSelect={() => setKind("native_mcp")}
            />
            {localOffered && (
              <KindCard
                kind="local"
                label="Local"
                description="A process CollHive launches and manages itself, with declared args and environment."
                selected={kind === "local"}
                onSelect={() => setKind("local")}
              />
            )}
            <KindCard
              kind="wrapper"
              label="API Wrapper"
              description="A plain REST API described by an OpenAPI spec, wrapped as MCP operations."
              selected={kind === "wrapper"}
              onSelect={() => setKind("wrapper")}
            />
          </div>

          {kind === "native_mcp" && (
            <div
              className="grid gap-6"
              style={{ gridTemplateColumns: "repeat(auto-fit, minmax(min(20rem, 100%), 1fr))" }}
            >
              <div className="max-w-md">
                <NativeServerForm onCreated={handleNativeCreated} onCancel={() => goToList()} />
              </div>
              <AfterRegisterCard />
            </div>
          )}

          {kind === "local" && localOffered && (
            <div className="max-w-lg">
              <LocalServerForm onCreated={handleLocalCreated} onCancel={() => goToList()} />
            </div>
          )}

          {kind === "wrapper" && (
            <div
              className="border"
              style={{ borderColor: "var(--color-border-dark)", minHeight: 420 }}
            >
              <WrapperCreateView
                embedded
                onCreated={handleWrapperCreated}
                onCancel={() => goToList()}
              />
            </div>
          )}
        </div>
      </div>

      <StickySaveBar mode="create" note="Nothing is created until you press Register." />
    </div>
  );
}
