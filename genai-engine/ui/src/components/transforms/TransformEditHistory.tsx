import HistoryIcon from "@mui/icons-material/History";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import CircularProgress from "@mui/material/CircularProgress";
import Divider from "@mui/material/Divider";
import Typography from "@mui/material/Typography";

import { TraceTransformVersionResponse, useTransformVersions } from "./hooks/useTransformVersions";

interface TransformEditHistoryProps {
  transformId: string;
}

function formatTimestamp(isoString: string): string {
  return new Date(isoString).toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function summarizeChange(version: { definition: object; version_number: number }): string {
  const snapshot = version.definition as Record<string, unknown>;
  const variables = snapshot.variables;
  if (Array.isArray(variables)) {
    return `${variables.length} variable${variables.length !== 1 ? "s" : ""}`;
  }
  return "Config updated";
}

export const TransformEditHistory: React.FC<TransformEditHistoryProps> = ({ transformId }) => {
  const { data: versions = [], isLoading, error } = useTransformVersions(transformId);

  if (isLoading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  if (error) {
    return (
      <Alert severity="error" sx={{ mt: 1 }}>
        Failed to load edit history
      </Alert>
    );
  }

  if (versions.length === 0) {
    return (
      <Box sx={(theme) => ({ display: "flex", alignItems: "center", gap: 1, py: 2, color: theme.palette.text.secondary })}>
        <HistoryIcon fontSize="small" />
        <Typography variant="body2">No edit history yet</Typography>
      </Box>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0 }}>
      {versions.map((version: TraceTransformVersionResponse, idx: number) => (
        <Box key={version.id}>
          <Box
            sx={{
              display: "flex",
              alignItems: "flex-start",
              justifyContent: "space-between",
              py: 1.5,
              px: 0,
            }}
          >
            <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1.5, flex: 1, minWidth: 0 }}>
              <Box
                sx={(theme) => ({
                  mt: 0.25,
                  minWidth: 28,
                  height: 20,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  backgroundColor: theme.palette.primary[50],
                  // eslint-disable-next-line theme/no-shape-literals -- between two corners of the scale; used only here
                  borderRadius: "3px",
                  px: 0.75,
                })}
              >
                <Typography variant="caption" sx={(theme) => ({ fontWeight: 600, color: theme.palette.primary.main, lineHeight: 1 })}>
                  v{version.version_number}
                </Typography>
              </Box>
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Typography variant="body2" sx={(theme) => ({ fontWeight: 500, color: theme.palette.text.primary })}>
                  {summarizeChange(version)}
                </Typography>
              </Box>
            </Box>
            <Typography
              variant="caption"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
                whiteSpace: "nowrap",
                ml: 2,
                flexShrink: 0,
              })}
            >
              {formatTimestamp(version.created_at)}
            </Typography>
          </Box>
          {idx < versions.length - 1 && <Divider />}
        </Box>
      ))}
    </Box>
  );
};

export default TransformEditHistory;
