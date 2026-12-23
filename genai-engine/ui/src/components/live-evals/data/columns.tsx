import { CopyableChip } from "@arthur/shared-components";
import { Chip, Link as MuiLink, Tooltip, Typography } from "@mui/material";
import { createColumnHelper, createSortedRowModel, rowSortingFeature, sortFn_datetime, tableFeatures } from "@tanstack/react-table";
import { Link } from "react-router";

import { LiveEvalActions } from "../components/actions";

import type { ContinuousEvalResponse } from "@/lib/api-client/api-client";
import { formatDateInTimezone } from "@/utils/formatters";

export const liveEvalFeatures = tableFeatures({
  rowSortingFeature,
  sortedRowModel: createSortedRowModel(),
  sortFns: { datetime: sortFn_datetime },
});

const columnHelper = createColumnHelper<typeof liveEvalFeatures, ContinuousEvalResponse>();

export const createColumns = ({ onEdit, timezone, use24Hour }: { onEdit: (id: string) => void; timezone: string; use24Hour: boolean }) => {
  return columnHelper.columns([
    columnHelper.accessor("name", {
      header: "Name",
      cell: ({ getValue, row }) => {
        const { task_id, id } = row.original;
        return (
          <MuiLink component={Link} to={`/tasks/${task_id}/continuous-evals/${id}`} className="text-nowrap">
            {getValue()}
          </MuiLink>
        );
      },
    }),
    columnHelper.accessor("enabled", {
      header: "Status",
      cell: ({ getValue }) => {
        const enabled = getValue();
        return <Chip label={enabled ? "Enabled" : "Disabled"} color={enabled ? "success" : "default"} size="small" />;
      },
    }),
    columnHelper.accessor("description", {
      header: "Description",
      cell: ({ getValue }) => {
        const description = getValue();
        return (
          <Tooltip title={description} className="w-min">
            <Typography
              variant="body2"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                maxWidth: 200,
              })}
            >
              {description}
            </Typography>
          </Tooltip>
        );
      },
    }),
    columnHelper.accessor(
      (row) => {
        const { llm_eval_name, llm_eval_version } = row;
        return `${llm_eval_name} v${llm_eval_version}`;
      },
      {
        id: "llm-evaluator",
        header: "Evaluator",
        cell: ({ getValue }) => {
          return (
            <Typography
              variant="body2"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
              })}
            >
              {getValue()}
            </Typography>
          );
        },
      }
    ),
    columnHelper.accessor("created_at", {
      header: "Created At",
      sortFn: "datetime",
      cell: ({ getValue }) => formatDateInTimezone(getValue(), timezone, { hour12: !use24Hour }),
    }),
    columnHelper.accessor("updated_at", {
      header: "Updated At",
      sortFn: "datetime",
      cell: ({ getValue }) => formatDateInTimezone(getValue(), timezone, { hour12: !use24Hour }),
    }),
    columnHelper.accessor("id", {
      header: "ID",
      cell: ({ getValue }) => {
        const id = getValue();
        return <CopyableChip label={id} sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace })} />;
      },
    }),
    columnHelper.display({
      id: "actions",
      cell: ({ row }) => {
        return <LiveEvalActions config={row.original} onEdit={onEdit} />;
      },
    }),
  ]);
};
