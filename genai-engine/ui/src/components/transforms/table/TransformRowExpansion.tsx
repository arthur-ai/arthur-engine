import { Box, Typography } from "@mui/material";

import { useTransformVersions } from "../hooks/useTransformVersions";
import { TransformRowExpansionProps } from "../types";

export const TransformRowExpansion: React.FC<TransformRowExpansionProps> = ({ transform }) => {
  const { data: versions = [] } = useTransformVersions(transform.id);
  const definition = versions[0]?.definition;

  return (
    <Box sx={(theme) => ({ p: 3, backgroundColor: theme.palette.background.default })}>
      <Typography
        variant="subtitle2"
        gutterBottom
        sx={{
          fontWeight: "medium",
        }}
      >
        Transform Definition
      </Typography>

      <Box sx={{ mb: 3 }}>
        <Typography
          variant="body2"
          gutterBottom
          sx={{
            fontWeight: "medium",
          }}
        >
          Variable Mappings ({definition?.variables.length ?? 0})
        </Typography>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          {(definition?.variables ?? []).map((variable, idx) => (
            <Box
              key={idx}
              sx={(theme) => ({
                p: 2,
                backgroundColor: theme.palette.background.paper,
                borderRadius: theme.radius.control,
                border: "1px solid",
                borderColor: theme.palette.divider,
              })}
            >
              <Typography
                variant="body2"
                sx={{
                  fontWeight: "medium",
                }}
              >
                {variable.variable_name}
              </Typography>
              <Typography
                variant="caption"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                Span: <code>{variable.span_name}</code> → Path: <code>{variable.attribute_path}</code>
              </Typography>
              {variable.fallback !== undefined && (
                <Typography
                  variant="caption"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                    display: "block",
                  })}
                >
                  Fallback: {JSON.stringify(variable.fallback)}
                </Typography>
              )}
            </Box>
          ))}
        </Box>
      </Box>

      <Box>
        <Typography
          variant="body2"
          gutterBottom
          sx={{
            fontWeight: "medium",
          }}
        >
          Full JSON Definition
        </Typography>
        <Box
          component="pre"
          sx={(theme) => ({
            backgroundColor: theme.palette.background.paper,
            p: 2,
            borderRadius: theme.radius.control,
            overflow: "auto",
            maxHeight: 400,
            fontSize: 12,
            border: 1,
            borderColor: theme.palette.divider,
            m: 0,
          })}
        >
          {JSON.stringify(definition, null, 2)}
        </Box>
      </Box>
    </Box>
  );
};
