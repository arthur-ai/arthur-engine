import { Box, LinearProgress, Paper, Stack, Typography } from "@mui/material";

import { getEvalCounts, getRateColor } from "./helpers";

import type { AgenticExperimentDetail, AgenticEvalResultSummaries } from "@/lib/api-client/api-client";

type Props = {
  experiment: AgenticExperimentDetail;
};

const EvalSummaryCard = ({ summary }: { summary: AgenticEvalResultSummaries }) => {
  const { passCount, totalCount } = getEvalCounts(summary);
  const percentage = totalCount > 0 ? (passCount / totalCount) * 100 : 0;
  const rateColor = getRateColor(percentage);

  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      <Stack
        sx={{
          gap: 1,
        }}
      >
        <Stack
          direction="row"
          sx={{
            justifyContent: "space-between",
            alignItems: "center",
            gap: 1,
          }}
        >
          <Typography
            variant="subtitle2"
            className="truncate"
            sx={(theme) => ({
              fontWeight: 600,
              color: theme.palette.text.primary,
            })}
          >
            {summary.eval_name} (v{summary.eval_version})
          </Typography>
          <Typography
            variant="caption"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            {percentage.toFixed(0)}%
          </Typography>
        </Stack>

        <LinearProgress
          variant="determinate"
          value={percentage}
          sx={(theme) => ({
            height: 8,
            borderRadius: theme.radius.control,
            "& .MuiLinearProgress-bar": { backgroundColor: theme.palette[rateColor].main },
          })}
        />

        <Typography
          variant="caption"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
          })}
        >
          {passCount} / {totalCount} test cases passed
        </Typography>
      </Stack>
    </Paper>
  );
};

/**
 * "Overall Eval Performance" section for the agent experiment detail page.
 * One card per eval, mirroring Prompt Runs' overall performance but flattened
 * (agent summaries are one-per-eval rather than one-per-prompt).
 */
export const ExperimentEvalSummary = ({ experiment }: Props) => {
  const evalSummaries = experiment.summary_results.eval_summaries;

  return (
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
        Overall Eval Performance
      </Typography>

      {evalSummaries.length === 0 ? (
        <Paper variant="outlined" sx={{ p: 2 }}>
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              fontStyle: "italic",
            })}
          >
            Eval performance will be shown when the experiment finishes executing test cases.
          </Typography>
        </Paper>
      ) : (
        <Box className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {evalSummaries.map((summary) => (
            <EvalSummaryCard key={`${summary.eval_name}-${summary.eval_version}-${summary.transform_id}`} summary={summary} />
          ))}
        </Box>
      )}
    </Stack>
  );
};
