import { ApiError } from "@collhive/api-client";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { describeInterval, formatNextRun, formatWindow, spreadSuffix } from "../scheduleFormat";
import { SCHEDULE_PREVIEW_TIMEOUT_MS } from "../useSchedulePreview";
import ScheduleEditor, { type ScheduleEditorValue } from "./ScheduleEditor";

const validPreview = {
  valid: true,
  error: null,
  summary: "Weekdays at 09:00 (Europe/Berlin)",
  next_runs: ["2026-11-18T08:00:00Z", "2026-11-19T08:00:00Z", "2026-11-20T08:00:00Z"],
};

function Harness({
  initial,
  preview,
  allowInterval,
  onValue,
  onValidity,
}: {
  initial: ScheduleEditorValue;
  preview?: (b: {
    cron: string;
    timezone?: string | null;
    jitter_seconds?: number | null;
  }) => Promise<typeof validPreview>;
  allowInterval?: boolean;
  onValue?: (v: ScheduleEditorValue) => void;
  onValidity?: (ok: boolean) => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <ScheduleEditor
      value={value}
      onChange={(v) => {
        setValue(v);
        onValue?.(v);
      }}
      previewSchedule={preview}
      allowInterval={allowInterval}
      onValidityChange={onValidity}
    />
  );
}

async function settle(ms = 400) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("ScheduleEditor", () => {
  it("re-opens a saved weekday schedule on Weekly with Mon-Fri pressed, keeping its own zone", () => {
    render(
      <Harness
        initial={{ cron: "0 9 * * 1-5", timezone: "Europe/Berlin", intervalSeconds: null }}
      />
    );
    expect((screen.getByLabelText("Repeat") as HTMLSelectElement).value).toBe("weekly");
    expect(screen.getByRole("button", { name: "Monday" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Saturday" })).toHaveAttribute(
      "aria-pressed",
      "false"
    );
    expect((screen.getByLabelText("Time") as HTMLInputElement).value).toBe("09:00");
    expect((screen.getByLabelText("Timezone") as HTMLInputElement).value).toBe("Europe/Berlin");
  });

  it("re-opens a monthly schedule and an unknown shape as Custom with the raw text", () => {
    const { unmount } = render(
      <Harness initial={{ cron: "30 7 15 * *", timezone: "UTC", intervalSeconds: null }} />
    );
    expect((screen.getByLabelText("Repeat") as HTMLSelectElement).value).toBe("monthly");
    expect((screen.getByLabelText("Day of the month") as HTMLInputElement).value).toBe("15");
    expect(screen.getByText(/Months without that day are skipped/)).toBeInTheDocument();
    unmount();
    render(
      <Harness initial={{ cron: "*/10 8-18 * * 1-5", timezone: "UTC", intervalSeconds: null }} />
    );
    expect((screen.getByLabelText("Repeat") as HTMLSelectElement).value).toBe("custom");
    expect((screen.getByLabelText("Cron expression") as HTMLInputElement).value).toBe(
      "*/10 8-18 * * 1-5"
    );
  });

  it("starts a NEW schedule as Daily 09:00 in the viewer's zone", () => {
    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
      timeZone: "Asia/Tokyo",
    } as Intl.ResolvedDateTimeFormatOptions);
    const onValue = vi.fn();
    render(
      <Harness initial={{ cron: "", timezone: "", intervalSeconds: null }} onValue={onValue} />
    );
    expect((screen.getByLabelText("Timezone") as HTMLInputElement).value).toBe("Asia/Tokyo");
    expect(onValue).toHaveBeenCalledWith({
      cron: "0 9 * * *",
      timezone: "Asia/Tokyo",
      intervalSeconds: null,
    });
  });

  it("treats a saved cron with no zone as UTC", () => {
    render(<Harness initial={{ cron: "0 9 * * *", timezone: "", intervalSeconds: null }} />);
    expect((screen.getByLabelText("Timezone") as HTMLInputElement).value).toBe("UTC");
  });

  it("writes the right cron when the mode, days and time change", () => {
    const onValue = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 * * *", timezone: "UTC", intervalSeconds: null }}
        onValue={onValue}
      />
    );
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "weekly" } });
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "0 9 * * 1-5",
      timezone: "UTC",
      intervalSeconds: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "Weekends" }));
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "0 9 * * 0,6",
      timezone: "UTC",
      intervalSeconds: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "Weekdays" }));
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "0 9 * * 1-5",
      timezone: "UTC",
      intervalSeconds: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "Friday" }));
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "0 9 * * 1-4",
      timezone: "UTC",
      intervalSeconds: null,
    });
    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "08:30" } });
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "30 8 * * 1-4",
      timezone: "UTC",
      intervalSeconds: null,
    });
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "monthly" } });
    fireEvent.change(screen.getByLabelText("Day of the month"), { target: { value: "31" } });
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "30 8 31 * *",
      timezone: "UTC",
      intervalSeconds: null,
    });
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: "Europe/Berlin" } });
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "30 8 31 * *",
      timezone: "Europe/Berlin",
      intervalSeconds: null,
    });
  });

  it("offers the interval mode only when allowed, saving seconds and no cron", () => {
    const onValue = vi.fn();
    const { rerender } = render(
      <Harness initial={{ cron: "0 9 * * *", timezone: "UTC", intervalSeconds: null }} />
    );
    expect(screen.queryByRole("option", { name: /Every N/ })).toBeNull();
    rerender(
      <Harness
        initial={{ cron: "", timezone: "", intervalSeconds: 900 }}
        allowInterval
        onValue={onValue}
      />
    );
    fireEvent.change(screen.getAllByLabelText("Repeat")[0], { target: { value: "interval" } });
    fireEvent.change(screen.getByLabelText("Every"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("Unit"), { target: { value: "3600" } });
    expect(onValue).toHaveBeenLastCalledWith({ cron: "", timezone: "", intervalSeconds: 7200 });
  });

  it("debounces the preview and shows the backend summary and next runs", async () => {
    const preview = vi.fn().mockResolvedValue(validPreview);
    render(
      <Harness
        initial={{ cron: "0 9 * * 1-5", timezone: "Europe/Berlin", intervalSeconds: null }}
        preview={preview}
      />
    );
    await settle(200);
    expect(preview).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "09:15" } });
    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "09:30" } });
    await settle(200);
    expect(preview).not.toHaveBeenCalled();
    await settle(200);
    expect(preview).toHaveBeenCalledTimes(1);
    expect(preview).toHaveBeenCalledWith({ cron: "30 9 * * 1-5", timezone: "Europe/Berlin" });
    expect(screen.getByTestId("schedule-preview-summary")).toHaveTextContent(
      "Weekdays at 09:00 (Europe/Berlin)"
    );
    expect(screen.getByTestId("schedule-preview-runs").querySelectorAll("li")).toHaveLength(3);
  });

  it("blocks Save while checking and on an error, and shows the error inline", async () => {
    const preview = vi
      .fn()
      .mockResolvedValueOnce(validPreview)
      .mockResolvedValueOnce({ valid: false, error: "Not a valid cron: bad field" });
    const onValidity = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 * * 1-5", timezone: "UTC", intervalSeconds: null }}
        preview={preview}
        onValidity={onValidity}
      />
    );
    expect(onValidity).toHaveBeenLastCalledWith(false, false);
    await settle();
    expect(onValidity).toHaveBeenLastCalledWith(true, false);
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "custom" } });
    expect(onValidity).toHaveBeenLastCalledWith(true, false);
    fireEvent.change(screen.getByLabelText("Cron expression"), { target: { value: "nope" } });
    expect(onValidity).toHaveBeenLastCalledWith(false, false);
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent("Not a valid cron: bad field");
    expect(onValidity).toHaveBeenLastCalledWith(false, true);
  });

  it("blocks Save when no weekday is picked", () => {
    const onValidity = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 * * 1", timezone: "UTC", intervalSeconds: null }}
        onValidity={onValidity}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Monday" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Pick at least one day");
    expect(onValidity).toHaveBeenLastCalledWith(false, true);
  });

  it("shows each run in the schedule's zone as well when it differs from the viewer's", async () => {
    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
      timeZone: "America/New_York",
    } as Intl.ResolvedDateTimeFormatOptions);
    const preview = vi.fn().mockResolvedValue(validPreview);
    render(
      <Harness
        initial={{ cron: "0 9 * * 1-5", timezone: "Europe/Berlin", intervalSeconds: null }}
        preview={preview}
      />
    );
    await settle();
    const first = screen.getByTestId("schedule-preview-runs").querySelectorAll("li")[0];
    expect(first.textContent).toMatch(/03:00|3:00/);
    expect(first.textContent).toMatch(/09:00|9:00/);
    expect(first.textContent).toMatch(/GMT\+1|CET/);
  });
});

describe("ScheduleEditor - regressions", () => {
  it("previews and emits UTC when the timezone field is cleared", async () => {
    const preview = vi.fn().mockResolvedValue(validPreview);
    const onValue = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 * * *", timezone: "Europe/Berlin", intervalSeconds: null }}
        preview={preview}
        onValue={onValue}
      />
    );
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: "" } });
    await settle();
    expect(preview).toHaveBeenLastCalledWith({ cron: "0 9 * * *", timezone: "UTC" });
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "0 9 * * *",
      timezone: "UTC",
      intervalSeconds: null,
    });
  });

  it("explains a blank time and a blank day of the month, tied to the field", () => {
    const onValidity = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 1 * *", timezone: "UTC", intervalSeconds: null }}
        onValidity={onValidity}
      />
    );
    fireEvent.change(screen.getByLabelText("Day of the month"), { target: { value: "" } });
    const day = screen.getByLabelText("Day of the month");
    expect(day).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Enter a day of the month from 1 to 31.").id).toBe(
      day.getAttribute("aria-describedby")
    );
    fireEvent.change(screen.getByLabelText("Time", { exact: true }), { target: { value: "" } });
    expect(screen.getByText("Pick a time.")).toBeInTheDocument();
    expect(onValidity).toHaveBeenLastCalledWith(false, true);
  });

  it("ties a backend error to the cron field", async () => {
    const preview = vi.fn().mockResolvedValue({ valid: false, error: "Not a valid cron" });
    render(
      <Harness
        initial={{ cron: "nope", timezone: "UTC", intervalSeconds: null }}
        preview={preview}
      />
    );
    await settle();
    const field = screen.getByLabelText("Cron expression");
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert").id).toBe(field.getAttribute("aria-describedby"));
  });

  it("treats a 422 from the preview as an invalid schedule, with a too-long message", async () => {
    const preview = vi.fn().mockRejectedValue(new ApiError(422, "string_too_long"));
    const onValidity = vi.fn();
    render(
      <Harness
        initial={{ cron: "9 ".repeat(80), timezone: "UTC", intervalSeconds: null }}
        preview={preview}
        onValidity={onValidity}
      />
    );
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent("too long");
    expect(onValidity).toHaveBeenLastCalledWith(false, true);
  });

  it("does not blame the schedule for a non-422 refusal (401, 429): it counts as failed", async () => {
    const preview = vi.fn().mockRejectedValue(new ApiError(429, "slow down"));
    const onValidity = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 * * *", timezone: "UTC", intervalSeconds: null }}
        preview={preview}
        onValidity={onValidity}
      />
    );
    await settle();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("schedule-error")).toHaveTextContent("Could not check");
    expect(onValidity).toHaveBeenLastCalledWith(true, false);
  });

  it("gives up on a preview that never answers, without blocking Save", async () => {
    const preview = vi.fn().mockReturnValue(new Promise(() => {}));
    const onValidity = vi.fn();
    render(
      <Harness
        initial={{ cron: "0 9 * * *", timezone: "UTC", intervalSeconds: null }}
        preview={preview}
        onValidity={onValidity}
      />
    );
    await settle();
    expect(onValidity).toHaveBeenLastCalledWith(false, false);
    await settle(SCHEDULE_PREVIEW_TIMEOUT_MS);
    expect(onValidity).toHaveBeenLastCalledWith(true, false);
    expect(screen.getByTestId("schedule-error")).toHaveTextContent("Could not check");
  });

  it("labels the interval unit visibly", () => {
    render(<Harness initial={{ cron: "", timezone: "", intervalSeconds: 900 }} allowInterval />);
    expect(screen.getByText("Unit")).toBeVisible();
    expect(screen.getByLabelText("Unit")).toHaveValue("60");
  });
});

describe("describeInterval", () => {
  it("uses the largest whole unit", () => {
    expect(describeInterval(3600)).toBe("every 1 hour");
    expect(describeInterval(7200)).toBe("every 2 hours");
    expect(describeInterval(900)).toBe("every 15 minutes");
    expect(describeInterval(60)).toBe("every 1 minute");
    expect(describeInterval(90)).toBe("every 90 seconds");
  });
});

describe("formatNextRun", () => {
  it("shows no second line when the zones have the same offset (Etc/UTC vs UTC)", () => {
    expect(formatNextRun("2026-11-18T08:00:00Z", "UTC", "Etc/UTC").inScheduleZone).toBeNull();
  });

  it("formats in the viewer's zone and adds the schedule's zone only when different", () => {
    const iso = "2026-11-18T08:00:00Z";
    const same = formatNextRun(iso, "Europe/Berlin", "Europe/Berlin");
    expect(same.inScheduleZone).toBeNull();
    expect(same.local).toMatch(/09:00|9:00/);
    const other = formatNextRun(iso, "Europe/Berlin", "America/New_York");
    expect(other.local).toMatch(/03:00|3:00/);
    expect(other.inScheduleZone).toMatch(/09:00|9:00/);
    expect(other.inScheduleZone).toMatch(/GMT\+1|CET/);
  });
});

describe("ScheduleEditor - random time in a window", () => {
  const windowPreview = {
    valid: true,
    error: null,
    summary: "Every day between 09:00 and 11:00 (Europe/Berlin)",
    next_runs: ["2026-11-25T08:00:00Z", "2026-11-26T08:00:00Z", "2026-11-27T08:00:00Z"],
    windows: [
      { start: "2026-11-25T08:00:00Z", window_end: "2026-11-25T10:00:00Z" },
      { start: "2026-11-26T08:00:00Z", window_end: "2026-11-26T10:00:00Z" },
      { start: "2026-11-27T08:00:00Z", window_end: "2026-11-27T10:00:00Z" },
    ],
  };
  const daily = { cron: "0 9 * * *", timezone: "Europe/Berlin", intervalSeconds: null };

  it("offers the checkbox on cron modes only, off by default, emitting no spread", () => {
    const onValue = vi.fn();
    render(<Harness initial={daily} allowInterval onValue={onValue} />);
    const box = screen.getByLabelText("Run at a random time in a window") as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(screen.queryByLabelText("Up to")).toBeNull();
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "interval" } });
    expect(screen.queryByLabelText("Run at a random time in a window")).toBeNull();
    expect(onValue.mock.lastCall?.[0]).not.toHaveProperty("jitterSeconds");
  });

  it("ticking it emits jitter_seconds from 'up to N hours' and previews the window", async () => {
    const preview = vi.fn().mockResolvedValue(windowPreview);
    const onValue = vi.fn();
    render(<Harness initial={daily} preview={preview} onValue={onValue} />);
    fireEvent.click(screen.getByLabelText("Run at a random time in a window"));
    expect(onValue).toHaveBeenLastCalledWith({
      cron: "0 9 * * *",
      timezone: "Europe/Berlin",
      intervalSeconds: null,
      jitterSeconds: 7200,
    });
    await settle();
    expect(preview).toHaveBeenLastCalledWith({
      cron: "0 9 * * *",
      timezone: "Europe/Berlin",
      jitter_seconds: 7200,
    });
    // the echo is the backend's own words, and the list shows windows, never a time
    expect(screen.getByTestId("schedule-preview-summary")).toHaveTextContent(
      "Every day between 09:00 and 11:00 (Europe/Berlin)"
    );
    const windows = screen.getByTestId("schedule-preview-windows").querySelectorAll("li");
    expect(windows).toHaveLength(3);
    expect(windows[0]).toHaveTextContent("between 09:00 and 11:00");
    expect(screen.queryByTestId("schedule-preview-runs")).toBeNull();

    fireEvent.change(screen.getByLabelText("Unit", { selector: "select[id$='spread-unit']" }), {
      target: { value: "60" },
    });
    fireEvent.change(screen.getByLabelText("Up to"), { target: { value: "30" } });
    expect(onValue).toHaveBeenLastCalledWith(expect.objectContaining({ jitterSeconds: 1800 }));
  });

  it("keeps the spread when the mode goes Interval -> Daily", () => {
    const onValue = vi.fn();
    render(<Harness initial={{ ...daily, jitterSeconds: 7200 }} allowInterval onValue={onValue} />);
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "interval" } });
    expect(onValue.mock.lastCall?.[0]).not.toHaveProperty("jitterSeconds");
    fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: "daily" } });
    expect(
      (screen.getByLabelText("Run at a random time in a window") as HTMLInputElement).checked
    ).toBe(true);
    expect(onValue.mock.lastCall?.[0]).toMatchObject({
      cron: "0 9 * * *",
      intervalSeconds: null,
      jitterSeconds: 7200,
    });
  });

  it("writes a spread that is not whole minutes back unchanged until it is edited", () => {
    const onValue = vi.fn();
    render(<Harness initial={{ ...daily, jitterSeconds: 90 }} onValue={onValue} />);
    expect((screen.getByLabelText("Up to") as HTMLInputElement).value).toBe("2");
    fireEvent.change(screen.getByLabelText("Timezone"), { target: { value: "UTC" } });
    expect(onValue.mock.lastCall?.[0]).toMatchObject({ timezone: "UTC", jitterSeconds: 90 });
    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "08:00" } });
    expect(onValue.mock.lastCall?.[0]).toMatchObject({ cron: "0 8 * * *", jitterSeconds: 90 });
    fireEvent.change(screen.getByLabelText("Up to"), { target: { value: "3" } });
    expect(onValue.mock.lastCall?.[0]).toMatchObject({ jitterSeconds: 180 });
  });

  it("re-opens a saved spread ticked, in the largest whole unit", () => {
    render(<Harness initial={{ ...daily, jitterSeconds: 5400 }} />);
    expect(
      (screen.getByLabelText("Run at a random time in a window") as HTMLInputElement).checked
    ).toBe(true);
    expect((screen.getByLabelText("Up to") as HTMLInputElement).value).toBe("90");
  });

  it("keeps the spread when the time changes, and drops it when unticked", () => {
    const onValue = vi.fn();
    render(<Harness initial={{ ...daily, jitterSeconds: 7200 }} onValue={onValue} />);
    fireEvent.change(screen.getByLabelText("Time"), { target: { value: "08:00" } });
    expect(onValue).toHaveBeenLastCalledWith(
      expect.objectContaining({ cron: "0 8 * * *", jitterSeconds: 7200 })
    );
    fireEvent.click(screen.getByLabelText("Run at a random time in a window"));
    expect(onValue.mock.lastCall?.[0]).not.toHaveProperty("jitterSeconds");
  });

  it("blocks Save for a window outside 1 minute to 12 hours, and shows the backend's gap refusal", async () => {
    const onValidity = vi.fn();
    render(<Harness initial={{ ...daily, jitterSeconds: 7200 }} onValidity={onValidity} />);
    fireEvent.change(screen.getByLabelText("Up to"), { target: { value: "13" } });
    expect(screen.getByRole("alert")).toHaveTextContent("from 1 minute to 12 hours");
    expect(onValidity).toHaveBeenLastCalledWith(false, true);
  });

  it("shows the backend's refusal when the spread reaches the next run", async () => {
    const preview = vi.fn().mockResolvedValue({
      valid: false,
      error: "jitter_seconds 7200 is not smaller than the shortest gap; the largest is 3599.",
      summary: null,
      next_runs: [],
      windows: [],
    });
    render(
      <Harness initial={{ ...daily, cron: "0 * * * *", jitterSeconds: 7200 }} preview={preview} />
    );
    await settle();
    expect(screen.getByTestId("schedule-error")).toHaveTextContent("largest is 3599");
  });
});

describe("window text helpers", () => {
  it("formats a window in the schedule's zone, across midnight too", () => {
    expect(formatWindow("2026-11-25T08:00:00Z", "2026-11-25T10:00:00Z", "Europe/Berlin")).toMatch(
      /, between 09:00 and 11:00 \(Europe\/Berlin\)$/
    );
    expect(formatWindow("2026-11-25T22:00:00Z", "2026-11-26T00:00:00Z", "Europe/Berlin")).toMatch(
      /between 23:00 and 01:00/
    );
  });

  it("never lets a raw-cron fallback read as one fixed time", () => {
    expect(spreadSuffix(7200)).toBe(", at a random time up to 2 h after");
    expect(spreadSuffix(1800)).toBe(", at a random time up to 30 min after");
    expect(spreadSuffix(null)).toBe("");
    expect(spreadSuffix(undefined)).toBe("");
  });
});
