import type { SxProps, Theme } from "@mui/material/styles";

/** The array form of `sx`. */
type SxArray = Extract<SxProps<Theme>, ReadonlyArray<unknown>>;

/**
 * An `sx` value as an array, to combine it with other styles: `sx={[{ … }, ...toSxArray(sx)]}`. Spreading `sx` into an
 * object drops a callback or an array.
 */
export const toSxArray = (sx?: SxProps<Theme>): SxArray => {
  if (!sx) return [];

  return Array.isArray(sx) ? (sx as SxArray) : ([sx] as SxArray);
};
