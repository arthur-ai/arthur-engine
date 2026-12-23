import { blue, green, lightBlue, orange, purple, red } from "@mui/material/colors";
import { alpha } from "@mui/material/styles";

/**
 * The one place the UI's colors, fonts, corners and shadows are defined. `mui-theme.ts` builds the light and dark themes
 * from them; screens read the theme. `vite.config.ts` puts `cssVariables` in index.html for index.css and the first paint.
 */

export type Mode = "light" | "dark";

/** `default` is the page, `paper` cards, panels, menus and dialogs. */
export const background = {
  light: { default: "#f9fafb", paper: "#ffffff" },
  dark: { default: "#0a0a0a", paper: "#111827" },
};

/** MUI's scale behind each palette color. Its `50` and `200` shades are the light tints. */
export const tintScale = { primary: blue, secondary: purple, error: red, warning: orange, info: lightBlue, success: green };

/** Dark tints are a translucent `main`: the surface (`50`) and its border (`200`). */
export const darkTint = { 50: 0.12, 200: 0.4 };
export const darkMetricTint = { 50: 0.12, 200: 0.3 };

/** Accents that tell the task overview metrics apart, with the same tint keys as the palette colors. */
export const metrics = {
  traces: { main: "#3B82F6", 50: "#EFF6FF", 200: "#BFDBFE" },
  tokens: { main: "#9333EA", 50: "#FAF5FF", 200: "#E9D5FF" },
  cost: { main: "#D97706", 50: "#FFFBEB", 200: "#FDE68A" },
  evals: { main: "#0D9488", 50: "#F0FDFA", 200: "#99F6E4" },
  successRate: { main: "#059669", 50: "#ECFDF5", 200: "#A7F3D0" },
};

export const font = {
  sans: '"Geist", sans-serif',
  mono: '"Geist Mono", monospace',
};

/** Corners, named by what they round. Strings, so `sx` doesn't multiply them by `shape.borderRadius`. A circle is "50%". */
export const radius = {
  /** Inline code, highlights, small marks. */
  mark: "2px",
  /** Buttons, inputs, small boxes. Also `shape.borderRadius`. */
  control: "4px",
  /** Navigation items, messages and callouts. */
  callout: "6px",
  /** Cards, tiles, modals drawn by hand. */
  card: "8px",
  /** Page panels, large cards, chat bubbles. */
  panel: "12px",
  /** Pill buttons and chips. */
  pill: "9999px",
};

/** Shadows MUI's elevations (`boxShadow: 3`) don't cover. */
export const createShadow = (mode: Mode, primary: string) => {
  const black = "#000";
  const sticky = `4px ${alpha(black, mode === "dark" ? 0.3 : 0.1)}`;

  return {
    /** Cards, headers and the sidebar. */
    subtle: "0 1px 3px 0 rgb(0 0 0 / 0.1), 0 1px 2px -1px rgb(0 0 0 / 0.1)",
    /** Lifted cards. */
    raised: "0 4px 6px -1px rgb(0 0 0 / 0.1), 0 2px 4px -2px rgb(0 0 0 / 0.1)",
    /** Modals drawn by hand. */
    modal: "0 20px 25px -5px rgb(0 0 0 / 0.1), 0 8px 10px -6px rgb(0 0 0 / 0.1)",
    /** A large panel on the page background. */
    panel: `0 4px 24px ${alpha(black, mode === "dark" ? 0.3 : 0.06)}`,
    /** A card that lifts on hover, and the highlighted one. */
    lift: `0 8px 24px -12px ${alpha(black, 0.2)}`,
    liftPrimary: `0 8px 24px -10px ${alpha(primary, 0.35)}`,
    /** What a sticky column casts over the columns that scroll under it, by the side it sticks to. */
    stickyLeft: `2px 0 ${sticky}`,
    stickyRight: `-2px 0 ${sticky}`,
    /** The focus ring of native inputs. */
    focusRing: `0 0 0 1px ${primary}`,
    /** A colored glow. Pass a translucent color: `glow.small(alpha(theme.palette.success.main, 0.25))`. */
    glow: {
      small: (color: string) => `0 2px 8px ${color}`,
      medium: (color: string) => `0 4px 12px ${color}`,
      large: (color: string) => `0 6px 16px ${color}`,
    },
  };
};

/**
 * The onboarding tour's docked side panel (the shared `TourSidePanel` from `@arthur/shared-components/tour`, fed these via
 * `useTaskTourChromeConfig`).
 *
 * `hintColor` is the active checklist step's "target lost" hint text, which sits on the `secondary.light` card background.
 * That background resolves to a saturated mid-purple in light mode (#ba68c8) but a near-white lavender in dark mode
 * (#f3e5f5), so a single color cannot stay legible across both. We pick per mode for WCAG AA (~4.5:1): a dark warm tone on
 * the purple, a burnt orange on the lavender. (Orange/red can't pass on saturated purple — purple is red+blue — so light
 * mode necessarily trades the orange hue for contrast.)
 */
export const tour = {
  railWidth: 44,
  contentWidth: 312,
  hintColor: { light: "#3d1200", dark: "#b34700" },
};

/** The variables index.css reads. The page is painted from them before React mounts, so they can't come from the theme. */
export const cssVariables = `:root {
  --background: ${background.light.default};
  --font-geist-sans: ${font.sans};
  --font-geist-mono: ${font.mono};
}
.dark {
  --background: ${background.dark.default};
}`;
