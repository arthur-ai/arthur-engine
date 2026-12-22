import { alpha, type Theme } from "@mui/material/styles";

/** Shadow a sticky column casts over the columns that scroll under it. */
export const stickyColumnShadow = (side: "left" | "right") => (theme: Theme) =>
  `${side === "left" ? 2 : -2}px 0 4px ${alpha(theme.palette.common.black, theme.palette.mode === "dark" ? 0.3 : 0.1)}`;
