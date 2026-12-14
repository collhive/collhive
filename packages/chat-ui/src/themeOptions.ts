import { THEME_OPTIONS, type Theme } from "@collhive/brand/theme";
import { Monitor, Moon, Sun } from "lucide-react";

/**
 * The theme switch's options with their icons — System (Monitor), Dark
 * (Moon), Light (Sun), in that order — shared by the admin portal's sidebar
 * switch and the employee chat's settings-menu group, so the
 * two can never drift on icon, order or label.
 */
export const THEME_SWITCH_OPTIONS: ReadonlyArray<{
  value: Theme;
  label: string;
  icon: typeof Monitor;
}> = THEME_OPTIONS.map((option) => ({
  ...option,
  icon: option.value === "system" ? Monitor : option.value === "dark" ? Moon : Sun,
}));
