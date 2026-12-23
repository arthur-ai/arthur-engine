import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import DeleteIcon from "@mui/icons-material/Delete";
import { Box, Button, CircularProgress, Stack, Typography, Link as MuiLink, ButtonGroup } from "@mui/material";
import { Link, useParams } from "react-router";

import { StatusBadge } from "../components/status-badge";
import { useDeleteAgentExperiment } from "../hooks/useDeleteAgentExperiment";

import { EvalStatusChip, ExperimentEvalSummary } from "./components/eval-summary";
import { ExperimentHttpTemplate } from "./components/experiment-http-template";
import { ExperimentProgressSummary } from "./components/experiment-progress-summary";
import { TestCases } from "./components/test-cases";
import { usePollAgentExperiment } from "./hooks/usePollAgentExperiment";

import { getContentHeight } from "@/constants/layout";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { useTask } from "@/hooks/useTask";
import { track } from "@/services/analytics";
import { formatDateInTimezone, formatTimestampDuration } from "@/utils/formatters";

export const AgentExperimentDetail = () => {
  const { task } = useTask();
  const { experimentId } = useParams<{ experimentId: string }>();
  const { timezone, use24Hour } = useDisplaySettings();

  const { data: agentExperiment, isLoading } = usePollAgentExperiment(experimentId);

  const deleteAgentExperimentMutation = useDeleteAgentExperiment();

  if (isLoading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", alignItems: "center", height: getContentHeight() }}>
        <CircularProgress />
      </Box>
    );
  }

  if (!agentExperiment) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", alignItems: "center", height: getContentHeight() }}>
        <Typography
          sx={(theme) => ({
            color: theme.palette.text.secondary,
          })}
        >
          Experiment not found
        </Typography>
      </Box>
    );
  }

  return (
    <Stack sx={{ height: getContentHeight() }}>
      <Box
        sx={(theme) => ({
          px: 3,
          pt: 3,
          pb: 2,
          borderBottom: 1,
          borderColor: theme.palette.divider,
          backgroundColor: theme.palette.background.paper,
        })}
      >
        <Stack
          direction="row"
          sx={{
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          <Stack
            sx={{
              alignItems: "flex-start",
            }}
          >
            <Button
              component={Link}
              to={`/tasks/${task?.id}/test?section=agent-experiments`}
              size="small"
              variant="text"
              startIcon={<ArrowBackIcon />}
              color="inherit"
              sx={(theme) => ({ color: theme.palette.text.primary, mb: 2 })}
            >
              Back to Experiments
            </Button>
            <Stack
              sx={{
                mb: 1,
              }}
            >
              <Stack
                direction="row"
                sx={{
                  gap: 2,
                  alignItems: "center",
                }}
              >
                <Typography
                  variant="h5"
                  sx={(theme) => ({
                    color: theme.palette.text.primary,
                    fontWeight: "bold",
                  })}
                >
                  {agentExperiment.name}
                </Typography>
                <StatusBadge status={agentExperiment.status} />
                <EvalStatusChip experiment={agentExperiment} />
              </Stack>
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                {agentExperiment.description}
              </Typography>
            </Stack>
            <Stack
              direction="row"
              sx={{
                gap: 2,
              }}
            >
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                <span className="font-bold">Created:</span> {formatDateInTimezone(agentExperiment.created_at, timezone, { hour12: !use24Hour })}
              </Typography>
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                <span className="font-bold">Finished:</span> {formatDateInTimezone(agentExperiment.finished_at, timezone, { hour12: !use24Hour })}
              </Typography>
              {agentExperiment.finished_at && (
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                  })}
                >
                  <span className="font-bold">Duration:</span> {formatTimestampDuration(agentExperiment.created_at, agentExperiment.finished_at)}
                </Typography>
              )}
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                <span className="font-bold">Dataset:</span>{" "}
                <MuiLink
                  component={Link}
                  to={`/tasks/${task?.id}/datasets/${agentExperiment.dataset_ref.id}?version=${agentExperiment.dataset_ref.version}`}
                >
                  {agentExperiment.dataset_ref.name} (v{agentExperiment.dataset_ref.version})
                </MuiLink>
              </Typography>
            </Stack>
          </Stack>
          <ButtonGroup>
            <Button
              component={Link}
              to={`/tasks/${task?.id}/agent-experiments/new?template=${experimentId}`}
              variant="outlined"
              color="primary"
              startIcon={<ContentCopyIcon />}
              onClick={() => track("agent_experiment/copied", { experiment_id: experimentId })}
            >
              Copy to new experiment
            </Button>
            <Button
              loading={deleteAgentExperimentMutation.isPending}
              variant="outlined"
              color="error"
              startIcon={<DeleteIcon />}
              onClick={() => deleteAgentExperimentMutation.mutate(experimentId!)}
            >
              Delete
            </Button>
          </ButtonGroup>
        </Stack>
      </Box>
      <Box
        sx={{
          overflow: "auto",
        }}
      >
        <Stack
          sx={{
            gap: 2,
            p: 2,
          }}
        >
          <div className="grid grid-cols-2 gap-4 items-start">
            <ExperimentHttpTemplate experimentId={experimentId!} />
            <ExperimentProgressSummary experiment={agentExperiment} />
          </div>

          <ExperimentEvalSummary experiment={agentExperiment} />

          <Stack
            sx={{
              gap: 1,
            }}
          >
            <Typography
              variant="h6"
              sx={(theme) => ({
                color: theme.palette.text.primary,
                fontWeight: "bold",
              })}
            >
              Test Case Results
            </Typography>

            <TestCases experimentId={experimentId!} />
          </Stack>
        </Stack>
      </Box>
    </Stack>
  );
};
