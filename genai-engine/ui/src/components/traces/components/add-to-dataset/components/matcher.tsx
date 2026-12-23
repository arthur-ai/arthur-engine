import { withFieldGroup } from "@arthur/shared-components/traces";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutlineOutlined";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutlineOutlined";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import { alpha, Theme } from "@mui/material/styles";
import { useStore } from "@tanstack/react-form";

import { hasSelectedTransform, resolveSchemaColumns } from "../form/shared";
import { MatchStatus, useMatchingVariables } from "../hooks/useMatchingVariables";

import { useTransformVersions } from "@/components/transforms/hooks/useTransformVersions";

const getStatusConfig = (theme: Theme, status: MatchStatus) => {
  const palette = {
    "full-match": theme.palette.success,
    partial: theme.palette.warning,
    "no-match": theme.palette.error,
  }[status];

  return {
    backgroundColor: alpha(palette.main, 0.12),
    borderColor: alpha(palette.main, 0.4),
    color: palette.main,
  };
};

export const Matcher = withFieldGroup({
  defaultValues: {} as {
    dataset: string;
    transform: string;
  },
  props: {} as {
    datasetColumns: string[];
  },
  render: function Render({ group, datasetColumns }) {
    const transformId = useStore(group.store, (state) => (hasSelectedTransform(state.values.transform) ? state.values.transform : null));

    const { data: versions = [] } = useTransformVersions(transformId);
    const definition = versions[0]?.definition;

    const { matchingNames, unmatchedTransform, matchStatus, matchCount } = useMatchingVariables({
      // On a first addition (dataset has no columns yet) the transform's
      // variables define the schema, so the transform fully matches.
      columnNames: resolveSchemaColumns(datasetColumns, definition?.variables ?? []),
      variables: definition?.variables ?? [],
    });

    // We only show the matcher if a transform is selected
    if (!transformId) return null;

    const totalTransformVars = definition?.variables?.length ?? 0;

    return (
      <Box
        sx={(theme) => {
          const config = getStatusConfig(theme, matchStatus);
          return {
            display: "flex",
            alignItems: "center",
            gap: 1.5,
            px: 2,
            py: 1,
            borderRadius: theme.radius.control,
            backgroundColor: config.backgroundColor,
            border: `1px solid ${config.borderColor}`,
          };
        }}
      >
        {matchStatus === "full-match" ? (
          <CheckCircleOutlineIcon sx={(theme) => ({ fontSize: 20, color: getStatusConfig(theme, matchStatus).color })} />
        ) : (
          <ErrorOutlineIcon sx={(theme) => ({ fontSize: 20, color: getStatusConfig(theme, matchStatus).color })} />
        )}

        <Stack
          direction="row"
          sx={{
            gap: 1,
            alignItems: "center",
            flex: 1,
          }}
        >
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            Column match:
          </Typography>
          <Typography
            variant="body2"
            sx={[
              {
                fontWeight: 600,
              },
              (theme) => ({ color: getStatusConfig(theme, matchStatus).color }),
            ]}
          >
            {matchCount} of {totalTransformVars}
          </Typography>

          {matchCount > 0 && (
            <Tooltip
              title={
                <Stack
                  sx={{
                    gap: 0.5,
                  }}
                >
                  <Typography
                    variant="caption"
                    sx={{
                      fontWeight: 600,
                    }}
                  >
                    Matched columns:
                  </Typography>
                  {matchingNames.map((name) => (
                    <Typography key={name} variant="caption">
                      • {name}
                    </Typography>
                  ))}
                </Stack>
              }
              arrow
            >
              <Typography
                variant="caption"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                  cursor: "help",
                  textDecoration: "underline",
                  textDecorationStyle: "dotted",
                })}
              >
                ({matchingNames.join(", ")})
              </Typography>
            </Tooltip>
          )}
        </Stack>

        {unmatchedTransform.length > 0 && (
          <Tooltip
            title={
              <Stack
                sx={{
                  gap: 0.5,
                }}
              >
                <Typography
                  variant="caption"
                  sx={{
                    fontWeight: 600,
                  }}
                >
                  New columns to add:
                </Typography>
                {unmatchedTransform.map((name) => (
                  <Typography key={name} variant="caption">
                    • {name}
                  </Typography>
                ))}
              </Stack>
            }
            arrow
          >
            <Box
              sx={(theme) => {
                const config = getStatusConfig(theme, matchStatus);
                return {
                  px: 0.5,
                  py: 0,
                  borderRadius: theme.radius.control,
                  backgroundColor: alpha(theme.palette.mode === "dark" ? config.color : config.borderColor, 0.3),
                  color: config.color,
                };
              }}
            >
              <Typography variant="caption" sx={{ cursor: "help", fontSize: 12 }}>
                +{unmatchedTransform.length} new
              </Typography>
            </Box>
          </Tooltip>
        )}
      </Box>
    );
  },
});
