import { withForm } from "@arthur/shared-components/traces";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import FileDownloadIcon from "@mui/icons-material/FileDownload";
import SaveIcon from "@mui/icons-material/Save";
import { Box, Button, ButtonGroup, Chip, CircularProgress, Stack, Tooltip, Typography } from "@mui/material";
import { Link as MuiLink } from "@mui/material";
import { Link, useParams } from "react-router";

import { useUpdateAgenticNotebook } from "../../../hooks/useUpdateAgenticNotebook";
import { agentNotebookStateFormOpts } from "../../form";
import { useMetaStore } from "../../store/meta.store";
import { SubmitButton } from "../submit-button";

import { EditableTitle } from "@/components/common";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { AgenticNotebookDetail } from "@/lib/api-client/api-client";
import { formatDateInTimezone } from "@/utils/formatters";

type Props = {
  notebook: AgenticNotebookDetail;
  onLoadConfig: () => void;
  onSave: () => void;
  isSaving: boolean;
};

export const Header = withForm({
  ...agentNotebookStateFormOpts,
  props: {} as Props,
  render: function Render({ form, notebook, onLoadConfig, onSave, isSaving }) {
    const { id: taskId } = useParams<{ id: string }>();
    const edited = useMetaStore((state) => state.edited);
    const { timezone, use24Hour } = useDisplaySettings();
    const updateMutation = useUpdateAgenticNotebook();

    return (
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
              size="small"
              component={Link}
              to={`/tasks/${taskId}/test?section=agentic-notebooks`}
              variant="text"
              startIcon={<ArrowBackIcon />}
              color="inherit"
              sx={(theme) => ({ color: theme.palette.text.primary, mb: 2 })}
            >
              Back to Notebooks
            </Button>
            <Stack
              sx={{
                mb: 1,
              }}
            >
              <Stack
                direction="row"
                sx={{
                  alignItems: "center",
                  gap: 1,
                }}
              >
                <EditableTitle
                  value={notebook.name}
                  onSave={async (newName) => {
                    await updateMutation.mutateAsync({ notebookId: notebook.id, request: { name: newName, description: notebook.description } });
                  }}
                  isPending={updateMutation.isPending}
                  typographyVariant="h6"
                  typographySx={(theme) => ({ fontWeight: 600, color: theme.palette.text.primary })}
                />
                {edited && (
                  <Chip
                    label={
                      <Stack
                        direction="row"
                        sx={{
                          alignItems: "center",
                          gap: 1,
                        }}
                      >
                        {isSaving ? <CircularProgress size={12} color="inherit" /> : null}
                        Edited
                      </Stack>
                    }
                    color="primary"
                    size="small"
                  />
                )}
              </Stack>

              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                {notebook.description}
              </Typography>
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
                  <span className="font-bold">Created:</span> {formatDateInTimezone(notebook?.created_at, timezone, { hour12: !use24Hour })}
                </Typography>
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                  })}
                >
                  <span className="font-bold">Updated:</span> {formatDateInTimezone(notebook.updated_at, timezone, { hour12: !use24Hour })}
                </Typography>
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                  })}
                >
                  <span className="font-bold">Runs:</span>{" "}
                  <MuiLink component={Link} to={`?show=history`}>
                    {notebook.experiments.length} run(s)
                  </MuiLink>
                </Typography>
              </Stack>
            </Stack>
          </Stack>

          <Stack
            direction="row"
            sx={{
              gap: 1,
              alignItems: "center",
            }}
          >
            <Tooltip title={edited ? "Save unsaved changes" : "No unsaved changes"}>
              <span>
                <Button
                  variant="contained"
                  size="small"
                  disableElevation
                  onClick={onSave}
                  disabled={isSaving || !edited}
                  startIcon={<SaveIcon />}
                  loading={isSaving}
                >
                  Save State
                </Button>
              </span>
            </Tooltip>
            <ButtonGroup size="small" disabled={isSaving}>
              <SubmitButton form={form} />
              <Button onClick={onLoadConfig} startIcon={<FileDownloadIcon />}>
                Load Config
              </Button>
            </ButtonGroup>
          </Stack>
        </Stack>
      </Box>
    );
  },
});
