import { Alert, Box, Button, TablePagination } from "@mui/material";
import { parseAsString, useQueryState } from "nuqs";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Navigate, useNavigate, useParams, useSearchParams } from "react-router";

import { ConfirmationModal } from "../common/ConfirmationModal";

import { ConfigureColumnsModal } from "./ConfigureColumnsModal";
import { DatasetHeader } from "./DatasetHeader";
import { DatasetLoadingState } from "./DatasetLoadingState";
import { DatasetRowDrawer } from "./DatasetRowDrawer";
import { DatasetTable } from "./DatasetTable";
import { EditRowModal } from "./EditRowModal";
import { FillColumnModal } from "./FillColumnModal";
import { ImportDatasetModal } from "./ImportDatasetModal";
import { SyntheticDataModal } from "./synthetic";
import { useDeepLinkedRow } from "./useDeepLinkedRow";
import { VersionDrawer } from "./VersionDrawer";
import { mergeVersionIntoParams } from "./versionSearchParams";

import { SourceTraceDrawer } from "@/components/traces/components/source-trace/SourceTraceDrawer";
import { getContentHeight } from "@/constants/layout";
import {
  DatasetContextProvider,
  selectAddRowData,
  selectEditRowData,
  selectFilteredRows,
  selectHasUnsavedChanges,
  selectHasUnsavedColumnConfig,
  selectHasUnsavedWork,
  useDatasetContext,
} from "@/contexts/dataset";
import { useNavigationGuard } from "@/contexts/NavigationGuardContext";
import { useApi } from "@/hooks/useApi";
import { useTask } from "@/hooks/useTask";
import { track } from "@/services/analytics";
import type { ColumnDefaults } from "@/types/dataset";
import { fetchAllDatasetRows } from "@/utils/datasetApi";
import { exportDatasetToCSV } from "@/utils/datasetExport";

export const DatasetDetailView: React.FC = () => {
  const { datasetId } = useParams<{ datasetId: string }>();

  if (!datasetId) {
    return <Navigate to="/datasets" replace />;
  }

  return (
    <DatasetContextProvider datasetId={datasetId}>
      <DatasetDetailViewContent datasetId={datasetId} />
    </DatasetContextProvider>
  );
};

interface DatasetDetailViewContentProps {
  datasetId: string;
}

const DatasetDetailViewContent: React.FC<DatasetDetailViewContentProps> = ({ datasetId }) => {
  const { state, dispatch, queries, mutations, showSnackbar } = useDatasetContext();
  const { task } = useTask();
  const navigate = useNavigate();
  const api = useApi();
  const { registerBlocker, runGuardedNavigation, isBlocking, confirmNavigation, cancelNavigation } = useNavigationGuard();
  const [searchParams, setSearchParams] = useSearchParams();
  // Row-detail deep link: `?row=<id>` opens a read-only drawer for that dataset row.
  // Opens push a history entry so browser Back dismisses the drawer.
  const [rowId, setRowId] = useQueryState("row", parseAsString.withOptions({ history: "push" }));
  const [isExporting, setIsExporting] = useState(false);
  // traceId is kept on close so the drawer's exit animation doesn't unmount its content mid-slide
  const [sourceTrace, setSourceTrace] = useState<{ open: boolean; traceId: string | null }>({ open: false, traceId: null });

  const handleOpenSourceTrace = useCallback((traceId: string) => setSourceTrace({ open: true, traceId }), []);
  const handleCloseSourceTrace = useCallback(() => setSourceTrace((s) => ({ ...s, open: false })), []);

  const taskId = task?.id;

  useEffect(() => {
    // Wait for the task to resolve so the event carries a real task_id and fires once.
    if (!taskId) return;
    track("dataset/detail_opened", { dataset_id: datasetId, task_id: taskId });
  }, [datasetId, taskId]);

  const filteredRows = useMemo(() => selectFilteredRows(state), [state]);
  const hasUnsavedChanges = selectHasUnsavedChanges(state);
  const hasUnsavedColumnConfig = selectHasUnsavedColumnConfig(state);
  const hasUnsavedWork = selectHasUnsavedWork(state);
  const onlyColumnConfigUnsaved = hasUnsavedColumnConfig && !hasUnsavedChanges;
  const unsavedNavigationMessage = onlyColumnConfigUnsaved
    ? "You've configured columns but haven't added any rows yet. A dataset can't be saved without rows, so your configured columns will be lost if you leave now. Are you sure you want to continue?"
    : "You have unsaved changes. If you leave now, your changes will be lost. Are you sure you want to continue?";
  const addRowData = useMemo(() => selectAddRowData(state), [state]);
  const editRowData = useMemo(() => selectEditRowData(state), [state]);

  const versionFromUrl = searchParams.get("version");

  useEffect(() => {
    if (versionFromUrl) {
      const version = parseInt(versionFromUrl, 10);
      if (!isNaN(version)) {
        dispatch({ type: "VERSION/SELECT", payload: version });
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    // Merge into existing params so the `?row=` deep link survives version sync.
    setSearchParams((prev) => mergeVersionIntoParams(prev, state.selectedVersion), { replace: true });
  }, [state.selectedVersion, setSearchParams]);

  const { highlightedRowId, clearHighlight } = useDeepLinkedRow({
    datasetId,
    rowId,
    taskId: task?.id,
    currentVersion: queries.currentVersion,
    rowsPerPage: state.pagination.rowsPerPage,
    currentPage: state.pagination.page,
    dispatch,
  });

  const handleViewRow = useCallback(
    (id: string) => {
      track("dataset/row_drawer_opened", { dataset_id: datasetId, task_id: task?.id, source: "table" });
      setRowId(id);
    },
    [datasetId, task?.id, setRowId]
  );

  const handleBack = useCallback(() => {
    runGuardedNavigation(() => navigate(`/tasks/${task?.id}/datasets`));
  }, [runGuardedNavigation, navigate, task?.id]);

  useEffect(() => {
    registerBlocker(hasUnsavedWork);
    return () => registerBlocker(false);
  }, [hasUnsavedWork, registerBlocker]);

  const handleViewExperiments = useCallback(() => {
    track("dataset/experiments_viewed", { dataset_id: datasetId, task_id: task?.id });
    navigate(`/tasks/${task?.id}/datasets/${datasetId}/experiments`);
  }, [navigate, task?.id, datasetId]);

  const handleVersionSwitch = useCallback(
    (versionNumber: number) => {
      if (hasUnsavedWork) {
        dispatch({
          type: "UI/SHOW_CONFIRMATION",
          payload: { type: "unsavedVersionSwitch", targetVersion: versionNumber },
        });
        return;
      }
      track("dataset/version_selected", { dataset_id: datasetId, task_id: task?.id });
      dispatch({ type: "VERSION/SELECT", payload: versionNumber });
    },
    [hasUnsavedWork, dispatch, datasetId, task?.id]
  );

  const handleConfirmVersionSwitch = useCallback(() => {
    if (state.confirmation.targetVersion !== null) {
      track("dataset/version_switch_confirmed", { dataset_id: datasetId, task_id: task?.id });
      dispatch({ type: "VERSION/SELECT", payload: state.confirmation.targetVersion });
      dispatch({ type: "DATA/CLEAR_CHANGES" });
    }
    dispatch({ type: "UI/HIDE_CONFIRMATION" });
  }, [state.confirmation.targetVersion, dispatch, datasetId, task?.id]);

  const handleVersionRestore = useCallback(
    (versionNumber: number) => {
      dispatch({
        type: "UI/SHOW_CONFIRMATION",
        payload: { type: "restoreVersion", targetVersion: versionNumber },
      });
    },
    [dispatch]
  );

  const handleConfirmRestore = useCallback(() => {
    if (state.confirmation.targetVersion !== null && !mutations.restoreVersion.isPending) {
      mutations.restoreVersion.mutate({ versionNumber: state.confirmation.targetVersion });
    }
    dispatch({ type: "UI/HIDE_CONFIRMATION" });
  }, [state.confirmation.targetVersion, mutations.restoreVersion, dispatch]);

  const handleAddRow = useCallback(
    async (rowData: Record<string, unknown>) => {
      track("dataset/row_added", { dataset_id: datasetId, task_id: task?.id });
      dispatch({ type: "DATA/ADD_ROW", payload: rowData });
      dispatch({ type: "UI/TOGGLE_ADD_MODAL", payload: false });
    },
    [dispatch, datasetId, task?.id]
  );

  const handleUpdateRow = useCallback(
    async (rowData: Record<string, unknown>) => {
      if (!state.modals.edit.row) return;
      track("dataset/row_updated", { dataset_id: datasetId, task_id: task?.id });
      dispatch({ type: "DATA/UPDATE_ROW", payload: { id: state.modals.edit.row.id, data: rowData } });
      dispatch({ type: "UI/CLOSE_EDIT_MODAL" });
    },
    [state.modals.edit.row, dispatch, datasetId, task?.id]
  );

  const handleDeleteRow = useCallback(
    (id: string) => {
      track("dataset/row_deleted", { dataset_id: datasetId, task_id: task?.id });
      dispatch({ type: "DATA/DELETE_ROW", payload: id });
    },
    [dispatch, datasetId, task?.id]
  );

  const handleConfigureColumns = useCallback(
    async (columns: string[], newColumnDefaults: ColumnDefaults, applyToExisting: boolean) => {
      if (queries.dataset && datasetId) {
        const existingMetadata = (queries.dataset.metadata as Record<string, unknown>) ?? {};
        await mutations.updateDataset.mutateAsync({
          name: queries.dataset.name,
          description: queries.dataset.description ?? undefined,
          metadata: {
            ...existingMetadata,
            columnDefaults: newColumnDefaults,
          },
        });

        if (applyToExisting && queries.totalRowCount > 0) {
          mutations.applyDefaults.mutate({ columnDefaults: newColumnDefaults });
        }
      }

      dispatch({ type: "DATA/SET_COLUMNS", payload: columns });
    },
    [dispatch, queries.dataset, queries.totalRowCount, datasetId, mutations]
  );

  const handleImportData = useCallback(
    (csvColumns: string[], csvRows: Record<string, string>[]) => {
      dispatch({ type: "DATA/IMPORT_ROWS", payload: { columns: csvColumns, rows: csvRows } });
      dispatch({ type: "UI/TOGGLE_IMPORT_MODAL", payload: false });
    },
    [dispatch]
  );

  const handleFillColumn = useCallback(
    (columnName: string) => {
      if (hasUnsavedChanges) {
        dispatch({
          type: "UI/SHOW_CONFIRMATION",
          payload: { type: "unsavedFillColumn", targetColumn: columnName },
        });
        return;
      }
      track("dataset/fill_column_opened", { dataset_id: datasetId, task_id: task?.id });
      dispatch({ type: "UI/OPEN_FILL_MODAL", payload: columnName });
    },
    [hasUnsavedChanges, dispatch, datasetId, task?.id]
  );

  const handleConfirmFillColumn = useCallback(() => {
    if (state.confirmation.targetColumn) {
      dispatch({ type: "UI/OPEN_FILL_MODAL", payload: state.confirmation.targetColumn });
    }
    dispatch({ type: "UI/HIDE_CONFIRMATION" });
  }, [state.confirmation.targetColumn, dispatch]);

  const handleFillColumnApply = useCallback(
    (value: string) => {
      if (state.modals.fill.columnName) {
        mutations.fillColumn.mutate({ columnName: state.modals.fill.columnName, value });
      }
    },
    [state.modals.fill.columnName, mutations.fillColumn]
  );

  const handleExport = useCallback(async () => {
    if (!queries.dataset || !api || !datasetId || queries.currentVersion === undefined || queries.totalRowCount === 0) {
      return;
    }

    track("dataset/export_clicked", { dataset_id: datasetId, task_id: task?.id });
    setIsExporting(true);
    try {
      const allRows = await fetchAllDatasetRows(api, datasetId, queries.currentVersion);
      exportDatasetToCSV(queries.dataset.name, allRows);
      showSnackbar("Dataset exported successfully!", "success");
    } catch {
      showSnackbar("Failed to export dataset. Please try again.", "error");
    } finally {
      setIsExporting(false);
    }
  }, [queries.dataset, queries.currentVersion, queries.totalRowCount, api, datasetId, task?.id, showSnackbar]);

  const handleAcceptSyntheticRows = useCallback(
    (rows: { data: { column_name: string; column_value: string }[] }[]) => {
      rows.forEach((row) => {
        const rowData: Record<string, unknown> = {};
        row.data.forEach((col) => {
          rowData[col.column_name] = col.column_value;
        });
        dispatch({ type: "DATA/ADD_ROW", payload: rowData });
      });
      dispatch({ type: "UI/TOGGLE_SYNTHETIC_MODAL", payload: false });
      showSnackbar(`Added ${rows.length} synthetic row${rows.length !== 1 ? "s" : ""}`, "success");
    },
    [dispatch, showSnackbar]
  );

  if (queries.isLoading && !queries.dataset) {
    return <DatasetLoadingState type="full" />;
  }

  if (!queries.dataset) {
    return (
      <Box sx={{ p: 3 }}>
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={handleBack}>
              Back to Datasets
            </Button>
          }
        >
          {queries.datasetError?.message || "Dataset not found"}
        </Alert>
      </Box>
    );
  }

  return (
    <Box
      sx={{
        width: "100%",
        height: getContentHeight(),
        display: "flex",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          flex: state.versionDrawerOpen ? "1 1 auto" : "1 1 100%",
          transition: "flex 0.3s ease",
          display: "grid",
          gridTemplateRows: "auto 1fr auto",
          overflow: "hidden",
          minWidth: 0,
        }}
      >
        <DatasetHeader
          datasetName={queries.dataset.name}
          description={queries.dataset.description}
          hasUnsavedChanges={hasUnsavedWork}
          isSaving={mutations.save.isPending}
          isExporting={isExporting}
          canSave={hasUnsavedChanges && !mutations.save.isPending}
          canAddRow={state.columns.length > 0}
          columnCount={state.columns.length}
          rowCount={state.rows.length}
          totalRowCount={queries.totalRowCount}
          onBack={handleBack}
          onSave={() => mutations.save.mutate()}
          onConfigureColumns={() => {
            track("dataset/columns_config_opened", { dataset_id: datasetId, task_id: task?.id });
            dispatch({ type: "UI/TOGGLE_CONFIGURE_MODAL", payload: true });
          }}
          onAddRow={() => dispatch({ type: "UI/TOGGLE_ADD_MODAL", payload: true })}
          onExport={handleExport}
          onImport={() => {
            track("dataset/import_opened", { dataset_id: datasetId, task_id: task?.id });
            dispatch({ type: "UI/TOGGLE_IMPORT_MODAL", payload: true });
          }}
          onOpenVersions={() => {
            track("dataset/version_drawer_opened", { dataset_id: datasetId, task_id: task?.id });
            dispatch({ type: "UI/TOGGLE_VERSION_DRAWER", payload: true });
          }}
          onViewExperiments={handleViewExperiments}
          onGenerateSynthetic={() => dispatch({ type: "UI/TOGGLE_SYNTHETIC_MODAL", payload: true })}
          searchValue={state.searchQuery}
          onSearchChange={(q) => {
            track("dataset/search_changed", { dataset_id: datasetId, task_id: task?.id });
            dispatch({ type: "VIEW/SET_SEARCH", payload: q });
          }}
          onSearchClear={() => {
            track("dataset/search_changed", { dataset_id: datasetId, task_id: task?.id });
            dispatch({ type: "VIEW/SET_SEARCH", payload: "" });
          }}
        />

        {state.columns.length === 0 ? (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              flex: 1,
            }}
          >
            <Box sx={{ textAlign: "center", p: 3 }}>
              <Box
                sx={(theme) => ({
                  fontWeight: 600,
                  fontSize: "1.25rem",
                  color: theme.palette.text.primary,
                  mb: 1,
                })}
              >
                No columns defined
              </Box>
              <Box sx={(theme) => ({ color: theme.palette.text.secondary, mb: 2 })}>
                Start by adding columns to define your dataset structure.
                <br />
                Click "Configure Columns" to get started.
              </Box>
            </Box>
          </Box>
        ) : (
          <DatasetTable
            datasetId={datasetId}
            taskId={task?.id}
            columns={state.columns}
            rows={filteredRows}
            isLoading={queries.versionLoading}
            error={queries.versionError}
            sortColumn={state.sorting.column}
            sortDirection={state.sorting.direction}
            onSort={(col) => {
              track("dataset/sort_changed", { dataset_id: datasetId, task_id: task?.id });
              dispatch({ type: "VIEW/TOGGLE_SORT", payload: col });
            }}
            onEditRow={(row) => dispatch({ type: "UI/OPEN_EDIT_MODAL", payload: row })}
            onDeleteRow={handleDeleteRow}
            onFillColumn={handleFillColumn}
            onOpenTrace={handleOpenSourceTrace}
            onViewRow={handleViewRow}
            highlightedRowId={highlightedRowId}
            onHighlightEnd={clearHighlight}
            searchQuery={state.searchQuery}
          />
        )}

        {state.rows.length > 0 && (
          <Box
            sx={(theme) => ({
              borderTop: 1,
              borderColor: theme.palette.divider,
              backgroundColor: theme.palette.background.paper,
            })}
          >
            <TablePagination
              component="div"
              count={queries.totalRowCount}
              page={state.pagination.page}
              onPageChange={(_, p) => {
                track("dataset/pagination_changed", { dataset_id: datasetId, task_id: task?.id });
                dispatch({ type: "VIEW/SET_PAGE", payload: p });
              }}
              rowsPerPage={state.pagination.rowsPerPage}
              onRowsPerPageChange={(e) => {
                track("dataset/pagination_changed", { dataset_id: datasetId, task_id: task?.id });
                dispatch({ type: "VIEW/SET_ROWS_PER_PAGE", payload: parseInt(e.target.value, 10) });
              }}
              rowsPerPageOptions={[10, 25, 50, 100]}
            />
          </Box>
        )}
      </Box>

      {state.versionDrawerOpen && task && datasetId && queries.dataset && (
        <VersionDrawer
          taskId={task.id}
          datasetId={datasetId}
          datasetName={queries.dataset.name}
          currentVersionNumber={queries.currentVersion}
          latestVersionNumber={queries.latestVersion}
          selectedVersionNumber={state.confirmation.targetVersion}
          onVersionClick={(v) => dispatch({ type: "UI/SHOW_CONFIRMATION", payload: { type: "unsavedVersionSwitch", targetVersion: v } })}
          onClose={() => dispatch({ type: "UI/TOGGLE_VERSION_DRAWER", payload: false })}
          onVersionSelect={handleVersionSwitch}
          onVersionRestore={handleVersionRestore}
          isRestoring={mutations.restoreVersion.isPending}
        />
      )}

      {state.modals.edit.row && (
        <EditRowModal
          open={state.modals.edit.open}
          onClose={() => dispatch({ type: "UI/CLOSE_EDIT_MODAL" })}
          onSubmit={handleUpdateRow}
          rowData={editRowData}
          rowId={state.modals.edit.row.id}
          isLoading={false}
          traceId={state.modals.edit.row.trace_id}
          taskId={task?.id}
          onOpenTrace={handleOpenSourceTrace}
        />
      )}

      <EditRowModal
        open={state.modals.add}
        onClose={() => dispatch({ type: "UI/TOGGLE_ADD_MODAL", payload: false })}
        onSubmit={handleAddRow}
        rowData={addRowData}
        rowId="new"
        isLoading={false}
      />

      <ConfigureColumnsModal
        open={state.modals.configure}
        onClose={() => dispatch({ type: "UI/TOGGLE_CONFIGURE_MODAL", payload: false })}
        onSave={handleConfigureColumns}
        currentColumns={state.columns}
        currentColumnDefaults={state.columnDefaults}
        existingRowCount={queries.totalRowCount}
        datasetId={datasetId}
        taskId={task?.id}
      />

      <ImportDatasetModal
        open={state.modals.import}
        onClose={() => dispatch({ type: "UI/TOGGLE_IMPORT_MODAL", payload: false })}
        onImport={handleImportData}
        currentRowCount={state.rows.length}
        datasetId={datasetId}
        taskId={task?.id}
      />

      <FillColumnModal
        open={state.modals.fill.open}
        columnName={state.modals.fill.columnName ?? ""}
        totalRowCount={queries.totalRowCount}
        onClose={() => dispatch({ type: "UI/CLOSE_FILL_MODAL" })}
        onApply={handleFillColumnApply}
        isLoading={mutations.fillColumn.isPending}
      />

      {datasetId && queries.currentVersion !== undefined && (
        <SyntheticDataModal
          open={state.modals.synthetic}
          onClose={() => dispatch({ type: "UI/TOGGLE_SYNTHETIC_MODAL", payload: false })}
          columns={state.columns}
          existingRowsSample={state.rows.slice(0, 10)}
          datasetId={datasetId}
          versionNumber={queries.currentVersion}
          onAcceptRows={handleAcceptSyntheticRows}
        />
      )}

      <DatasetRowDrawer
        open={!!rowId}
        // Replace on close so Back doesn't reopen the drawer.
        onClose={() => setRowId(null, { history: "replace" })}
        datasetId={datasetId}
        versionNumber={queries.currentVersion}
        rowId={rowId}
        taskId={task?.id}
        onOpenSourceTrace={handleOpenSourceTrace}
      />

      {task && sourceTrace.traceId && (
        <SourceTraceDrawer open={sourceTrace.open} onClose={handleCloseSourceTrace} traceId={sourceTrace.traceId} taskId={task.id} />
      )}

      <ConfirmationModal
        open={isBlocking}
        onClose={cancelNavigation}
        onConfirm={confirmNavigation}
        title="Unsaved Changes"
        message={unsavedNavigationMessage}
        confirmText="Leave Without Saving"
        cancelText="Stay"
      />

      <ConfirmationModal
        open={state.confirmation.type === "unsavedVersionSwitch" && hasUnsavedWork}
        onClose={() => dispatch({ type: "UI/HIDE_CONFIRMATION" })}
        onConfirm={handleConfirmVersionSwitch}
        title="Unsaved Changes"
        message="You have unsaved changes in the current version. If you switch versions now, your changes will be lost. Are you sure you want to continue?"
        confirmText="Switch Version"
        cancelText="Cancel"
      />

      <ConfirmationModal
        open={state.confirmation.type === "unsavedFillColumn" && hasUnsavedChanges}
        onClose={() => dispatch({ type: "UI/HIDE_CONFIRMATION" })}
        onConfirm={handleConfirmFillColumn}
        title="Unsaved Changes"
        message="You have unsaved changes. Filling a column will discard your changes and update all rows on the server. Are you sure you want to continue?"
        confirmText="Discard & Fill Column"
        cancelText="Cancel"
      />

      <ConfirmationModal
        open={state.confirmation.type === "restoreVersion"}
        onClose={() => dispatch({ type: "UI/HIDE_CONFIRMATION" })}
        onConfirm={handleConfirmRestore}
        title="Restore Version"
        message={
          `This will create a new latest version with the contents of version ${state.confirmation.targetVersion}. ` +
          `Existing versions are not modified.` +
          (hasUnsavedWork ? " Your unsaved changes will be lost." : "") +
          " Are you sure you want to continue?"
        }
        confirmText={hasUnsavedWork ? "Discard & Restore" : "Restore Version"}
        cancelText="Cancel"
      />
    </Box>
  );
};
