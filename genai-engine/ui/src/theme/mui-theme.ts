import { blue, green, lightBlue, orange, purple, red } from "@mui/material/colors";
import { alpha, createTheme } from "@mui/material/styles";

/**
 * Layout tokens for the onboarding tour's docked side panel (the shared
 * `TourSidePanel` from `@arthur/shared-components/tour`, fed these via
 * `useTaskTourChromeConfig`). Centralized here so the collapsed-rail and
 * expanded-content widths live with the rest of the design system rather than
 * as loose component constants.
 */
declare module "@mui/material/styles" {
  interface Theme {
    tour: { railWidth: number; contentWidth: number; hintColor: string };
  }
  interface ThemeOptions {
    tour?: { railWidth: number; contentWidth: number; hintColor: string };
  }
  // Tinted surface (`50`) and its border (`200`), e.g. `bgcolor: "primary.50"`.
  // MUI's palette colors only have main/light/dark/contrastText.
  interface PaletteColor {
    50: string;
    200: string;
  }
  interface SimplePaletteColorOptions {
    50?: string;
    200?: string;
  }
  interface Palette {
    metrics: MetricPalette;
  }
  interface PaletteOptions {
    metrics?: MetricPalette;
  }
  // Read by @arthur/shared-components for trace ids and code.
  interface TypographyVariants {
    fontFamilyMonospace?: string;
  }
  interface TypographyVariantsOptions {
    fontFamilyMonospace?: string;
  }
}

const METRIC_COLORS = {
  traces: { main: "#3B82F6", 50: "#EFF6FF", 200: "#BFDBFE" },
  tokens: { main: "#9333EA", 50: "#FAF5FF", 200: "#E9D5FF" },
  cost: { main: "#D97706", 50: "#FFFBEB", 200: "#FDE68A" },
  evals: { main: "#0D9488", 50: "#F0FDFA", 200: "#99F6E4" },
  successRate: { main: "#059669", 50: "#ECFDF5", 200: "#A7F3D0" },
};

export type MetricName = keyof typeof METRIC_COLORS;
type MetricPalette = Record<MetricName, { main: string; 50: string; 200: string }>;

/** Accents that tell the task overview metrics apart, with the same tint keys as the palette colors. */
const createMetricPalette = (mode: "light" | "dark"): MetricPalette => {
  if (mode === "light") return METRIC_COLORS;

  const toDark = ({ main }: { main: string }) => ({ main, 50: alpha(main, 0.12), 200: alpha(main, 0.3) });
  return {
    traces: toDark(METRIC_COLORS.traces),
    tokens: toDark(METRIC_COLORS.tokens),
    cost: toDark(METRIC_COLORS.cost),
    evals: toDark(METRIC_COLORS.evals),
    successRate: toDark(METRIC_COLORS.successRate),
  };
};

const commonTypography = {
  fontFamily: '"Geist", sans-serif',
  fontFamilyMonospace: '"Geist Mono", monospace',
};

const LIGHT_TINTS = { primary: blue, secondary: purple, error: red, warning: orange, info: lightBlue, success: green };

/** MUI's default color plus the `50`/`200` tints: its own color scale in light mode, a translucent `main` in dark mode. */
const createPaletteColor = (mode: "light" | "dark", name: keyof typeof LIGHT_TINTS) => {
  const color = createTheme({ palette: { mode } }).palette[name];
  const tints = LIGHT_TINTS[name];

  return {
    ...color,
    50: mode === "light" ? tints[50] : alpha(color.main, 0.12),
    200: mode === "light" ? tints[200] : alpha(color.main, 0.4),
  };
};

const createAppTheme = (mode: "light" | "dark") =>
  createTheme({
    palette: {
      mode,
      primary: createPaletteColor(mode, "primary"),
      secondary: createPaletteColor(mode, "secondary"),
      error: createPaletteColor(mode, "error"),
      warning: createPaletteColor(mode, "warning"),
      info: createPaletteColor(mode, "info"),
      success: createPaletteColor(mode, "success"),
      metrics: createMetricPalette(mode),
      // Also in index.css, which paints the page before React mounts.
      background: mode === "light" ? { default: "#f9fafb", paper: "#ffffff" } : { default: "#0a0a0a", paper: "#111827" },
    },
    typography: commonTypography,
    // `hintColor` is the active checklist step's "target lost" hint text, which
    // sits on the `secondary.light` card background. That background resolves to a
    // saturated mid-purple in light mode (#ba68c8) but a near-white lavender in
    // dark mode (#f3e5f5), so a single color cannot stay legible across both. We
    // pick per mode for WCAG AA (~4.5:1): a dark warm tone on the purple, a burnt
    // orange on the lavender. (Orange/red can't pass on saturated purple — purple
    // is red+blue — so light mode necessarily trades the orange hue for contrast.)
    tour: { railWidth: 44, contentWidth: 312, hintColor: mode === "light" ? "#3d1200" : "#b34700" },
    components: {
      // Overlays escape document flow (portaled to body / position:fixed) and
      // anchor to the viewport, so they ignore the in-flow `TourSidePanel` that
      // shrinks the content area from the right. `--app-inset-right` carries the
      // panel's current width (0px whenever it is absent — see TourSidePanel),
      // and these overrides subtract it so centered dialogs and right-anchored
      // drawers stay within the usable content region rather than under the
      // panel. Inert outside the tour, where the variable is 0.
      MuiDialog: {
        styleOverrides: {
          // The container flex-centers the paper; trimming its right padding
          // re-centers within the reduced region without touching the backdrop.
          container: {
            paddingRight: "var(--app-inset-right, 0px)",
            boxSizing: "border-box",
          },
        },
      },
      MuiDrawer: {
        styleOverrides: {
          // Material UI v9 removed `paperAnchorRight`. A paper-slot variant keeps the
          // same single-class specificity, so a drawer's own `sx` paper styles still win.
          paper: {
            variants: [
              {
                props: { anchor: "right" },
                style: {
                  // Anchor to the content edge (panel's left) instead of the window edge…
                  right: "var(--app-inset-right, 0px)",
                  // …and cap the width so a drawer sized as a viewport percentage
                  // (e.g. width: "80%"/"90%") resolves against the content region
                  // rather than the full window and overflows under the panel.
                  // Capping below 100% leaves a left gutter of exposed backdrop —
                  // clicking it is a primary way to close the drawer, so it must never
                  // be fully covered. Defaults to `none` (TRULY inert off-tour, so a
                  // drawer's own maxWidth — e.g. the 95% PromptVersionDrawer — is
                  // untouched); TourSidePanel sets the 90%-content calc only while the
                  // panel reserves space.
                  maxWidth: "var(--app-drawer-max-width, none)",
                },
              },
            ],
          },
        },
      },
      MuiTableContainer: {
        styleOverrides: {
          root: ({ theme }) => ({
            backgroundColor: theme.palette.background.paper,
          }),
        },
      },
      MuiTableCell: {
        styleOverrides: {
          head: ({ theme }) => ({
            backgroundColor: theme.palette.mode === "light" ? theme.palette.grey[100] : theme.palette.grey[900],
          }),
          stickyHeader: ({ theme }) => ({
            backgroundColor: theme.palette.mode === "light" ? theme.palette.grey[100] : theme.palette.grey[900],
          }),
        },
      },
      MuiButton: {
        styleOverrides: {
          root: ({ theme }) => ({
            ...(theme.palette.mode === "dark" && {
              "&.Mui-disabled": {
                color: theme.palette.text.disabled,
              },
            }),
          }),
        },
      },
    },
  });

export const lightTheme = createAppTheme("light");
export const darkTheme = createAppTheme("dark");
