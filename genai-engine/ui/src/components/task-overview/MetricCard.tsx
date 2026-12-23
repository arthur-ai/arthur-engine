import { Box, Paper, Skeleton, Stack, Typography } from "@mui/material";

import type { MetricName } from "@/theme/mui-theme";

export interface MetricCardProps {
  icon: React.ReactNode;
  label: string;
  value: string;
  subLabel: string;
  metric: MetricName;
  isLoading: boolean;
}

export const MetricCard = ({ icon, label, value, subLabel, metric, isLoading }: MetricCardProps) => {
  return (
    <Paper
      variant="outlined"
      sx={(theme) => ({
        p: 2.5,
        bgcolor: theme.palette.metrics[metric][50],
        borderColor: theme.palette.metrics[metric][200],
      })}
    >
      <Stack spacing={1}>
        <Stack
          direction="row"
          spacing={1}
          sx={{
            alignItems: "center",
          }}
        >
          <Box sx={(theme) => ({ color: theme.palette.metrics[metric].main, display: "flex", alignItems: "center", fontSize: 18 })}>{icon}</Box>
          <Typography
            variant="body2"
            sx={(theme) => ({
              fontWeight: 500,
              color: theme.palette.metrics[metric].main,
            })}
          >
            {label}
          </Typography>
        </Stack>
        {isLoading ? (
          <Skeleton variant="text" width={80} height={40} />
        ) : (
          <Typography
            variant="h4"
            sx={(theme) => ({
              fontWeight: 700,
              color: theme.palette.text.primary,
            })}
          >
            {value}
          </Typography>
        )}
        <Typography
          variant="caption"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
          })}
        >
          {subLabel}
        </Typography>
      </Stack>
    </Paper>
  );
};
