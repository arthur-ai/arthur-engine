import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TableSortLabel,
  Paper,
  Box,
  IconButton,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogContentText,
  DialogActions,
  Button,
  CircularProgress,
  Chip,
} from "@mui/material";
import React, { useCallback, useState } from "react";

import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { TOUR_IDS } from "@/features/task-tour/selectors";
import { dispatchTourEvent, TASK_TOUR_EVENTS } from "@/features/task-tour/tourEvents";
import type { DatasetResponse } from "@/lib/api-client/api-client";
import { track } from "@/services/analytics";
import type { SortOrder } from "@/types/dataset";
import { formatDateInTimezone } from "@/utils/formatters";

interface DatasetsTableProps {
  datasets: DatasetResponse[];
  sortOrder: SortOrder;
  onSort: () => void;
  onRowClick: (dataset: DatasetResponse) => void;
  onEdit?: (dataset: DatasetResponse) => void;
  onDelete?: (datasetId: string) => Promise<void>;
}

export const DatasetsTable: React.FC<DatasetsTableProps> = ({ datasets, sortOrder, onSort, onRowClick, onEdit, onDelete }) => {
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [datasetToDelete, setDatasetToDelete] = useState<DatasetResponse | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const { timezone, use24Hour } = useDisplaySettings();

  const handleDeleteClick = useCallback((e: React.MouseEvent, dataset: DatasetResponse) => {
    e.stopPropagation();
    setDatasetToDelete(dataset);
    setDeleteDialogOpen(true);
  }, []);

  const handleDeleteConfirm = useCallback(async () => {
    if (!datasetToDelete || !onDelete) return;

    try {
      setIsDeleting(true);
      track("dataset/delete_confirmed", { dataset_id: datasetToDelete.id });
      await onDelete(datasetToDelete.id);
      setDeleteDialogOpen(false);
      setDatasetToDelete(null);
    } catch (err) {
      console.error("Failed to delete dataset:", err);
    } finally {
      setIsDeleting(false);
    }
  }, [datasetToDelete, onDelete]);

  const handleDeleteCancel = useCallback(() => {
    setDeleteDialogOpen(false);
    setDatasetToDelete(null);
  }, []);

  return (
    <>
      <TableContainer
        component={Paper}
        elevation={1}
        sx={{
          overflow: "auto",
          height: "100%",
        }}
      >
        <Table sx={{ minWidth: 650 }} aria-label="datasets table" stickyHeader>
          <TableHead>
            <TableRow>
              <TableCell>
                <Box component="span" sx={{ fontWeight: 600 }}>
                  Dataset Name
                </Box>
              </TableCell>
              <TableCell>
                <TableSortLabel active={true} direction={sortOrder} onClick={onSort}>
                  <Box component="span" sx={{ fontWeight: 600 }}>
                    Last Modified
                  </Box>
                </TableSortLabel>
              </TableCell>
              <TableCell>
                <Box component="span" sx={{ fontWeight: 600 }}>
                  Created At
                </Box>
              </TableCell>
              <TableCell align="center">
                <Box component="span" sx={{ fontWeight: 600 }}>
                  Actions
                </Box>
              </TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {datasets.map((dataset, rowIndex) => (
              <TableRow
                key={dataset.id}
                hover
                onClick={() => {
                  dispatchTourEvent(TASK_TOUR_EVENTS.datasetOpened);
                  dispatchTourEvent(TASK_TOUR_EVENTS.datasetRowVerified);
                  onRowClick(dataset);
                }}
                data-tour-id={rowIndex === 0 ? TOUR_IDS.datasetsFirstRow : undefined}
                sx={(theme) => ({
                  cursor: "pointer",
                  "&:hover": {
                    backgroundColor: theme.palette.action.hover,
                  },
                })}
              >
                <TableCell component="th" scope="row">
                  <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                    <Box sx={{ fontWeight: 500 }}>{dataset.name}</Box>
                    {dataset.latest_version_number != null && (
                      <Chip
                        label={`v${dataset.latest_version_number}`}
                        size="small"
                        sx={{
                          height: 20,
                          fontSize: "0.75rem",
                          fontWeight: 500,
                        }}
                      />
                    )}
                  </Box>
                  {dataset.description && (
                    <Box component="span" sx={(theme) => ({ fontSize: "0.875rem", color: theme.palette.text.secondary })}>
                      {dataset.description}
                    </Box>
                  )}
                </TableCell>
                <TableCell>{formatDateInTimezone(dataset.updated_at, timezone, { hour12: !use24Hour })}</TableCell>
                <TableCell>{formatDateInTimezone(dataset.created_at, timezone, { hour12: !use24Hour })}</TableCell>
                <TableCell align="center">
                  <Box sx={{ display: "flex", gap: 0.5, justifyContent: "center" }}>
                    {onEdit && (
                      <IconButton
                        size="small"
                        onClick={(e) => {
                          e.stopPropagation();
                          onEdit(dataset);
                        }}
                        sx={(theme) => ({ color: theme.palette.primary.main })}
                        aria-label="Edit dataset"
                      >
                        <EditIcon fontSize="small" />
                      </IconButton>
                    )}
                    <IconButton
                      size="small"
                      onClick={(e) => handleDeleteClick(e, dataset)}
                      sx={(theme) => ({ color: theme.palette.error.main })}
                      aria-label="Delete dataset"
                    >
                      <DeleteIcon fontSize="small" />
                    </IconButton>
                  </Box>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <Dialog open={deleteDialogOpen} onClose={handleDeleteCancel} aria-labelledby="delete-dialog-title" aria-describedby="delete-dialog-description">
        <DialogTitle id="delete-dialog-title">Delete Dataset?</DialogTitle>
        <DialogContent>
          <DialogContentText id="delete-dialog-description">
            Are you sure you want to delete <strong>{datasetToDelete?.name}</strong>?
          </DialogContentText>
          <Box sx={(theme) => ({ mt: 2, p: 2, bgcolor: theme.palette.warning[50], borderRadius: theme.radius.control })}>
            <strong>Warning:</strong> This will permanently delete the dataset and its entire version history. This action cannot be undone.
          </Box>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button onClick={handleDeleteCancel} disabled={isDeleting}>
            Cancel
          </Button>
          <Button
            onClick={handleDeleteConfirm}
            color="error"
            variant="contained"
            disabled={isDeleting}
            startIcon={isDeleting ? <CircularProgress size={16} /> : null}
          >
            {isDeleting ? "Deleting..." : "Delete"}
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
};
