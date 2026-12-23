import { OpenInferenceSpanKind } from "@arizeai/openinference-semantic-conventions";
import {
  flattenSpans,
  getSpanDetailsStrategy,
  SpanDetails,
  SpanDetailsHeader,
  SpanDetailsPanels,
  SpanDetailsWidgets,
  SpanTree,
} from "@arthur/shared-components/traces";
import CloseIcon from "@mui/icons-material/Close";
import { Box, Button, Drawer, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import { CircularProgress } from "@mui/material";
import { useSuspenseQuery } from "@tanstack/react-query";
import { useSnackbar } from "notistack";
import { Suspense, useCallback, useMemo, useState } from "react";
import { useNavigate } from "react-router";

import { AttributePickerTree } from "@/components/live-evals/new/AttributePickerTree";
import { ContinuousEvalStepper, type PickerState } from "@/components/live-evals/new/ContinuousEvalStepper";
import { useApi } from "@/hooks/useApi";
import { useTask } from "@/hooks/useTask";
import type { NestedSpanWithMetricsResponse } from "@/lib/api-client/api-client";
import { queryKeys } from "@/lib/queryKeys";
import { getTrace } from "@/services/tracing";

type VariableRow = {
  variable_name: string;
  span_name: string;
  attribute_path: string;
  fallback: string;
  previewValue?: string;
};

type Props = {
  open: boolean;
  onClose: () => void;
  traceId: string;
};

export const ContinuousEvalDrawer = ({ open, onClose, traceId }: Props) => {
  return (
    <Drawer open={open} onClose={onClose} slotProps={{ paper: { sx: { width: "90%" } } }} anchor="right">
      {open && (
        <Suspense
          fallback={
            <Box sx={{ display: "flex", justifyContent: "center", alignItems: "center", height: "100%" }}>
              <CircularProgress />
            </Box>
          }
        >
          <ContinuousEvalDrawerContent traceId={traceId} onClose={onClose} />
        </Suspense>
      )}
    </Drawer>
  );
};

const ContinuousEvalDrawerContent = ({ traceId, onClose }: { traceId: string; onClose: () => void }) => {
  const api = useApi();
  const navigate = useNavigate();
  const { task } = useTask();
  const { enqueueSnackbar } = useSnackbar();

  // eslint-disable-next-line @tanstack/query/exhaustive-deps
  const { data: trace } = useSuspenseQuery({
    queryKey: queryKeys.traces.byId(traceId),
    queryFn: () => getTrace(api!, { traceId }),
  });

  const flatSpans = useMemo(() => flattenSpans(trace?.root_spans ?? []), [trace]);
  const [selectedSpanId, setSelectedSpanId] = useState<string | null>(trace?.root_spans?.[0]?.span_id ?? null);
  const [pickerState, setPickerState] = useState<PickerState>(null);
  const [inlineVariables, setInlineVariables] = useState<VariableRow[]>([]);

  const selectedSpan = useMemo(() => flatSpans.find((s) => s.span_id === selectedSpanId) ?? null, [flatSpans, selectedSpanId]);

  const handleStartPicking = useCallback((variableIndex: number, variableName: string) => {
    setPickerState({ variableIndex, variableName });
  }, []);

  const handleCancelPicking = useCallback(() => {
    setPickerState(null);
  }, []);

  const handlePickAttribute = useCallback((variableIndex: number, spanName: string, attributePath: string, previewValue: string) => {
    setInlineVariables((prev) => {
      const updated = [...prev];
      if (updated[variableIndex]) {
        updated[variableIndex] = {
          ...updated[variableIndex],
          span_name: spanName,
          attribute_path: attributePath,
          previewValue,
        };
      }
      return updated;
    });
    setPickerState(null);
  }, []);

  const handleSelectPathInPicker = useCallback(
    (path: string) => {
      if (!pickerState || !selectedSpan) return;

      const spanName = selectedSpan.span_name ?? "";
      const value = getValueAtPath(selectedSpan.raw_data, path);
      const previewValue = value !== undefined ? JSON.stringify(value) : "";

      handlePickAttribute(pickerState.variableIndex, spanName, path, previewValue);
    },
    [pickerState, selectedSpan, handlePickAttribute]
  );

  const handleSuccess = useCallback(
    (evalId: string) => {
      onClose();
      enqueueSnackbar("Continuous eval created", {
        variant: "success",
        action: () => (
          <Button size="small" color="inherit" onClick={() => navigate(`/tasks/${task?.id}/continuous-evals/${evalId}`)}>
            View Eval
          </Button>
        ),
      });
    },
    [onClose, enqueueSnackbar, navigate, task?.id]
  );

  return (
    <Stack direction="column" sx={{ height: "100%" }}>
      <Stack
        direction="row"
        sx={(theme) => ({
          alignItems: "center",
          justifyContent: "space-between",
          px: 2,
          py: 1,
          borderBottom: 1,
          borderColor: theme.palette.divider,
          backgroundColor: theme.palette.background.paper,
        })}
      >
        <Stack
          direction="row"
          sx={{
            alignItems: "center",
            gap: 1,
          }}
        >
          <Typography
            variant="subtitle1"
            sx={(theme) => ({
              fontWeight: 600,
              color: theme.palette.text.primary,
            })}
          >
            Create Continuous Eval from Trace
          </Typography>
          <Typography
            variant="caption"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              fontFamily: theme.typography.fontFamilyMonospace,
            })}
          >
            {traceId}
          </Typography>
        </Stack>
        <Tooltip title="Close">
          <IconButton onClick={onClose} size="small">
            <CloseIcon />
          </IconButton>
        </Tooltip>
      </Stack>

      <Stack direction="row" sx={{ flex: 1, overflow: "hidden" }}>
        {/* Left column: Span Tree */}
        <Box
          sx={(theme) => ({
            width: "25%",
            minWidth: 200,
            borderRight: 1,
            borderColor: theme.palette.divider,
            overflow: "auto",
            py: 1,
          })}
        >
          <SpanTree spans={trace?.root_spans ?? []} selectedSpanId={selectedSpanId} onSelectSpan={(spanId) => setSelectedSpanId(spanId)} />
        </Box>

        {/* Center column: Span Content or Picker */}
        <Box
          sx={(theme) => ({
            width: "40%",
            borderRight: 1,
            borderColor: theme.palette.divider,
            overflow: "auto",
          })}
        >
          {pickerState && selectedSpan ? (
            <AttributePickerTree
              rawData={selectedSpan.raw_data}
              variableName={pickerState.variableName}
              selectedPath={null}
              onSelectPath={handleSelectPathInPicker}
              onCancel={handleCancelPicking}
            />
          ) : selectedSpan ? (
            <SpanContentView span={selectedSpan} />
          ) : (
            <Box sx={{ p: 3 }}>
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                Select a span to view its details
              </Typography>
            </Box>
          )}
        </Box>

        {/* Right column: Stepper Form */}
        <Box
          sx={{
            width: "35%",
            minWidth: 300,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <ContinuousEvalStepper
            selectedSpan={selectedSpan}
            pickerState={pickerState}
            onStartPicking={handleStartPicking}
            onCancelPicking={handleCancelPicking}
            inlineVariables={inlineVariables}
            onSetInlineVariables={setInlineVariables}
            onSuccess={handleSuccess}
          />
        </Box>
      </Stack>
    </Stack>
  );
};

const SpanContentView = ({ span }: { span: NestedSpanWithMetricsResponse }) => {
  const strategy = getSpanDetailsStrategy(span.span_kind as OpenInferenceSpanKind);

  if (!strategy) {
    return (
      <Box sx={{ p: 3 }}>
        <Typography
          variant="body2"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
          })}
        >
          No details available for this span type.
        </Typography>
      </Box>
    );
  }

  return (
    <Box sx={{ p: 2 }}>
      <SpanDetails span={span}>
        <SpanDetailsHeader />
        <SpanDetailsWidgets />
        <SpanDetailsPanels />
      </SpanDetails>
    </Box>
  );
};

function getValueAtPath(data: Record<string, unknown>, path: string): unknown {
  const parts = path.split(".");
  let current: unknown = data;
  for (const part of parts) {
    if (current === null || current === undefined) return undefined;
    if (Array.isArray(current) && /^\d+$/.test(part)) {
      current = current[parseInt(part, 10)];
    } else if (typeof current === "object") {
      current = (current as Record<string, unknown>)[part];
    } else {
      return undefined;
    }
  }
  return current;
}
