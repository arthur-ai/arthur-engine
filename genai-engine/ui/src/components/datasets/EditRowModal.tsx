import { Box, Button, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle, TextField, Typography } from "@mui/material";
import { useForm } from "@tanstack/react-form";
import React, { useMemo } from "react";

import { SourceTraceLink } from "@/components/common/SourceTraceLink";

interface EditRowModalProps {
  open: boolean;
  onClose: () => void;
  onSubmit: (rowData: Record<string, unknown>) => Promise<void>;
  rowData: Record<string, unknown>;
  rowId: string;
  isLoading?: boolean;
  traceId?: string | null;
  taskId?: string;
  onOpenTrace?: (traceId: string) => void;
}

export const EditRowModal: React.FC<EditRowModalProps> = ({
  open,
  onClose,
  onSubmit,
  rowData,
  rowId,
  isLoading = false,
  traceId,
  taskId,
  onOpenTrace,
}) => {
  const columns = Object.keys(rowData);

  const stringData = useMemo(() => {
    const data: Record<string, string> = {};
    Object.entries(rowData).forEach(([key, value]) => {
      data[key] = String(value ?? "");
    });
    return data;
  }, [rowData]);

  const form = useForm({
    defaultValues: stringData,
    onSubmit: async ({ value }) => {
      await onSubmit(value);
      form.reset();
    },
  });

  const handleClose = () => {
    if (!isLoading) {
      onClose();
    }
  };

  return (
    <Dialog open={open} onClose={handleClose} maxWidth="md" fullWidth aria-labelledby="edit-row-dialog-title">
      <form
        key={rowId}
        onSubmit={(e) => {
          e.preventDefault();
          form.handleSubmit();
        }}
      >
        <DialogTitle id="edit-row-dialog-title">{rowId === "new" ? "Add Row" : "Edit Row"}</DialogTitle>
        <DialogContent dividers>
          {traceId && taskId && (
            <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 2 }}>
              <Typography
                variant="body2"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                  fontWeight: 500,
                })}
              >
                Source trace
              </Typography>
              <SourceTraceLink variant="field" taskId={taskId} traceId={traceId} onOpen={onOpenTrace ? () => onOpenTrace(traceId) : undefined} />
            </Box>
          )}
          <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
            {columns.map((column) => (
              <form.Field key={column} name={column}>
                {(field) => {
                  const value = field.state.value;
                  return (
                    <TextField
                      label={column}
                      value={value}
                      onChange={(e) => field.handleChange(e.target.value)}
                      disabled={isLoading}
                      fullWidth
                      multiline
                      minRows={2}
                      maxRows={20}
                      size="small"
                    />
                  );
                }}
              </form.Field>
            ))}
          </Box>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button onClick={handleClose} disabled={isLoading} color="inherit">
            Cancel
          </Button>
          <Button
            type="submit"
            disabled={isLoading}
            variant="contained"
            color="primary"
            startIcon={isLoading ? <CircularProgress size={16} /> : null}
          >
            {isLoading ? "Applying..." : "Apply"}
          </Button>
        </DialogActions>
      </form>
    </Dialog>
  );
};
