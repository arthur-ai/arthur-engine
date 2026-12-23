import AddIcon from "@mui/icons-material/Add";
import LiveTvOutlinedIcon from "@mui/icons-material/LiveTvOutlined";
import UpdateIcon from "@mui/icons-material/Update";
import { Box, Button, Chip, Link as MuiLink, Stack, Table, TableBody, TableCell, TableHead, TableRow, Tooltip, Typography } from "@mui/material";
import { useState } from "react";
import { Link, useNavigate } from "react-router";

import { LiveEvalActions } from "@/components/live-evals/components/actions";
import { EditFormDialog } from "@/components/live-evals/components/edit-form";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import type { ContinuousEvalResponse } from "@/lib/api-client/api-client";
import { formatDateInTimezone } from "@/utils/formatters";

interface EvaluatorPipelinesPanelProps {
  taskId: string;
  evalName: string;
  latestVersion: number;
  pipelines: ContinuousEvalResponse[];
}

export const EvaluatorPipelinesPanel = ({ taskId, evalName, latestVersion, pipelines }: EvaluatorPipelinesPanelProps) => {
  const { timezone, use24Hour } = useDisplaySettings();
  const navigate = useNavigate();
  const [editCEId, setEditCEId] = useState<string | undefined>();

  const handleAddContinuousEval = () => {
    navigate(`/tasks/${taskId}/continuous-evals/new?evalName=${encodeURIComponent(evalName)}&evalVersion=${latestVersion}`);
  };

  if (pipelines.length === 0) {
    return (
      <Stack
        sx={{
          alignItems: "center",
          justifyContent: "center",
          gap: 1.5,
          py: 4,
          px: 3,
        }}
      >
        <LiveTvOutlinedIcon sx={(theme) => ({ fontSize: 40, color: theme.palette.text.secondary })} />
        <Typography
          variant="body2"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
            textAlign: "center",
          })}
        >
          No continuous evals yet. Add one to start running this evaluator automatically on incoming traces.
        </Typography>
        <Button variant="contained" size="small" startIcon={<AddIcon />} onClick={handleAddContinuousEval}>
          Continuous Eval
        </Button>
      </Stack>
    );
  }

  return (
    <Box>
      <Table size="small">
        <TableHead>
          <TableRow sx={(theme) => ({ bgcolor: theme.palette.action.hover })}>
            <TableCell sx={{ fontWeight: 600, py: 1 }}>Continuous Eval</TableCell>
            <TableCell sx={{ fontWeight: 600, py: 1 }}>Status</TableCell>
            <TableCell sx={{ fontWeight: 600, py: 1 }}>Description</TableCell>
            <TableCell sx={{ fontWeight: 600, py: 1 }}>Version</TableCell>
            <TableCell sx={{ fontWeight: 600, py: 1 }}>Created</TableCell>
            <TableCell sx={{ fontWeight: 600, py: 1 }} />
          </TableRow>
        </TableHead>
        <TableBody>
          {pipelines.map((ce) => {
            const isStale = (ce.llm_eval_version ?? 0) < latestVersion;

            return (
              <TableRow key={ce.id} hover>
                <TableCell>
                  <MuiLink component={Link} to={`/tasks/${taskId}/continuous-evals/${ce.id}`} underline="hover">
                    <Typography
                      variant="body2"
                      sx={{
                        fontWeight: 500,
                      }}
                    >
                      {ce.name}
                    </Typography>
                  </MuiLink>
                </TableCell>

                <TableCell>
                  <Chip label={ce.enabled ? "Enabled" : "Disabled"} color={ce.enabled ? "success" : "default"} size="small" />
                </TableCell>

                <TableCell sx={{ maxWidth: 200 }}>
                  {ce.description ? (
                    <Tooltip title={ce.description}>
                      <Typography
                        variant="body2"
                        sx={(theme) => ({
                          color: theme.palette.text.secondary,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                          maxWidth: 180,
                        })}
                      >
                        {ce.description}
                      </Typography>
                    </Tooltip>
                  ) : (
                    <Typography
                      variant="body2"
                      sx={(theme) => ({
                        color: theme.palette.text.disabled,
                      })}
                    >
                      —
                    </Typography>
                  )}
                </TableCell>

                <TableCell>
                  <Stack
                    direction="row"
                    sx={{
                      alignItems: "center",
                      gap: 0.75,
                    }}
                  >
                    <Chip
                      label={`v${ce.llm_eval_version}`}
                      size="small"
                      variant="outlined"
                      color={isStale ? "warning" : "default"}
                      sx={{ height: 20, fontSize: "0.7rem" }}
                    />
                    {isStale && (
                      <Tooltip title={`Evaluator is now at v${latestVersion}. Edit this continuous eval to upgrade.`}>
                        <UpdateIcon sx={(theme) => ({ fontSize: 14, color: theme.palette.warning.main, cursor: "help" })} />
                      </Tooltip>
                    )}
                  </Stack>
                </TableCell>

                <TableCell>
                  <Typography
                    variant="caption"
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      whiteSpace: "nowrap",
                    })}
                  >
                    {formatDateInTimezone(ce.created_at, timezone, { hour12: !use24Hour })}
                  </Typography>
                </TableCell>

                <TableCell align="right">
                  <LiveEvalActions config={ce} onEdit={setEditCEId} />
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>

      <Box sx={(theme) => ({ p: 1.5, borderTop: "1px solid", borderColor: theme.palette.divider })}>
        <Button variant="outlined" size="small" startIcon={<AddIcon />} onClick={handleAddContinuousEval}>
          Continuous Eval
        </Button>
      </Box>

      <EditFormDialog continuousEvalId={editCEId} onClose={() => setEditCEId(undefined)} />
    </Box>
  );
};
