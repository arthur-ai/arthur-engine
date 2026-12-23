import HelpOutlineIcon from "@mui/icons-material/HelpOutlineOutlined";
import Box from "@mui/material/Box";
import Divider from "@mui/material/Divider";
import IconButton from "@mui/material/IconButton";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import { alpha } from "@mui/material/styles";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import React, { useRef, useState, useEffect } from "react";

import { usePromptContext } from "./PromptsPlaygroundContext";

import { PromptVariableMappingOutput } from "@/lib/api-client/api-client";
import { track } from "@/services/analytics";

const VariableInputs = () => {
  const { state, dispatch, experimentConfig } = usePromptContext();
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const [showScrollIndicator, setShowScrollIndicator] = useState(false);

  const handleKeywordValueChange = (keyword: string, value: string) => {
    dispatch({ type: "updateKeywordValue", payload: { keyword, value } });
    // Track variable value changed event
    track("Variable Value Changed", {
      variable_name: keyword,
      has_value: value.trim().length > 0,
    });
  };

  const variables = Array.from(state.keywords.keys());

  // Create a map of variable names to their source mappings (dataset column)
  const variableMappings = new Map<string, { type: "dataset"; value: string }>();
  if (experimentConfig?.prompt_variable_mapping) {
    experimentConfig.prompt_variable_mapping.forEach((mapping: PromptVariableMappingOutput) => {
      if (mapping.source?.type === "dataset_column" && mapping.source.type === "dataset_column") {
        variableMappings.set(mapping.variable_name, {
          type: "dataset",
          value: mapping.source.dataset_column.name,
        });
      }
    });
  }

  // Check if content is scrollable
  useEffect(() => {
    const container = scrollContainerRef.current;
    if (!container) return;

    const checkScrollable = () => {
      const isScrollable = container.scrollHeight > container.clientHeight;
      const isAtBottom = container.scrollHeight - container.scrollTop <= container.clientHeight + 5;
      setShowScrollIndicator(isScrollable && !isAtBottom);
    };

    checkScrollable();
    container.addEventListener("scroll", checkScrollable);
    window.addEventListener("resize", checkScrollable);

    return () => {
      container.removeEventListener("scroll", checkScrollable);
      window.removeEventListener("resize", checkScrollable);
    };
  }, [variables.length]);

  const tooltipContent = (
    <Box>
      <Typography variant="body2" sx={{ mb: 1 }}>
        Variables allow you to create reusable templates by using double curly braces like{" "}
        <Box component="span" sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontWeight: 600 })}>
          {"{{variable}}"}
        </Box>
        .
      </Typography>
      <Typography variant="body2">
        When you define a variable below, it will automatically replace all instances in your prompt messages. This lets you quickly test different
        values without editing each message individually.
      </Typography>
    </Box>
  );

  return (
    <Paper elevation={0} sx={{ position: "relative", height: "100%" }}>
      <Box sx={{ padding: 2 }}>
        <Stack
          direction="row"
          spacing={1}
          className="mb-2"
          sx={{
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <Typography variant="h5">Variables</Typography>
          <Tooltip
            title={tooltipContent}
            arrow
            placement="bottom"
            slotProps={{
              tooltip: {
                sx: {
                  maxWidth: 400,
                  fontSize: "0.875rem",
                  p: 1.5,
                },
              },
            }}
          >
            <IconButton size="small" sx={{ padding: 0.5 }}>
              <HelpOutlineIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        </Stack>
        <Typography
          variant="caption"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
            display: "block",
            textAlign: "center",
            mb: 1,
          })}
        >
          Fill in the values for your prompt variables below
        </Typography>
        <Divider className="my-2" />
      </Box>

      <Box
        ref={scrollContainerRef}
        sx={{
          maxHeight: "350px", // Approximately 6 variables worth of height
          overflowY: "auto",
          paddingX: 2,
          paddingBottom: 2,
          position: "relative",
        }}
      >
        {variables.length === 0 ? (
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              padding: 2,
              textAlign: "center",
            })}
          >
            There are no variables present in any of your prompts. Add a variable like{" "}
            <Box component="span" sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontWeight: 600 })}>
              {"{{variable_name}}"}
            </Box>{" "}
            in one of your prompts to manage it here.
          </Typography>
        ) : (
          <Stack spacing={1}>
            {variables.map((variable) => {
              const mapping = variableMappings.get(variable);
              const isMapped = !!mapping;
              const value = state.keywords.get(variable) || "";
              const isMissing = !isMapped && value.trim() === "";

              // Construct helper text based on mapping type
              let helperText: string | undefined = undefined;
              if (isMapped && mapping.type === "dataset") {
                helperText = `Mapped to dataset column: ${mapping.value}`;
              }

              return (
                <TextField
                  key={variable}
                  id={`variable-${variable}`}
                  label={variable}
                  value={value}
                  onChange={(e: React.ChangeEvent<HTMLInputElement>) => {
                    handleKeywordValueChange(variable, e.target.value);
                  }}
                  variant="standard"
                  fullWidth
                  disabled={isMapped}
                  helperText={helperText}
                  sx={(theme) => ({
                    "& .MuiInputBase-input.Mui-disabled": {
                      WebkitTextFillColor: theme.palette.text.disabled,
                      color: theme.palette.text.disabled,
                    },
                    "& .MuiInputLabel-root.Mui-disabled": {
                      color: theme.palette.text.disabled,
                    },
                    ...(isMissing && {
                      "& .MuiInputLabel-root": {
                        fontWeight: 600,
                        color: theme.palette.text.primary,
                      },
                    }),
                  })}
                />
              );
            })}
          </Stack>
        )}
      </Box>

      {/* Scroll indicator gradient */}
      {showScrollIndicator && (
        <Box
          sx={(theme) => ({
            position: "absolute",
            bottom: 0,
            left: 0,
            right: 0,
            height: "40px",
            background: `linear-gradient(to top, ${alpha(theme.palette.background.paper, 0.95)} 0%, ${alpha(theme.palette.background.paper, 0)} 100%)`,
            pointerEvents: "none",
            display: "flex",
            alignItems: "flex-end",
            justifyContent: "center",
            paddingBottom: 1,
          })}
        >
          <Typography variant="caption" sx={(theme) => ({ color: theme.palette.text.secondary, fontWeight: "bold" })}>
            ↓ Scroll for more ↓
          </Typography>
        </Box>
      )}
    </Paper>
  );
};

export default VariableInputs;
