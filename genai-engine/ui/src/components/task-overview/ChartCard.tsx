import { Box, Card, CardContent, Divider, Skeleton, Stack, Typography } from "@mui/material";

import type { MetricName } from "@/theme/mui-theme";

export interface ChartCardProps {
  icon: React.ReactNode;
  title: string;
  metric: MetricName;
  isLoading: boolean;
  children: React.ReactNode;
}

export const ChartCard = ({ icon, title, metric, isLoading, children }: ChartCardProps) => {
  return (
    <Card variant="outlined">
      <Box sx={{ px: 3, py: 2 }}>
        <Stack
          direction="row"
          spacing={1}
          sx={{
            alignItems: "center",
          }}
        >
          <Box sx={(theme) => ({ color: theme.palette.metrics[metric].main, display: "flex", alignItems: "center", fontSize: 18 })}>{icon}</Box>
          <Typography
            variant="subtitle1"
            sx={(theme) => ({
              fontWeight: 600,
              color: theme.palette.text.primary,
            })}
          >
            {title}
          </Typography>
        </Stack>
      </Box>
      <Divider />
      <CardContent sx={{ p: 3 }}>
        {isLoading ? <Skeleton variant="rectangular" height={256} sx={(theme) => ({ borderRadius: theme.radius.control })} /> : children}
      </CardContent>
    </Card>
  );
};
