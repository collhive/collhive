import { expect, type Locator, type Page, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Measures the rendered primitives (`apps/admin/app/
 * admin/gallery/page.tsx`'s `PrimitivesGallery`) against the dimensions,
 * paddings and radius the design specifies, in both themes. Dimensions
 * and paddings are theme-invariant by design (only colour tokens flip),
 * so running the same measurements twice is mostly confirming that
 * fact — but it is also this change's own guard against a colour-only
 * light-theme fix accidentally reaching for a size/spacing utility that
 * happens to differ between the two Tailwind class sets.
 *
 * Scoped by each section's `data-testid` region (`PrimitivesGallery.tsx`)
 * rather than accessible name — several sections render a "Save"/
 * "Cancel" pair with the same names, which would otherwise be Playwright
 * strict-mode violations.
 */

async function px(locator: Locator, prop: string): Promise<number> {
  const value = await locator.evaluate((el, p) => getComputedStyle(el).getPropertyValue(p), prop);
  return Number.parseFloat(value);
}

async function radius(locator: Locator): Promise<string> {
  return locator.evaluate((el) => getComputedStyle(el).borderRadius);
}

async function style(locator: Locator, prop: string): Promise<string> {
  return locator.evaluate((el, p) => getComputedStyle(el).getPropertyValue(p), prop);
}

for (const theme of ["dark", "light"] as const) {
  test.describe(`primitives gallery measurements, ${theme} theme`, () => {
    test(`buttons, inputs, table and pagination match the design's dimensions (${theme})`, async ({
      page,
    }: {
      page: Page;
    }) => {
      test.setTimeout(60_000);

      await loginAsDevAdmin(page);
      await page.getByRole("button", { name: theme === "dark" ? "Dark" : "Light" }).click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);

      await page.goto("/admin/gallery");
      const galleryHeading = page.getByRole("heading", { name: "Primitives Gallery" });
      await galleryHeading.waitFor();

      // ── PageHeader title — 24px, per .pagehead h1 (the
      // pre-fix --text-2xl token rendered this at 32px) ──
      expect(await px(galleryHeading, "font-size")).toBe(24);

      // ── Corners: 0 everywhere, no exceptions ──
      const buttons = page.locator('[data-testid="gallery-buttons"] button');
      const buttonCount = await buttons.count();
      for (let i = 0; i < buttonCount; i++) {
        expect(await radius(buttons.nth(i)), `button #${i} radius`).toBe("0px");
      }

      // ── Buttons — 36px (md) / 30px (sm), per .btn/.btn.sm ──
      const primaryMd = page.getByRole("button", { name: "Primary", exact: true }).first();
      expect(await px(primaryMd, "height")).toBe(36);
      const primarySm = page.getByRole("button", { name: "Primary sm" });
      expect(await px(primarySm, "height")).toBe(30);

      // ── Inputs/select/textarea — 36px height (textarea excepted: height:auto) ──
      const inputSection = page.locator('[data-testid="gallery-inputs"]');
      const defaultInput = inputSection.getByLabel("Name").first();
      expect(await px(defaultInput, "height")).toBe(36);
      expect(await radius(defaultInput)).toBe("0px");
      const select = inputSection.getByLabel("Role");
      expect(await px(select, "height")).toBe(36);

      // ── Field — label stays 11px/0.06em tracking (per .field label);
      // the error line is 12px (per .field .errortext)
      // --text-xs used to render both at 11px. ──
      const nameLabel = inputSection.getByText("Name", { exact: true }).first();
      expect(await px(nameLabel, "font-size")).toBe(11);
      expect(await style(nameLabel, "letter-spacing")).toBe("0.66px"); // 0.06em @ 11px
      const errorLine = inputSection.getByText("Name is required.");
      expect(await px(errorLine, "font-size")).toBe(12);

      // ── Pills — radius 0, one component every state ──
      const pills = page.locator('[data-testid="gallery-pills"] span');
      const pillCount = await pills.count();
      for (let i = 0; i < pillCount; i++) {
        expect(await radius(pills.nth(i)), `pill #${i} radius`).toBe("0px");
      }

      // ── SegmentedControl — 36px, per .segmented ──
      const segmented = page.getByRole("radiogroup", { name: "Source" });
      expect(await px(segmented, "height")).toBe(36);
      // ── SegmentedControl segment text — 12px, per .segmented .seg
      // (rendered 11px pre-fix) ──
      expect(await px(page.getByRole("radio", { name: "All" }), "font-size")).toBe(12);

      // ── FilterRow count — 12px, per .filterrow .count ──
      expect(await px(page.getByText("212 users"), "font-size")).toBe(12);

      // ── Table — 38px sticky header, 44px rows, sharp corners on the wrap ──
      const tableSection = page.locator('[data-testid="gallery-table"]');
      const headerCell = tableSection.getByRole("columnheader", { name: "User" });
      expect(await px(headerCell, "height")).toBe(38);
      // Sticky header (proven vacuous otherwise: mutating
      // `DataTable.tsx`'s `position: "sticky"` to `"static"` left this
      // spec 7/7 green because nothing here ever read `position`). Not
      // just "not static" — the real value the design's own
      // `table.modern thead th{position:sticky;top:0}` specifies.
      expect(await style(headerCell, "position")).toBe("sticky");
      expect(await px(headerCell, "top")).toBe(0);
      const firstRow = tableSection.locator("tbody tr").first();
      expect(await px(firstRow, "height")).toBe(44);
      const wrap = tableSection.locator(".rounded-none").first();
      expect(await radius(wrap)).toBe("0px");

      // ── Pagination buttons — 28x28, per .pagebtn; label text 12px, per
      // .pagination .label (rendered 11px pre-fix) ──
      const prevBtn = tableSection.getByRole("button", { name: "Previous page" });
      expect(await px(prevBtn, "height")).toBe(28);
      expect(await px(prevBtn, "width")).toBe(28);
      expect(await radius(prevBtn)).toBe("0px");
      expect(await px(tableSection.getByText("1–2 of 2"), "font-size")).toBe(12);

      // ── RowMenu item text — 12px, per .kebabmenu .item
      // (rendered 11px pre-fix) ──
      await tableSection
        .getByRole("button", { name: /Row actions for/ })
        .first()
        .click();
      const menuItem = page.getByRole("menuitem", { name: "Change role" });
      await menuItem.waitFor();
      expect(await px(menuItem, "font-size")).toBe(12);
      await page.keyboard.press("Escape");

      // ── Card header title — 12px, per .card .chead .t
      // (rendered 11px pre-fix) ──
      expect(
        await px(page.locator('[data-testid="gallery-cards"]').getByText("Skills · 0"), "font-size")
      ).toBe(12);

      // ── InlinePanel title — 12px, per .inlinepanel .iphead .t
      // (rendered 11px pre-fix) ──
      expect(
        await px(
          page
            .locator('[data-testid="gallery-inlinepanel"]')
            .getByText("Test operation · google-calendar.create_event"),
          "font-size"
        )
      ).toBe(12);

      // ── InlineRevealBand link/meta — 12px, per .revealband .rblink
      // (rendered 11px pre-fix); the label stays 11px
      // (per .revealband .rblabel — unaffected, an explicit literal) ──
      // The value is a real readOnly <input>
      // (was a bare <span>) — exactly one <input> lives
      // in this section, so `.locator("input")` finds it (Playwright's
      // Locator has no getByDisplayValue).
      const revealSection = page.locator('[data-testid="gallery-revealband"]');
      expect(await px(revealSection.locator("input"), "font-size")).toBe(12);
      expect(await px(revealSection.getByText("priya.nair@acme.com"), "font-size")).toBe(12);
      expect(await px(revealSection.getByText("Setup link"), "font-size")).toBe(11);

      // ── Metric card value — 28px mono, per .metric .mval ──
      const metricValue = page
        .locator('[data-testid="gallery-cards"]')
        .getByText("212", { exact: true });
      expect(await px(metricValue, "font-size")).toBe(28);

      // ── ConfirmModal — both variants render from the gallery, sharp
      // corners ("render ConfirmModal (both
      // variants) in the gallery"); the danger variant's real-dialog
      // contrast is proven separately by contrast.spec.ts opening
      // the actual "Deactivate user" dialog. ──
      const confirmSection = page.locator('[data-testid="gallery-confirmmodal"]');
      await confirmSection.getByRole("button", { name: "Open primary" }).click();
      const primaryDialog = page.getByRole("dialog");
      await primaryDialog.waitFor();
      expect(await radius(primaryDialog)).toBe("0px");
      // Scoped to the open dialog, not the page (a strict-
      // mode violation: the gallery renders "Cancel" buttons in
      // gallery-savebar/gallery-editorband simultaneously — several
      // sections render a "Save"/"Cancel" pair with the same names,
      // exactly this file's own header comment already warns about).
      await primaryDialog.getByRole("button", { name: "Cancel" }).click();
      await confirmSection.getByRole("button", { name: "Open danger" }).click();
      const dangerDialog = page.getByRole("dialog");
      await dangerDialog.waitFor();
      expect(await radius(dangerDialog)).toBe("0px");
      await dangerDialog.getByRole("button", { name: "Cancel" }).click();

      // ── StickySaveBar — 16px/32px padding, per .savebar ──
      // StickySaveBar renders a <section> now, not a <div>
      // (a labelled <section> is a native region landmark).
      const saveBar = page.locator('[data-testid="gallery-savebar"] > section').last();
      expect(await px(saveBar, "padding-top")).toBe(16);
      expect(await px(saveBar, "padding-left")).toBe(32);
    });
  });
}
