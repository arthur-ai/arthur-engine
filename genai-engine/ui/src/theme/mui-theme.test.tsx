import Box from "@mui/material/Box";
import { ThemeProvider } from "@mui/material/styles";
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { darkTheme, lightTheme } from "./mui-theme";
import { cssVariables } from "./tokens";

const COLORS = ["primary", "secondary", "error", "warning", "info", "success"] as const;

const themes = [
  ["light", lightTheme],
  ["dark", darkTheme],
] as const;

describe.each(themes)("%s theme", (_mode, theme) => {
  const renderBox = (sx: React.ComponentProps<typeof Box>["sx"]) => {
    const { container } = render(
      <ThemeProvider theme={theme}>
        <Box sx={sx} />
      </ThemeProvider>
    );
    return getComputedStyle(container.firstElementChild!);
  };

  // An sx path the theme doesn't define is emitted as-is and dropped by the browser.
  it.each(COLORS)("resolves the %s tint and tint border", (color) => {
    const unset = renderBox({}).backgroundColor;

    expect(renderBox({ backgroundColor: `${color}.50` }).backgroundColor).not.toBe(unset);
    expect(renderBox({ backgroundColor: `${color}.200` }).backgroundColor).not.toBe(unset);
  });

  it.each(["traces", "tokens", "cost", "evals", "successRate"] as const)("resolves the %s metric colors", (metric) => {
    const unset = renderBox({}).backgroundColor;

    for (const shade of ["main", "50", "200"]) {
      expect(renderBox({ backgroundColor: `metrics.${metric}.${shade}` }).backgroundColor).not.toBe(unset);
    }
  });

  it("reads a named corner as a length and keeps shape.borderRadius equal to the control corner", () => {
    expect(renderBox({ borderRadius: theme.radius.card }).borderRadius).toBe("8px");
    expect(renderBox({ borderRadius: 1 }).borderRadius).toBe(theme.radius.control);
  });

  it("resolves the monospace font path", () => {
    expect(renderBox({ fontFamily: "fontFamilyMonospace" }).fontFamily).toBe(theme.typography.fontFamilyMonospace);
  });
});

// index.css paints the body with this variable before React mounts, CssBaseline with the theme from then on.
it("paints the first frame in each theme's page background", () => {
  const [light, dark] = cssVariables.split(".dark");

  expect(light).toContain(`--background: ${lightTheme.palette.background.default};`);
  expect(dark).toContain(`--background: ${darkTheme.palette.background.default};`);
});
