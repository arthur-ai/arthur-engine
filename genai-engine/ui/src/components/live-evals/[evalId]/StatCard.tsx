import { Box, Paper, Stack, Typography } from "@mui/material";
import type { Theme } from "@mui/material/styles";

export interface StatCardProps {
  icon: React.ReactNode;
  label: string;
  value: string | number;
  subValue?: string;
  color?: "default" | "success" | "error" | "warning" | "info";
}

const colorMap: Record<NonNullable<StatCardProps["color"]>, (theme: Theme) => string> = {
  default: (theme) => theme.palette.text.secondary,
  success: (theme) => theme.palette.success.main,
  error: (theme) => theme.palette.error.main,
  warning: (theme) => theme.palette.warning.main,
  info: (theme) => theme.palette.info.main,
};

export const StatCard = ({ icon, label, value, subValue, color = "default" }: StatCardProps) => {
  return (
    <Paper variant="outlined" sx={{ p: 2.5, flex: 1, minWidth: 160 }}>
      <Stack
        direction="row"
        spacing={1.5}
        sx={{
          alignItems: "flex-start",
        }}
      >
        <Box sx={(theme) => ({ color: colorMap[color](theme), mt: 0.5 })}>{icon}</Box>
        <Stack spacing={0.5}>
          <Typography
            variant="caption"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              textTransform: "uppercase",
              letterSpacing: 0.5,
              fontSize: "0.65rem",
            })}
          >
            {label}
          </Typography>
          <Typography
            variant="h5"
            sx={(theme) => ({
              color: colorMap[color](theme),
              fontWeight: 600,
            })}
          >
            {value}
          </Typography>
          {subValue && (
            <Typography
              variant="caption"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
              })}
            >
              {subValue}
            </Typography>
          )}
        </Stack>
      </Stack>
    </Paper>
  );
};
