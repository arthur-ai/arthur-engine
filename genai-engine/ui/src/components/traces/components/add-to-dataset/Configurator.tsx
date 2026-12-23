import { withForm } from "@arthur/shared-components/traces";
import AddIcon from "@mui/icons-material/Add";
import CircleNotificationsOutlinedIcon from "@mui/icons-material/CircleNotificationsOutlined";
import WarningAmberRoundedIcon from "@mui/icons-material/WarningAmberRounded";
import { Alert, Autocomplete, Badge, Button, Skeleton, TextField, Tooltip, Typography } from "@mui/material";
import { Stack } from "@mui/material";
import { Link } from "@mui/material";
import { useField, useStore } from "@tanstack/react-form";
import { useEffect, useRef } from "react";
import { Link as RouterLink } from "react-router";

import { FillFromObjectButton } from "./FillFromObjectButton";
import { addToDatasetFormOptions, Column, hasSelectedTransform } from "./form/shared";
import { SpanSelector } from "./SpanSelector";

import { MAX_DATASET_ROWS } from "@/constants/datasetConstants";
import { useDatasetVersionData } from "@/hooks/useDatasetVersionData";
import { useTask } from "@/hooks/useTask";
import { DatasetResponse, NestedSpanWithMetricsResponse } from "@/lib/api-client/api-client";

export const Configurator = withForm({
  ...addToDatasetFormOptions,
  props: {} as {
    dataset: DatasetResponse;
    datasetSchemaColumns: string[];
    spans: NestedSpanWithMetricsResponse[];
    onAddColumn: () => void;
    ignoredTransformVariables: string[];
  },
  render: function Render({ form, dataset, datasetSchemaColumns, spans, onAddColumn, ignoredTransformVariables }) {
    const { task } = useTask();
    const ref = useRef<HTMLDivElement>(null);
    const { version, isLoading } = useDatasetVersionData(dataset.id, dataset.latest_version_number ?? undefined, 0, 1);

    const transform = useStore(form.store, (state) => state.values.transform);
    const transformSelected = hasSelectedTransform(transform);

    useEffect(() => {
      // When a transform is selected, transform-selector is authoritative for
      // the columns array. Skip seeding here to avoid re-introducing dropped
      // transform-only variables or stale entries.
      if (transformSelected) return;

      const existingColumns = form.state.values.columns ?? [];
      const existingColumnNames = new Set(existingColumns.map((col) => col.name));

      const additions = datasetSchemaColumns
        .filter((columnName) => !existingColumnNames.has(columnName))
        .map((columnName) => ({
          name: columnName,
          value: "",
          path: "",
        }));

      if (additions.length === 0) return;

      form.setFieldValue("columns", [...existingColumns, ...additions]);
    }, [form, datasetSchemaColumns, transformSelected]);

    const field = useField({ form, name: "columns" as const });

    if (isLoading)
      return (
        <div className="grid grid-cols-[1fr_2fr] gap-2">
          <Skeleton variant="rectangular" height={32} />
          <Skeleton variant="rectangular" height={124} />
        </div>
      );

    const canAddRow = (version?.total_count ?? 0) < MAX_DATASET_ROWS;

    if (!canAddRow) {
      return (
        <Alert severity="warning">
          Maximum row limit reached for this dataset.{" "}
          <Link component={RouterLink} to={`/tasks/${task?.id}/datasets/${dataset.id}`} prefetch="intent">
            View dataset
          </Link>
          .
        </Alert>
      );
    }

    const handleFillColumns = (updatedColumns: Column[]) => {
      form.setFieldValue("columns", updatedColumns);
    };

    return (
      <Stack
        direction="column"
        sx={{
          gap: 2,
        }}
      >
        {transformSelected && ignoredTransformVariables.length > 0 && (
          <Alert severity="warning">
            The following transform {ignoredTransformVariables.length === 1 ? "variable is" : "variables are"} not part of this dataset's schema and
            will be ignored: {ignoredTransformVariables.join(", ")}. Add a matching column to the dataset to capture{" "}
            {ignoredTransformVariables.length === 1 ? "it" : "them"}.
          </Alert>
        )}
        {field.state.value.length > 0 && <FillFromObjectButton spans={spans} columns={field.state.value} onFillColumns={handleFillColumns} />}
        <div className="grid grid-cols-[1fr_2fr] gap-2" ref={ref}>
          {field.state.value.map((column, index) => (
            <form.Field mode="array" name={`columns[${index}].value` as const} key={column.name || index}>
              {(field) => (
                <>
                  <div className="grid grid-cols-subgrid col-span-2">
                    <Stack
                      sx={{
                        alignItems: "flex-start",
                        gap: 1,
                      }}
                    >
                      <Stack
                        direction="row"
                        sx={{
                          alignItems: "center",
                          gap: 1,
                        }}
                      >
                        <Typography
                          variant="body2"
                          sx={{
                            fontWeight: "medium",
                          }}
                        >
                          {column.name}
                        </Typography>
                        {column.matchCount !== undefined && column.matchCount === 0 && (
                          <Tooltip title="0 spans matched">
                            <WarningAmberRoundedIcon fontSize="small" color="warning" />
                          </Tooltip>
                        )}
                        {column.matchCount !== undefined && column.matchCount > 1 && (
                          <Tooltip title={`${column.matchCount} matching spans found`}>
                            <Badge badgeContent={column.matchCount} color="warning" showZero={false}>
                              <CircleNotificationsOutlinedIcon fontSize="small" color="warning" />
                            </Badge>
                          </Tooltip>
                        )}
                      </Stack>
                      {column.matchCount && column.matchCount > 1 && column.allMatches ? (
                        <Autocomplete
                          size="small"
                          options={column.allMatches}
                          value={column.allMatches.find((m) => m.span_id === column.selectedSpanId) || column.allMatches[0]}
                          sx={{ width: "100%" }}
                          renderInput={(params) => <TextField {...params} label="Select Span" placeholder="Choose which span to use" />}
                          renderOption={(props, option) => (
                            <li {...props} key={option.span_id}>
                              <Stack direction="column" spacing={0.5}>
                                <Typography
                                  variant="body2"
                                  sx={{
                                    fontWeight: "medium",
                                  }}
                                >
                                  {option.span_name}
                                </Typography>
                                <Typography
                                  variant="caption"
                                  noWrap
                                  sx={(theme) => ({
                                    color: theme.palette.text.secondary,
                                  })}
                                >
                                  → {option.extractedValue}
                                </Typography>
                              </Stack>
                            </li>
                          )}
                          onChange={(_, value) => {
                            if (value) {
                              const allColumns = form.state.values.columns;
                              const updatedColumns = allColumns.map((col, idx) =>
                                idx === index
                                  ? {
                                      ...col,
                                      selectedSpanId: value.span_id,
                                      value: value.extractedValue,
                                    }
                                  : col
                              );
                              form.setFieldValue("columns", updatedColumns);
                            }
                          }}
                          getOptionLabel={(option) => `${option.span_name}`}
                          isOptionEqualToValue={(option, value) => option.span_id === value.span_id}
                        />
                      ) : (
                        <SpanSelector form={form} spans={spans} name={column.name} container={ref.current!} index={index} />
                      )}
                    </Stack>
                    <Stack
                      sx={{
                        gap: 1,
                      }}
                    >
                      <Typography
                        variant="body2"
                        sx={{
                          fontWeight: "medium",
                        }}
                      >
                        Extracted Value {column.path && `(${column.path})`}
                      </Typography>
                      <TextField
                        placeholder="Select a span and drill down through its keys to extract data"
                        multiline
                        minRows={3}
                        maxRows={10}
                        value={field.state.value}
                        onChange={(e) => field.handleChange(e.target.value)}
                        slotProps={{
                          input: {
                            sx: {
                              maxHeight: "240px",
                              overflow: "auto",
                            },
                          },
                        }}
                      />
                    </Stack>
                  </div>
                </>
              )}
            </form.Field>
          ))}
        </div>
        <Button variant="outlined" startIcon={<AddIcon />} onClick={onAddColumn} fullWidth>
          Add New Column
        </Button>
      </Stack>
    );
  },
});
