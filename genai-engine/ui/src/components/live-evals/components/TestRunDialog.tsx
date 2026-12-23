import { CopyableChip, formatCost } from "@arthur/shared-components";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutlineOutlined";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutlineOutlined";
import OpenInNewIcon from "@mui/icons-material/OpenInNew";
import {
  Alert,
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  LinearProgress,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { createMRTColumnHelper, MaterialReactTable, useMaterialReactTable } from "material-react-table";
import { useCallback, useMemo, useState } from "react";
import { Link } from "react-router";

import { useCreateTestRun, useTestRun, useTestRunResults } from "../hooks/useTestRun";

import { Details } from "@/components/live-evals/components/results/components/details";
import { serializeDrawerTarget } from "@/components/traces/hooks/useDrawerTarget";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import type { AgenticAnnotationResponse } from "@/lib/api-client/api-client";
import { MAX_TRACES_PER_TEST_RUN } from "@/lib/constants";
import { getStatusChipSx } from "@/utils/statusChipStyles";

const columnHelper = createMRTColumnHelper<AgenticAnnotationResponse>();

type Props = {
  open: boolean;
  onClose: () => void;
  evalId: string;
  evalName: string;
  taskId: string;
  testRunId?: string;
};

function parseTraceIds(raw: string): string[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export const TestRunDialog = ({ open, onClose, evalId, evalName, taskId, testRunId: externalTestRunId }: Props) => {
  const { currency } = useDisplaySettings();

  // Setup phase state
  const [traceIdsInput, setTraceIdsInput] = useState("");
  const [internalTestRunId, setInternalTestRunId] = useState<string | undefined>();
  const [selectedAnnotationId, setSelectedAnnotationId] = useState("");

  const testRunId = externalTestRunId ?? internalTestRunId;

  const createMutation = useCreateTestRun(evalId);
  const testRunQuery = useTestRun(testRunId);
  const testRun = testRunQuery.data;
  const isRunning = testRun?.status === "running";
  const resultsQuery = useTestRunResults(testRunId);

  const parsedIds = useMemo(() => parseTraceIds(traceIdsInput), [traceIdsInput]);
  const tooMany = parsedIds.length > MAX_TRACES_PER_TEST_RUN;
  const isEmpty = parsedIds.length === 0;

  const handleRun = useCallback(async () => {
    const unique = [...new Set(parsedIds)];
    const result = await createMutation.mutateAsync(unique);
    setInternalTestRunId(result.id);
  }, [parsedIds, createMutation]);

  const handleClose = () => {
    setTraceIdsInput("");
    setInternalTestRunId(undefined);
    setSelectedAnnotationId("");
    onClose();
  };

  const progress = testRun ? (testRun.total_count > 0 ? (testRun.completed_count / testRun.total_count) * 100 : 0) : 0;

  const columns = useMemo(
    () => [
      columnHelper.accessor("trace_id", {
        header: "Trace ID",
        Cell: ({ cell }) => (
          <CopyableChip label={cell.getValue()} sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontSize: "0.75rem" })} />
        ),
      }),
      columnHelper.accessor("run_status", {
        header: "Status",
        Cell: ({ cell }) => {
          const status = cell.getValue();
          return status ? (
            <Chip label={status} size="small" variant="outlined" sx={getStatusChipSx(status)} />
          ) : (
            <Typography variant="body2">—</Typography>
          );
        },
      }),
      columnHelper.accessor("annotation_score", {
        header: "Score",
        Cell: ({ cell }) => {
          const score = cell.getValue();
          return <Typography variant="body2">{score != null ? score : "—"}</Typography>;
        },
      }),
      columnHelper.accessor("annotation_description", {
        header: "Reason",
        size: 300,
        Cell: ({ cell }) => {
          const desc = cell.getValue();
          return (
            <Typography variant="body2" sx={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", maxWidth: 280 }}>
              {desc || "—"}
            </Typography>
          );
        },
      }),
      columnHelper.accessor("cost", {
        header: "Cost",
        Cell: ({ cell }) => {
          const cost = cell.getValue();
          return <Typography variant="body2">{cost != null ? formatCost(cost, currency) : "—"}</Typography>;
        },
      }),
      columnHelper.display({
        id: "view_trace",
        header: "",
        size: 48,
        Cell: ({ row }) => (
          <Tooltip title="View trace">
            <IconButton
              size="small"
              component={Link}
              to={`/tasks/${taskId}/traces${serializeDrawerTarget({ target: "trace", id: row.original.trace_id })}`}
              onClick={(e: React.MouseEvent) => e.stopPropagation()}
            >
              <OpenInNewIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        ),
      }),
    ],
    [taskId, currency]
  );

  const resultsData = resultsQuery.data?.annotations ?? [];

  const table = useMaterialReactTable({
    columns,
    data: resultsData,
    enableTopToolbar: false,
    enableColumnActions: false,
    enableColumnFilters: false,
    enableGlobalFilter: false,
    enableSorting: false,
    enablePagination: false,
    muiTablePaperProps: { elevation: 0, sx: { border: "none" } },
    muiTableBodyRowProps: ({ row }) => ({
      onClick: () => setSelectedAnnotationId(row.original.id),
      sx: { cursor: "pointer" },
    }),
  });

  const isSetupPhase = !testRunId;

  return (
    <>
      <Dialog open={open} onClose={handleClose} maxWidth="lg" fullWidth>
        <DialogTitle>Test: {evalName}</DialogTitle>
        <DialogContent>
          {isSetupPhase ? (
            <Stack spacing={2} sx={{ mt: 1 }}>
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                Paste trace IDs to test this eval against. Results are stored separately and won't affect production annotations.
              </Typography>
              <TextField
                multiline
                minRows={4}
                maxRows={12}
                variant="filled"
                label="Trace IDs"
                placeholder="Paste trace IDs, one per line or comma-separated"
                value={traceIdsInput}
                onChange={(e) => setTraceIdsInput(e.target.value)}
                error={tooMany}
                helperText={
                  tooMany
                    ? `Maximum ${MAX_TRACES_PER_TEST_RUN} traces allowed`
                    : `${parsedIds.length} trace${parsedIds.length !== 1 ? "s" : ""} (max ${MAX_TRACES_PER_TEST_RUN})`
                }
              />
            </Stack>
          ) : (
            <Stack spacing={2} sx={{ mt: 1 }}>
              {/* Progress */}
              <Box>
                <Stack
                  direction="row"
                  sx={{
                    justifyContent: "space-between",
                    alignItems: "center",
                    mb: 1,
                  }}
                >
                  <Typography
                    variant="body2"
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                    })}
                  >
                    {testRun ? `${testRun.completed_count} / ${testRun.total_count} completed` : "Starting..."}
                  </Typography>
                  {testRun && !isRunning && (
                    <Typography
                      variant="body2"
                      sx={{
                        fontWeight: 600,
                      }}
                    >
                      {testRun.status === "completed" ? "Completed" : "Completed with issues"}
                    </Typography>
                  )}
                </Stack>
                <LinearProgress variant="determinate" value={progress} sx={(theme) => ({ borderRadius: theme.radius.control, height: 6 })} />
              </Box>

              {/* Summary chips */}
              {testRun && (
                <Stack
                  direction="row"
                  sx={{
                    gap: 1,
                    flexWrap: "wrap",
                  }}
                >
                  {testRun.passed_count > 0 && <Chip label={`${testRun.passed_count} passed`} size="small" color="success" variant="outlined" />}
                  {testRun.failed_count > 0 && <Chip label={`${testRun.failed_count} failed`} size="small" color="error" variant="outlined" />}
                  {testRun.error_count > 0 && <Chip label={`${testRun.error_count} errors`} size="small" color="warning" variant="outlined" />}
                  {testRun.skipped_count > 0 && <Chip label={`${testRun.skipped_count} skipped`} size="small" variant="outlined" />}
                </Stack>
              )}

              {/* Completion banner */}
              {testRun && !isRunning && (
                <Alert
                  severity={testRun.error_count > 0 || testRun.skipped_count > 0 ? "warning" : testRun.failed_count > 0 ? "info" : "success"}
                  icon={
                    testRun.error_count === 0 && testRun.skipped_count === 0 && testRun.failed_count === 0 ? (
                      <CheckCircleOutlineIcon />
                    ) : (
                      <ErrorOutlineIcon />
                    )
                  }
                >
                  {testRun.passed_count === testRun.total_count
                    ? "All test cases passed!"
                    : testRun.error_count > 0 || testRun.skipped_count > 0
                      ? `Completed with ${testRun.error_count} error(s) and ${testRun.skipped_count} skipped. Check individual results for details.`
                      : `${testRun.passed_count} passed, ${testRun.failed_count} failed out of ${testRun.total_count} traces.`}
                </Alert>
              )}

              {/* Results table */}
              <MaterialReactTable table={table} />
            </Stack>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={handleClose}>{isSetupPhase ? "Cancel" : "Close"}</Button>
          {isSetupPhase && (
            <Button variant="contained" onClick={handleRun} disabled={isEmpty || tooMany || createMutation.isPending}>
              {createMutation.isPending ? "Starting..." : "Run Test"}
            </Button>
          )}
        </DialogActions>
      </Dialog>

      {/* Annotation detail dialog */}
      <Dialog open={!!selectedAnnotationId} onClose={() => setSelectedAnnotationId("")} maxWidth="xl" fullWidth>
        <Details annotationId={selectedAnnotationId || undefined} onClose={() => setSelectedAnnotationId("")} onRerunComplete={() => {}} />
      </Dialog>
    </>
  );
};
