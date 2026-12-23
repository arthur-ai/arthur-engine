import { useSnackbar } from "@arthur/shared-components";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, IconButton, Portal, Snackbar, Typography } from "@mui/material";
import React from "react";

import { track } from "@/services/analytics";
import { formatFullValue } from "@/utils/datasetFormatters";

interface CellContentModalProps {
  open: boolean;
  onClose: () => void;
  columnName: string;
  value: unknown;
  datasetId: string;
}

export const CellContentModal: React.FC<CellContentModalProps> = ({ open, onClose, columnName, value, datasetId }) => {
  const { showSnackbar, snackbarProps, alertProps } = useSnackbar({
    duration: "short",
  });

  const fullValue = formatFullValue(value);
  const charCount = fullValue.length;

  const handleCopy = () => {
    track("dataset/cell_copied", { dataset_id: datasetId });
    navigator.clipboard.writeText(fullValue);
    showSnackbar("Copied to clipboard!", "success");
  };

  return (
    <>
      <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth onClick={(e) => e.stopPropagation()}>
        <DialogTitle>
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "flex-start",
              gap: 2,
            }}
          >
            <Box sx={{ flex: 1 }}>
              <Typography variant="h6" gutterBottom>
                {columnName}
              </Typography>
              <Typography
                variant="caption"
                sx={(theme) => ({
                  color: theme.palette.text.secondary,
                })}
              >
                {charCount.toLocaleString()} characters
              </Typography>
            </Box>
            <IconButton
              size="small"
              onClick={handleCopy}
              title="Copy to clipboard"
              sx={(theme) => ({
                "&:hover": { color: theme.palette.primary.main },
                flexShrink: 0,
              })}
            >
              <ContentCopyIcon fontSize="small" />
            </IconButton>
          </Box>
        </DialogTitle>

        <DialogContent dividers>
          <Box
            sx={(theme) => ({
              p: 2,
              bgcolor: theme.palette.background.default,
              borderRadius: theme.radius.control,
              fontSize: "0.875rem",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              minHeight: "200px",
              maxHeight: "60vh",
              overflow: "auto",
              border: 1,
              borderColor: theme.palette.divider,
              lineHeight: 1.6,
            })}
          >
            {fullValue}
          </Box>
        </DialogContent>

        <DialogActions sx={{ px: 3, py: 2 }}>
          <Button onClick={handleCopy} variant="outlined" size="small">
            Copy
          </Button>
          <Button onClick={onClose} variant="contained">
            Close
          </Button>
        </DialogActions>
      </Dialog>

      <Portal>
        <Snackbar {...snackbarProps}>
          <Alert {...alertProps} />
        </Snackbar>
      </Portal>
    </>
  );
};
