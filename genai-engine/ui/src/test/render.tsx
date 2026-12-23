import { ThemeProvider } from "@mui/material/styles";
import { render as baseRender, type RenderOptions } from "@testing-library/react";

import { lightTheme } from "@/theme/mui-theme";

export * from "@testing-library/react";

/** Testing Library's `render` inside the app's theme: MUI's default theme lacks the keys our styles read. */
export const render = (ui: React.ReactNode, { wrapper: Wrapper, ...options }: Omit<RenderOptions, "queries"> = {}) =>
  baseRender(ui, {
    ...options,
    wrapper: ({ children }) => <ThemeProvider theme={lightTheme}>{Wrapper ? <Wrapper>{children}</Wrapper> : children}</ThemeProvider>,
  });
