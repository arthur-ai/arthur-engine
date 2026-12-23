import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import React, { SyntheticEvent, useCallback, useEffect, useRef, useState } from "react";

import { usePromptContext } from "../PromptsPlaygroundContext";

import { useApi } from "@/hooks/useApi";
import { useTask } from "@/hooks/useTask";
import { AgenticPromptVersionResponse } from "@/lib/api-client/api-client";

interface VersionSelectorProps {
  promptName: string;
  promptId: string;
  currentVersion?: number | null;
  isDirty?: boolean;
  onVersionSelect: (version: number) => void;
}

const VersionSelector = ({ promptName, promptId, currentVersion, isDirty, onVersionSelect }: VersionSelectorProps) => {
  const [versions, setVersions] = useState<AgenticPromptVersionResponse[]>([]);
  const isFetchingVersions = useRef<boolean>(false);

  const { state } = usePromptContext();
  const apiClient = useApi();
  const { task } = useTask();
  const taskId = task?.id;

  const fetchVersions = useCallback(async () => {
    if (!promptName || !taskId || !apiClient) {
      return;
    }
    if (isFetchingVersions.current) {
      return;
    }

    // This case usually happens when duplicating a backend prompt
    const backendPrompt = state.backendPrompts.find((bp) => bp.name === promptName);
    if (typeof backendPrompt === "undefined") {
      return;
    }

    isFetchingVersions.current = true;
    try {
      const response = await apiClient.api.getAllAgenticPromptVersionsApiV1TasksTaskIdPromptsPromptNameVersionsGet({
        promptName,
        taskId,
        page_size: 100,
        sort: "desc",
      });
      setVersions(response.data.versions);
    } catch (error) {
      console.error("Failed to fetch prompt versions:", error);
      setVersions([]);
    } finally {
      isFetchingVersions.current = false;
    }
  }, [apiClient, promptName, taskId, state.backendPrompts]);

  const handleAutocompleteChange = (_event: SyntheticEvent<Element, Event>, newValue: AgenticPromptVersionResponse | null) => {
    if (newValue) {
      onVersionSelect(newValue.version);
    }
  };

  // Fetch versions when selected prompt (promptName) changes
  useEffect(() => {
    if (promptName && !isFetchingVersions.current) {
      setVersions([]);
      fetchVersions();
    }
  }, [promptName, fetchVersions, isFetchingVersions]);

  if (versions.length <= 1) {
    return null;
  }

  const tooltipText = isDirty && currentVersion ? `Modified from version ${currentVersion} - unsaved changes` : "";

  return (
    <div className="flex-1 min-w-0">
      <Tooltip title={tooltipText} arrow placement="top" disableHoverListener={!isDirty}>
        <Autocomplete<AgenticPromptVersionResponse>
          id={`version-select-${promptId}`}
          options={versions}
          value={versions.find((v) => v.version === currentVersion) || null}
          onChange={handleAutocompleteChange}
          getOptionLabel={(option) => `${option.version}${isDirty && option.version === currentVersion ? "*" : ""}`}
          isOptionEqualToValue={(option, value) => option.version === value?.version}
          disabled={!promptName || isFetchingVersions.current || versions.length === 0}
          loading={isFetchingVersions.current}
          noOptionsText={isFetchingVersions.current ? "Loading versions..." : "No versions available"}
          sx={(theme) => ({
            backgroundColor: theme.palette.background.paper,
            "& .MuiOutlinedInput-root": {
              "& fieldset": {
                borderColor: isDirty ? theme.palette.warning.main : undefined,
                borderWidth: isDirty ? "2px" : undefined,
              },
              "&:hover fieldset": {
                borderColor: isDirty ? theme.palette.warning.dark : undefined,
              },
              "&.Mui-focused fieldset": {
                borderColor: isDirty ? theme.palette.warning.main : undefined,
              },
            },
          })}
          renderOption={(props, option) => {
            const { key, ...optionProps } = props;
            return (
              <Box key={key} component="li" {...optionProps}>
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography
                    variant="body1"
                    sx={(theme) => ({
                      color: theme.palette.text.primary,
                    })}
                  >
                    {option.version}
                  </Typography>
                  <Typography
                    variant="body2"
                    sx={(theme) => ({
                      color: theme.palette.text.secondary,
                    })}
                  >
                    {new Date(option.created_at).toLocaleString()}
                  </Typography>
                </Box>
              </Box>
            );
          }}
          renderInput={(params) => (
            <TextField
              {...params}
              label="Version"
              variant="outlined"
              size="small"
              sx={(theme) => ({
                backgroundColor: theme.palette.background.paper,
              })}
            />
          )}
        />
      </Tooltip>
    </div>
  );
};

export default VersionSelector;
