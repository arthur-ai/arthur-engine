import { CopyableChip, Highlight, tryFormatJson, formatCost, type DisplayCurrency } from "@arthur/shared-components";
import { Collapsible } from "@base-ui/react/collapsible";
import KeyboardArrowRightIcon from "@mui/icons-material/KeyboardArrowRight";
import OpenInNewIcon from "@mui/icons-material/OpenInNew";
import { Box, Chip, DialogContent, Link as MuiLink, Paper, Stack, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router";

import { StatusBadge } from "@/components/agent-experiments/components/status-badge";
import { serializeDrawerTarget } from "@/components/traces/hooks/useDrawerTarget";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { useTask } from "@/hooks/useTask";
import type { AgenticTestCase, EvalExecution, InputVariable } from "@/lib/api-client/api-client";
import { isEvalPass } from "@/utils/evals";

type Props = {
  testCase: AgenticTestCase;
};

export const TestCaseDetails = ({ testCase }: Props) => {
  const { currency } = useDisplaySettings();
  const { task } = useTask();
  const { status, dataset_row_id, total_cost, template_input_variables, agentic_result } = testCase;
  const { request_url, request_headers, request_body, output, evals } = agentic_result;

  return (
    <DialogContent dividers className="space-y-6">
      <HeaderSection status={status} totalCost={total_cost} datasetRowId={dataset_row_id} currency={currency} />

      {template_input_variables.length > 0 && <InputVariablesSection variables={template_input_variables} />}

      <RequestSection url={request_url} headers={request_headers} body={request_body} />

      <ResponseSection output={output} taskId={task?.id} />

      {evals.length > 0 && <EvaluationsSection evals={evals} />}
    </DialogContent>
  );
};

const HeaderSection = ({
  status,
  totalCost,
  datasetRowId,
  currency,
}: {
  status: AgenticTestCase["status"];
  totalCost: string | null | undefined;
  datasetRowId: string;
  currency: DisplayCurrency;
}) => (
  <Stack
    direction="column"
    sx={{
      gap: 2,
    }}
  >
    <Stack
      direction="row"
      sx={{
        gap: 3,
        alignItems: "center",
        flexWrap: "wrap",
      }}
    >
      <Stack
        direction="row"
        sx={{
          gap: 1,
          alignItems: "center",
        }}
      >
        <Typography
          variant="body2"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
          })}
        >
          Status:
        </Typography>
        <StatusBadge status={status} />
      </Stack>

      <Stack
        direction="row"
        sx={{
          gap: 1,
          alignItems: "center",
        }}
      >
        <Typography
          variant="body2"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
          })}
        >
          Total Cost:
        </Typography>
        <Typography
          variant="body2"
          sx={{
            fontWeight: 600,
          }}
        >
          {totalCost ? formatCost(parseFloat(totalCost), currency) : "N/A"}
        </Typography>
      </Stack>
    </Stack>

    <Stack
      direction="row"
      sx={{
        gap: 1,
        alignItems: "center",
      }}
    >
      <Typography
        variant="body2"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
        })}
      >
        Dataset Row ID:
      </Typography>
      <CopyableChip label={datasetRowId} />
    </Stack>
  </Stack>
);

const InputVariablesSection = ({ variables }: { variables: InputVariable[] }) => (
  <Stack
    direction="column"
    sx={{
      gap: 2,
    }}
  >
    <SectionTitle>Input Variables</SectionTitle>
    <Box className="grid grid-cols-1 md:grid-cols-2 gap-3">
      {variables.map((variable) => (
        <VariableTile key={variable.variable_name} name={variable.variable_name} value={variable.value} />
      ))}
    </Box>
  </Stack>
);

const VariableTile = ({ name, value }: { name: string; value: string }) => (
  <Paper variant="outlined" sx={{ p: 1, display: "flex", flexDirection: "column" }} className="max-h-[200px] overflow-hidden">
    <Typography
      variant="caption"
      className="uppercase"
      sx={(theme) => ({
        color: theme.palette.text.secondary,
        fontWeight: 600,
      })}
    >
      {name}
    </Typography>
    <Box className="overflow-y-auto h-full">
      <Typography variant="body2" className="mt-1 whitespace-pre-wrap wrap-break-word">
        {value}
      </Typography>
    </Box>
  </Paper>
);

const RequestSection = ({ url, headers, body }: { url: string; headers: Record<string, string>; body: string }) => (
  <Stack
    direction="column"
    sx={{
      gap: 2,
    }}
  >
    <SectionTitle>Request</SectionTitle>

    <Stack
      direction="row"
      sx={{
        gap: 1,
        alignItems: "center",
      }}
    >
      <Typography
        variant="body2"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
          fontWeight: 500,
        })}
      >
        URL:
      </Typography>
      <CopyableChip label={url} />
    </Stack>

    <CollapsibleSection label="Headers" defaultOpen={false}>
      <Paper variant="outlined" className="p-3">
        {Object.entries(headers).length > 0 ? (
          <Stack
            direction="column"
            sx={{
              gap: 1,
            }}
          >
            {Object.entries(headers).map(([key, value]) => (
              <Stack
                key={key}
                direction="row"
                sx={{
                  gap: 1,
                }}
              >
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    fontWeight: 600,
                    color: theme.palette.text.secondary,
                  })}
                >
                  {key}:
                </Typography>
                <Typography variant="body2" className="break-all">
                  {value}
                </Typography>
              </Stack>
            ))}
          </Stack>
        ) : (
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              fontStyle: "italic",
            })}
          >
            No headers
          </Typography>
        )}
      </Paper>
    </CollapsibleSection>

    <CollapsibleSection label="Body" defaultOpen>
      <Highlight code={tryFormatJson(body)} language="json" />
    </CollapsibleSection>
  </Stack>
);

const ResponseSection = ({ output, taskId }: { output: AgenticTestCase["agentic_result"]["output"]; taskId?: string }) => {
  const statusCode = output?.status_code;
  const isSuccess = statusCode && statusCode >= 200 && statusCode < 300;

  return (
    <Stack
      direction="column"
      sx={{
        gap: 2,
      }}
    >
      <SectionTitle>Response</SectionTitle>

      {output ? (
        <>
          <Stack
            direction="row"
            sx={{
              gap: 3,
              alignItems: "center",
              flexWrap: "wrap",
            }}
          >
            <Stack
              direction="row"
              sx={{
                gap: 1,
                alignItems: "center",
              }}
            >
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                  fontWeight: 500,
                })}
              >
                Status Code:
              </Typography>
              <Chip label={statusCode ?? "N/A"} size="small" color={isSuccess ? "success" : statusCode ? "error" : "default"} variant="outlined" />
            </Stack>

            {output.trace_id && (
              <Stack
                direction="row"
                sx={{
                  gap: 1,
                  alignItems: "center",
                }}
              >
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                    fontWeight: 500,
                  })}
                >
                  Trace ID:
                </Typography>
                {taskId ? (
                  <MuiLink
                    component={RouterLink}
                    to={`/tasks/${taskId}/traces${serializeDrawerTarget({ target: "trace", id: output.trace_id })}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    sx={{ display: "flex", alignItems: "center", gap: 0.5, textDecoration: "none", "&:hover": { textDecoration: "underline" } }}
                  >
                    <Typography variant="body2" sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace })}>
                      {output.trace_id}
                    </Typography>
                    <OpenInNewIcon sx={{ fontSize: 14 }} />
                  </MuiLink>
                ) : (
                  <CopyableChip label={output.trace_id} />
                )}
              </Stack>
            )}
          </Stack>

          <CollapsibleSection label="Response Body" defaultOpen>
            <Highlight code={tryFormatJson(output.response_body)} language="json" />
          </CollapsibleSection>
        </>
      ) : (
        <Paper variant="outlined" className="p-4">
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              fontStyle: "italic",
            })}
          >
            No response available yet
          </Typography>
        </Paper>
      )}
    </Stack>
  );
};

const EvaluationsSection = ({ evals }: { evals: EvalExecution[] }) => (
  <Stack
    direction="column"
    sx={{
      gap: 2,
    }}
  >
    <SectionTitle>Evaluations</SectionTitle>
    <Stack
      direction="column"
      sx={{
        gap: 2,
      }}
    >
      {evals.map((evalItem, index) => (
        <EvalCard key={`${evalItem.eval_name}-${evalItem.eval_version}-${index}`} evalItem={evalItem} />
      ))}
    </Stack>
  </Stack>
);

const EvalCard = ({ evalItem }: { evalItem: EvalExecution }) => {
  const { currency } = useDisplaySettings();
  const { eval_name, eval_version, eval_results, eval_input_variables } = evalItem;
  const hasResults = !!eval_results;
  const isPass = hasResults && isEvalPass(eval_results.score);

  return (
    <Paper variant="outlined" className="p-4">
      <Stack
        direction="column"
        sx={{
          gap: 2,
        }}
      >
        <Stack
          direction="row"
          sx={{
            gap: 2,
            alignItems: "center",
            flexWrap: "wrap",
          }}
        >
          <Typography
            variant="body1"
            sx={{
              fontWeight: 600,
            }}
          >
            {eval_name}
          </Typography>
          <Chip label={`v${eval_version}`} size="small" variant="outlined" />

          {hasResults ? (
            <>
              <Chip label={`Cost: ${formatCost(parseFloat(eval_results.cost), currency)}`} size="small" variant="outlined" />
              <StatusBadge status={isPass ? "completed" : "failed"} />
            </>
          ) : (
            <StatusBadge status="running" />
          )}
        </Stack>

        {hasResults && eval_results.explanation && (
          <Paper variant="outlined" className="p-3">
            <Typography
              variant="body2"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
              })}
            >
              <strong>Explanation:</strong> {eval_results.explanation}
            </Typography>
          </Paper>
        )}

        {eval_input_variables.length > 0 && (
          <CollapsibleSection label="Eval Input Variables" defaultOpen={false}>
            <Box className="grid grid-cols-1 md:grid-cols-2 gap-2">
              {eval_input_variables.map((variable) => (
                <VariableTile key={variable.variable_name} name={variable.variable_name} value={variable.value} />
              ))}
            </Box>
          </CollapsibleSection>
        )}
      </Stack>
    </Paper>
  );
};

const SectionTitle = ({ children }: { children: React.ReactNode }) => (
  <Typography
    variant="subtitle1"
    sx={(theme) => ({
      fontWeight: 700,
      color: theme.palette.text.primary,
    })}
  >
    {children}
  </Typography>
);

const CollapsibleSection = ({ label, defaultOpen, children }: { label: string; defaultOpen: boolean; children: React.ReactNode }) => (
  <Collapsible.Root
    render={
      <Stack
        direction="column"
        sx={{
          gap: 1,
        }}
      />
    }
    defaultOpen={defaultOpen}
  >
    <Collapsible.Trigger className="group cursor-pointer">
      <Stack
        direction="row"
        sx={(theme) => ({
          gap: 1,
          alignItems: "center",
          color: theme.palette.text.primary,
        })}
      >
        <KeyboardArrowRightIcon fontSize="small" className="group-data-panel-open:rotate-90 transition-transform duration-75" />
        <Typography
          variant="body2"
          sx={(theme) => ({
            color: theme.palette.text.primary,
            fontWeight: 600,
          })}
        >
          {label}
        </Typography>
      </Stack>
    </Collapsible.Trigger>
    <Collapsible.Panel>{children}</Collapsible.Panel>
  </Collapsible.Root>
);
