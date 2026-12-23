import type { SxProps, Theme } from "@mui/material/styles";

interface StatusColors {
  color: (theme: Theme) => string;
  bgColor?: (theme: Theme) => string;
}

/**
 * Comprehensive color map for all status types used across the application
 */
const STATUS_COLOR_MAP: Record<string, StatusColors> = {
  // Experiment statuses
  queued: { color: (theme) => theme.palette.text.secondary },
  running: { color: (theme) => theme.palette.primary.main, bgColor: (theme) => theme.palette.primary[50] },
  evaluating: { color: (theme) => theme.palette.info.main, bgColor: (theme) => theme.palette.info[50] },
  completed: { color: (theme) => theme.palette.success.main },
  failed: { color: (theme) => theme.palette.error.main },

  // Eval/Annotation statuses
  pending: { color: (theme) => theme.palette.text.secondary },
  passed: { color: (theme) => theme.palette.success.main },
  error: { color: (theme) => theme.palette.error.main },
  skipped: { color: (theme) => theme.palette.text.secondary },

  // Generic statuses
  default: { color: (theme) => theme.palette.text.secondary },
  primary: { color: (theme) => theme.palette.primary.main },
  info: { color: (theme) => theme.palette.info.main },
  success: { color: (theme) => theme.palette.success.main },
};

/**
 * Get MUI sx props for status chip styling based on status string
 */
export function getStatusChipSx(status: string | undefined | null): SxProps<Theme> {
  if (!status) return {};

  const normalizedStatus = status.toLowerCase();
  const colors = STATUS_COLOR_MAP[normalizedStatus] || STATUS_COLOR_MAP.default;

  return (theme) => ({
    backgroundColor: colors.bgColor?.(theme) ?? "transparent",
    color: colors.color(theme),
    borderColor: colors.color(theme),
    borderWidth: 1,
    borderStyle: "solid",
    textTransform: "capitalize",
    fontWeight: 500,
  });
}

/**
 * Get MUI color prop value for status
 */
export function getStatusColor(status: string | undefined | null): "default" | "primary" | "info" | "success" | "error" {
  if (!status) return "default";

  const normalizedStatus = status.toLowerCase();

  switch (normalizedStatus) {
    case "queued":
    case "pending":
      return "default";
    case "running":
      return "primary";
    case "evaluating":
      return "info";
    case "completed":
    case "passed":
    case "success":
      return "success";
    case "failed":
    case "error":
      return "error";
    default:
      return "default";
  }
}
