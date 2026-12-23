import { CopyableChip, MustacheHighlightedTextField, formatCost } from "@arthur/shared-components";
import AccessTimeIcon from "@mui/icons-material/AccessTime";
import AttachMoneyIcon from "@mui/icons-material/AttachMoney";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import ErrorIcon from "@mui/icons-material/Error";
import RestartAltIcon from "@mui/icons-material/RestartAlt";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  LinearProgress,
  Paper,
  Typography,
} from "@mui/material";
import type { Theme } from "@mui/material/styles";

import { useEval } from "@/components/evaluators/hooks/useEval";
import { useAnnotation } from "@/components/live-evals/hooks/useAnnotation";
import { useRerunContinuousEval } from "@/components/live-evals/hooks/useRerunContinuousEval";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { useTask } from "@/hooks/useTask";
import { formatDateInTimezone } from "@/utils/formatters";

type Props = {
  annotationId?: string;
  onClose: () => void;
  onRerunComplete: () => void;
  rerunOnMount?: boolean;
};

export const Details = ({ annotationId, onClose, rerunOnMount = false, onRerunComplete }: Props) => {
  const { task } = useTask();
  const { currency, timezone, use24Hour } = useDisplaySettings();

  const { data, isLoading } = useAnnotation(annotationId!);

  const rerunMutation = useRerunContinuousEval({ annotationId: annotationId!, rerunOnMount, onSuccess: onRerunComplete });

  const { eval: evalData, isLoading: isLoadingEval } = useEval(task?.id, data?.eval_name ?? undefined, data?.eval_version?.toString() ?? undefined);
  const instructions = evalData?.instructions;

  const getStatusChip = (status: string) => {
    const isPassed = status === "passed";
    return (
      <Chip
        icon={isPassed ? <CheckCircleIcon /> : <ErrorIcon />}
        label={status.toUpperCase()}
        color={isPassed ? "success" : "error"}
        size="small"
        sx={{ fontWeight: 600 }}
      />
    );
  };

  const getScoreColor = (theme: Theme, score: number) => {
    if (score >= 0.8) return theme.palette.success.main;
    if (score >= 0.5) return theme.palette.warning.main;
    return theme.palette.error.main;
  };

  const isPending = data?.run_status === "pending";

  return (
    <>
      <DialogTitle>
        <Typography
          variant="h6"
          sx={{
            fontWeight: 600,
          }}
        >
          Annotation Details
        </Typography>
      </DialogTitle>

      {isPending ? <LinearProgress /> : null}

      <DialogContent dividers>
        {isLoading ? (
          <Box className="flex items-center justify-center py-12">
            <CircularProgress />
          </Box>
        ) : data ? (
          <Box className="flex flex-col gap-4">
            {/* Error Alert with Rerun Action */}
            {data.run_status === "error" && (
              <Alert
                severity="error"
                action={
                  <Button
                    color="inherit"
                    size="small"
                    startIcon={<RestartAltIcon />}
                    onClick={() => rerunMutation.mutate(data.id)}
                    loading={rerunMutation.isPending}
                  >
                    Rerun
                  </Button>
                }
              >
                This evaluation failed. You can retry it.
              </Alert>
            )}

            {/* Status, Score, and Eval Name Section */}
            <Box className="grid grid-cols-1 md:grid-cols-3 gap-3">
              {data.run_status && (
                <Paper variant="outlined" sx={{ p: 2, opacity: isPending ? 0.5 : 1 }}>
                  <Typography
                    variant="caption"
                    gutterBottom
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      display: "block",
                    })}
                  >
                    Status
                  </Typography>
                  {getStatusChip(data.run_status)}
                </Paper>
              )}

              {data.annotation_score != null && (
                <Paper variant="outlined" sx={{ p: 2 }}>
                  <Typography
                    variant="caption"
                    gutterBottom
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      display: "block",
                    })}
                  >
                    Score
                  </Typography>
                  <Typography
                    variant="h5"
                    sx={(theme) => ({
                      fontWeight: 700,
                      color: getScoreColor(theme, data.annotation_score!),
                    })}
                  >
                    {data.annotation_score}
                  </Typography>
                </Paper>
              )}

              {data.eval_name && (
                <Paper variant="outlined" sx={{ p: 2 }}>
                  <Typography
                    variant="caption"
                    gutterBottom
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      display: "block",
                    })}
                  >
                    Eval Name
                  </Typography>
                  <Box className="flex items-center gap-1">
                    <Chip label={data.eval_name} size="small" color="primary" variant="outlined" sx={{ fontWeight: 500 }} />
                    {data.eval_version != null && <Chip label={`v${data.eval_version}`} size="small" variant="outlined" sx={{ fontWeight: 500 }} />}
                  </Box>
                </Paper>
              )}
            </Box>

            {/* Explanation */}
            {data.annotation_description && (
              <Box>
                <Typography
                  variant="subtitle2"
                  gutterBottom
                  sx={{
                    fontWeight: 600,
                  }}
                >
                  Explanation
                </Typography>
                <Paper
                  variant="outlined"
                  sx={(theme) => ({
                    p: 2,
                    backgroundColor: theme.palette.action.hover,
                    borderRadius: theme.radius.control,
                  })}
                >
                  <Typography variant="body2" sx={{ whiteSpace: "pre-wrap", lineHeight: 1.6 }}>
                    {data.annotation_description}
                  </Typography>
                </Paper>
              </Box>
            )}

            {/* Eval Instructions */}
            {isLoadingEval ? (
              <Box>
                <Typography
                  variant="subtitle2"
                  gutterBottom
                  sx={{
                    fontWeight: 600,
                  }}
                >
                  Evaluation Criteria
                </Typography>
                <Paper variant="outlined" sx={{ p: 2, display: "flex", justifyContent: "center" }}>
                  <CircularProgress size={24} />
                </Paper>
              </Box>
            ) : instructions ? (
              <Box>
                <Typography
                  variant="subtitle2"
                  gutterBottom
                  sx={{
                    fontWeight: 600,
                  }}
                >
                  Evaluation Criteria
                </Typography>
                <Box
                  sx={{
                    "& .MuiTextField-root": {
                      display: "flex",
                      flexDirection: "column",
                    },
                    "& .MuiInputBase-root": {
                      maxHeight: 300,
                      alignItems: "flex-start",
                    },
                    "& .MuiInputBase-input": {
                      overflow: "auto !important",
                    },
                  }}
                >
                  <MustacheHighlightedTextField
                    value={instructions}
                    onChange={() => {}} // Read-only, no-op
                    disabled
                    multiline
                    minRows={4}
                    size="small"
                  />
                </Box>
              </Box>
            ) : null}

            <Divider />

            {/* Input Variables */}
            {data.input_variables && data.input_variables.length > 0 && (
              <Box>
                <Typography
                  variant="subtitle2"
                  gutterBottom
                  sx={{
                    fontWeight: 600,
                  }}
                >
                  Input Variables ({data.input_variables.length})
                </Typography>
                <Box className="flex flex-col gap-2">
                  {data.input_variables.map((variable: { name: string; value: string }, idx: number) => (
                    <Paper
                      key={idx}
                      variant="outlined"
                      sx={(theme) => ({
                        p: 2,
                        backgroundColor: theme.palette.action.hover,
                      })}
                    >
                      <Box className="flex items-center gap-2 mb-2">
                        <Chip label={variable.name} size="small" color="primary" variant="outlined" sx={{ fontWeight: 500 }} />
                      </Box>
                      <Box
                        component="pre"
                        sx={(theme) => ({
                          m: 0,
                          p: 1.5,
                          backgroundColor: theme.palette.background.paper,
                          borderRadius: theme.radius.control,
                          border: "1px solid",
                          borderColor: theme.palette.divider,
                          fontSize: 12,
                          fontFamily: theme.typography.fontFamilyMonospace,
                          overflow: "auto",
                          maxHeight: 200,
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-word",
                        })}
                      >
                        {variable.value}
                      </Box>
                    </Paper>
                  ))}
                </Box>
              </Box>
            )}

            <Divider />

            {/* Stats Row */}
            <Box>
              <Typography
                variant="subtitle2"
                gutterBottom
                sx={{
                  fontWeight: 600,
                }}
              >
                Metadata
              </Typography>
              <Box className="grid grid-cols-2 md:grid-cols-3 gap-3">
                <Paper variant="outlined" sx={{ p: 2, display: "flex", alignItems: "center", gap: 1.5 }}>
                  <AttachMoneyIcon color="action" />
                  <Box>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        display: "block",
                      })}
                    >
                      Cost
                    </Typography>
                    <Typography
                      variant="body1"
                      sx={{
                        fontWeight: 600,
                      }}
                    >
                      {data.cost != null ? formatCost(data.cost, currency) : "N/A"}
                    </Typography>
                  </Box>
                </Paper>

                <Paper variant="outlined" sx={{ p: 2, display: "flex", alignItems: "center", gap: 1.5 }}>
                  <AccessTimeIcon color="action" />
                  <Box>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        display: "block",
                      })}
                    >
                      Created
                    </Typography>
                    <Typography
                      variant="body2"
                      sx={{
                        fontWeight: 500,
                      }}
                    >
                      {data.created_at ? formatDateInTimezone(data.created_at, timezone, { hour12: !use24Hour }) : "N/A"}
                    </Typography>
                  </Box>
                </Paper>

                <Paper variant="outlined" sx={{ p: 2, display: "flex", alignItems: "center", gap: 1.5 }}>
                  <AccessTimeIcon color="action" />
                  <Box>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        display: "block",
                      })}
                    >
                      Updated
                    </Typography>
                    <Typography
                      variant="body2"
                      sx={{
                        fontWeight: 500,
                      }}
                    >
                      {data.updated_at ? formatDateInTimezone(data.updated_at, timezone, { hour12: !use24Hour }) : "N/A"}
                    </Typography>
                  </Box>
                </Paper>

                <Paper variant="outlined" sx={{ p: 2 }}>
                  <Typography
                    variant="caption"
                    gutterBottom
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      display: "block",
                    })}
                  >
                    Annotation Type
                  </Typography>
                  <Chip label={data.annotation_type} size="small" variant="outlined" sx={{ fontWeight: 500 }} />
                </Paper>
              </Box>
            </Box>

            <Divider />

            {/* IDs Section */}
            <Box>
              <Typography
                variant="subtitle2"
                gutterBottom
                sx={{
                  fontWeight: 600,
                }}
              >
                IDs
              </Typography>
              <Box className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <Paper variant="outlined" sx={{ p: 2 }}>
                  <Typography
                    variant="caption"
                    gutterBottom
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      display: "block",
                    })}
                  >
                    Annotation ID
                  </Typography>
                  <CopyableChip label={data.id} sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontSize: 12 })} />
                </Paper>

                <Paper variant="outlined" sx={{ p: 2 }}>
                  <Typography
                    variant="caption"
                    gutterBottom
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                      display: "block",
                    })}
                  >
                    Trace ID
                  </Typography>
                  <CopyableChip label={data.trace_id} sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontSize: 12 })} />
                </Paper>

                {data.continuous_eval_id && (
                  <Paper variant="outlined" sx={{ p: 2 }}>
                    <Typography
                      variant="caption"
                      gutterBottom
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        display: "block",
                      })}
                    >
                      Continuous Eval ID
                    </Typography>
                    <CopyableChip
                      label={data.continuous_eval_id}
                      sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontSize: 12 })}
                    />
                  </Paper>
                )}
              </Box>
            </Box>
          </Box>
        ) : (
          <Typography
            className="text-center py-8"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            No annotation data available
          </Typography>
        )}
      </DialogContent>

      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button onClick={onClose} variant="contained">
          Close
        </Button>
      </DialogActions>
    </>
  );
};
