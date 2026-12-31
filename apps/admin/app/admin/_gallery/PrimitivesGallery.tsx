"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import { useState } from "react";
import { Btn } from "../_components/Btn";
import { Card } from "../_components/Card";
import { DataTable, type DataTableColumn } from "../_components/DataTable";
import { FilterRow } from "../_components/FilterRow";
import { InlineEditorBand } from "../_components/InlineEditorBand";
import { InlinePanel } from "../_components/InlinePanel";
import { InlineRevealBand } from "../_components/InlineRevealBand";
import { Input } from "../_components/Input";
import { MetricCard } from "../_components/MetricCard";
import { PageHeader } from "../_components/PageHeader";
import { Pill } from "../_components/Pill";
import { SegmentedControl } from "../_components/SegmentedControl";
import { Select } from "../_components/Select";
import { StickySaveBar } from "../_components/StickySaveBar";
import { Textarea } from "../_components/Textarea";

interface DemoUser {
  id: string;
  name: string;
  role: string;
}

const DEMO_ROWS: DemoUser[] = [
  { id: "u1", name: "Dana Whitfield", role: "Marketing" },
  { id: "u2", name: "Priya Nair", role: "Sales Team" },
];

const DEMO_COLUMNS: DataTableColumn<DemoUser>[] = [
  { key: "name", header: "User", sortable: true, render: (r) => r.name },
  { key: "role", header: "Role", render: (r) => r.role },
];

/**
 * Every primitive from `apps/admin/app/admin/_components/` in every
 * documented state — the render surface for `apps/admin/e2e/
 * primitives.spec.ts` (dimension/padding/radius measurements) and
 * for the existing `contrast.spec.ts` contrast walk (both themes).
 * Each section carries a stable `data-testid` region so the Playwright
 * specs can scope their queries instead of relying on accessible names
 * that repeat across sections (several sections render a "Save"/
 * "Cancel" pair). Not itself a page — `apps/admin/app/admin/gallery/
 * page.tsx` gates rendering this on `dev_auth_enabled` (see that file
 * for why the route lives OUTSIDE this `_gallery` directory).
 */
export function PrimitivesGallery() {
  const [segment, setSegment] = useState<"all" | "local" | "sso">("all");
  const [search, setSearch] = useState("");
  const [sortKey, setSortKey] = useState<string | null>("name");
  const [sortDirection, setSortDirection] = useState<"asc" | "desc">("asc");
  const [page, setPage] = useState(1);
  const [saveBarDirty, setSaveBarDirty] = useState(true);
  const [editorSaveDisabled, setEditorSaveDisabled] = useState(true);
  const [revealDone, setRevealDone] = useState(false);
  const [panelClosed, setPanelClosed] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState<"primary" | "danger" | null>(null);

  return (
    <div className="flex flex-1 flex-col gap-10 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Primitives Gallery"
        description="Every shared primitive, in every documented state — dev-only, 404 elsewhere."
      />

      <section data-testid="gallery-buttons" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          Buttons
        </h2>
        <div className="flex flex-wrap items-center gap-3">
          <Btn variant="primary">Primary</Btn>
          <Btn variant="primary" disabled>
            Primary
          </Btn>
          <Btn variant="secondary">Secondary</Btn>
          <Btn variant="ghost">Ghost</Btn>
          <Btn variant="danger">Delete</Btn>
          <Btn variant="primary" size="sm">
            Primary sm
          </Btn>
          <Btn variant="primary" icon={<span data-testid="gallery-btn-icon" />}>
            With icon
          </Btn>
        </div>
      </section>

      <section data-testid="gallery-pills" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          Pills
        </h2>
        <div className="flex flex-wrap items-center gap-3">
          <Pill variant="success">Active</Pill>
          <Pill variant="error">Inactive</Pill>
          <Pill variant="muted">SSO</Pill>
          <Pill variant="accent-outline">Bootstrap</Pill>
          <Pill variant="warn">read/write</Pill>
        </div>
      </section>

      <section data-testid="gallery-inputs" className="flex max-w-md flex-col gap-4">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          Inputs
        </h2>
        <Input label="Name" id="gallery-input-default" defaultValue="Sales Ops" />
        <Input label="Name" id="gallery-input-error" defaultValue="" error="Name is required." />
        <Select label="Role" id="gallery-select-default" defaultValue="marketing">
          <option value="marketing">Marketing</option>
          <option value="sales">Sales Team</option>
        </Select>
        <Textarea label="Message" id="gallery-textarea-default" defaultValue="Hello" />
      </section>

      <section data-testid="gallery-filterrow" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          FilterRow + SegmentedControl
        </h2>
        <FilterRow
          search={{
            value: search,
            onChange: setSearch,
            placeholder: "Search users",
            "aria-label": "Search users",
          }}
          count="212 users"
        >
          <SegmentedControl
            aria-label="Source"
            options={[
              { value: "all", label: "All" },
              { value: "local", label: "Local" },
              { value: "sso", label: "SSO" },
            ]}
            value={segment}
            onChange={setSegment}
          />
        </FilterRow>
      </section>

      <section data-testid="gallery-table" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          DataTable
        </h2>
        <DataTable
          aria-label="Gallery demo users"
          columns={DEMO_COLUMNS}
          rows={DEMO_ROWS}
          getRowId={(r) => r.id}
          sortKey={sortKey}
          sortDirection={sortDirection}
          onSortChange={(key) => {
            if (key === sortKey) setSortDirection((d) => (d === "asc" ? "desc" : "asc"));
            else {
              setSortKey(key);
              setSortDirection("asc");
            }
          }}
          rowMenu={() => [
            { label: "Change role", onSelect: () => {} },
            { label: "Deactivate", onSelect: () => {} },
            { label: "Delete", onSelect: () => {}, danger: true, separatorBefore: true },
          ]}
          rowMenuLabel={(r) => `Row actions for ${r.name}`}
          page={page}
          pageSize={2}
          totalCount={DEMO_ROWS.length}
          onPageChange={setPage}
        />
      </section>

      <section data-testid="gallery-table-empty" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          DataTable — empty state
        </h2>
        <DataTable
          aria-label="Gallery empty users"
          columns={DEMO_COLUMNS}
          rows={[]}
          getRowId={(r: DemoUser) => r.id}
          page={1}
          pageSize={50}
          totalCount={0}
          onPageChange={() => {}}
          emptyMessage="No users match these filters."
          emptyAction={{ label: "Clear filters", onClick: () => {} }}
        />
      </section>

      <section data-testid="gallery-table-loading" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          DataTable — loading state
        </h2>
        <DataTable
          aria-label="Gallery loading users"
          columns={DEMO_COLUMNS}
          rows={[]}
          getRowId={(r: DemoUser) => r.id}
          page={1}
          pageSize={50}
          totalCount={0}
          onPageChange={() => {}}
          loading
        />
      </section>

      <section data-testid="gallery-cards" className="grid max-w-3xl grid-cols-2 gap-4">
        <div>
          <h2
            className="mb-3 text-xs font-semibold uppercase"
            style={{ color: "var(--color-text-secondary)" }}
          >
            Card
          </h2>
          <Card header={{ title: "Skills · 0", action: "+ Attach skill" }} hoverable>
            No skills attached yet.
          </Card>
        </div>
        <div>
          <h2
            className="mb-3 text-xs font-semibold uppercase"
            style={{ color: "var(--color-text-secondary)" }}
          >
            MetricCard
          </h2>
          <div className="flex gap-4">
            <MetricCard
              value={212}
              label="Users"
              delta={{ direction: "good", label: "+8 this week" }}
            />
            {/* The "bad" delta wasn't sampled anywhere the
                contrast walk visits before this, so its --color-error-on-elevated
                fix (MetricCard.tsx's own header comment) went unseen. */}
            <MetricCard
              value={3}
              label="Failed runs"
              delta={{ direction: "bad", label: "-2 this week" }}
            />
          </div>
        </div>
      </section>

      <section data-testid="gallery-savebar" className="flex max-w-2xl flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          StickySaveBar
        </h2>
        <Btn variant="ghost" size="sm" onClick={() => setSaveBarDirty((v) => !v)}>
          Toggle dirty ({saveBarDirty ? "dirty" : "clean"})
        </Btn>
        <StickySaveBar
          dirty={saveBarDirty}
          onCancel={() => setSaveBarDirty(false)}
          onSave={() => setSaveBarDirty(false)}
        />
      </section>

      <section data-testid="gallery-editorband" className="flex max-w-2xl flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          InlineEditorBand
        </h2>
        <InlineEditorBand
          onCancel={() => setEditorSaveDisabled(true)}
          onSave={() => setEditorSaveDisabled(true)}
          saveDisabled={editorSaveDisabled}
        >
          <Select
            label="Change role"
            id="gallery-editorband-role"
            defaultValue="marketing"
            onChange={() => setEditorSaveDisabled(false)}
          >
            <option value="marketing">Marketing</option>
            <option value="sales">Sales Team</option>
          </Select>
        </InlineEditorBand>
      </section>

      <section data-testid="gallery-revealband" className="flex max-w-3xl flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          InlineRevealBand
        </h2>
        {!revealDone && (
          <InlineRevealBand
            label="Setup link"
            meta="priya.nair@acme.com"
            value="https://collhive.acme.com/setup/8f2e1c9a4b7d6e3f0a91c582"
            onDone={() => setRevealDone(true)}
          />
        )}
        {revealDone && (
          <Btn variant="ghost" size="sm" onClick={() => setRevealDone(false)}>
            Show again
          </Btn>
        )}
      </section>

      <section data-testid="gallery-confirmmodal" className="flex flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          ConfirmModal — both variants
        </h2>
        <div className="flex gap-3">
          <Btn variant="primary" size="sm" onClick={() => setConfirmOpen("primary")}>
            Open primary
          </Btn>
          <Btn variant="danger" size="sm" onClick={() => setConfirmOpen("danger")}>
            Open danger
          </Btn>
        </div>
        {confirmOpen && (
          <ConfirmModal
            title={
              confirmOpen === "danger" ? "Deactivate Dana Whitfield?" : "Rotate this credential?"
            }
            description={
              confirmOpen === "danger"
                ? "They will no longer be able to sign in. Existing sessions are revoked immediately."
                : "A new secret is generated; the old one stops working immediately."
            }
            onCancel={() => setConfirmOpen(null)}
            onConfirm={() => setConfirmOpen(null)}
            variant={confirmOpen}
            confirmLabel={confirmOpen === "danger" ? "Deactivate" : "Rotate"}
          />
        )}
      </section>

      <section data-testid="gallery-inlinepanel" className="flex max-w-3xl flex-col gap-3">
        <h2
          className="text-xs font-semibold uppercase"
          style={{ color: "var(--color-text-secondary)" }}
        >
          InlinePanel
        </h2>
        {!panelClosed && (
          <InlinePanel
            title="Test operation · google-calendar.create_event"
            onClose={() => setPanelClosed(true)}
          >
            <pre
              className="whitespace-pre-wrap text-[11px]"
              style={{ color: "var(--color-text-secondary)", margin: 0 }}
            >
              {'{ "summary": "Kickoff call" } → 200 OK, event id evt_9f21'}
            </pre>
          </InlinePanel>
        )}
        {panelClosed && (
          <Btn variant="ghost" size="sm" onClick={() => setPanelClosed(false)}>
            Show again
          </Btn>
        )}
      </section>
    </div>
  );
}
