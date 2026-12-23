import { alpha, createTheme } from "@mui/material/styles";

import { background, createShadow, darkMetricTint, darkTint, font, metrics, type Mode, radius, tintScale, tour } from "./tokens";

type Radius = typeof radius;
type Shadow = ReturnType<typeof createShadow>;

declare module "@mui/material/styles" {
  interface Theme {
    radius: Radius;
    shadow: Shadow;
    tour: { railWidth: number; contentWidth: number; hintColor: string };
  }
  interface ThemeOptions {
    radius?: Radius;
    shadow?: Shadow;
    tour?: { railWidth: number; contentWidth: number; hintColor: string };
  }
  // Tinted surface (`50`) and its border (`200`), e.g. `theme.palette.primary[50]`.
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

export type MetricName = keyof typeof metrics;
type MetricPalette = Record<MetricName, { main: string; 50: string; 200: string }>;

const createMetricPalette = (mode: Mode): MetricPalette => {
  if (mode === "light") return metrics;

  const toDark = ({ main }: { main: string }) => ({ main, 50: alpha(main, darkMetricTint[50]), 200: alpha(main, darkMetricTint[200]) });
  return {
    traces: toDark(metrics.traces),
    tokens: toDark(metrics.tokens),
    cost: toDark(metrics.cost),
    evals: toDark(metrics.evals),
    successRate: toDark(metrics.successRate),
  };
};

/** MUI's default color plus the `50`/`200` tints: its own color scale in light mode, a translucent `main` in dark mode. */
const createPaletteColor = (mode: Mode, name: keyof typeof tintScale) => {
  const color = createTheme({ palette: { mode } }).palette[name];
  const tints = tintScale[name];

  return {
    ...color,
    50: mode === "light" ? tints[50] : alpha(color.main, darkTint[50]),
    200: mode === "light" ? tints[200] : alpha(color.main, darkTint[200]),
  };
};

const createAppTheme = (mode: Mode) => {
  const primary = createPaletteColor(mode, "primary");

  return createTheme({
    radius,
    shadow: createShadow(mode, primary.main),
    shape: { borderRadius: parseInt(radius.control) },
    palette: {
      mode,
      primary,
      secondary: createPaletteColor(mode, "secondary"),
      error: createPaletteColor(mode, "error"),
      warning: createPaletteColor(mode, "warning"),
      info: createPaletteColor(mode, "info"),
      success: createPaletteColor(mode, "success"),
      metrics: createMetricPalette(mode),
      background: background[mode],
    },
    typography: { fontFamily: font.sans, fontFamilyMonospace: font.mono },
    tour: { ...tour, hintColor: tour.hintColor[mode] },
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
};

export const lightTheme = createAppTheme("light");
export const darkTheme = createAppTheme("dark");
