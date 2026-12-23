import { CopyableChip, formatCost, type DisplayCurrency } from "@arthur/shared-components";
import OpenInNewIcon from "@mui/icons-material/OpenInNew";
import { Chip, IconButton, Tooltip, Typography } from "@mui/material";
import { createMRTColumnHelper } from "material-react-table";
import { Link } from "react-router";

import { serializeDrawerTarget } from "@/components/traces/hooks/useDrawerTarget";
import { AgenticAnnotationResponse } from "@/lib/api-client/api-client";
import { formatDateInTimezone } from "@/utils/formatters";
import { getStatusChipSx } from "@/utils/statusChipStyles";

const columnHelper = createMRTColumnHelper<AgenticAnnotationResponse>();

export const createColumns = ({
  taskId,
  currency,
  timezone,
  use24Hour,
}: {
  taskId: string;
  currency: DisplayCurrency;
  timezone: string;
  use24Hour: boolean;
}) => [
  columnHelper.accessor("trace_id", {
    header: "Trace ID",
    Cell: ({ cell }) => (
      <CopyableChip label={cell.getValue()} sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontSize: "0.75rem" })} />
    ),
  }),
  columnHelper.accessor("annotation_score", {
    header: "Score",
    Cell: ({ cell }) => {
      const score = cell.getValue();
      return <Typography variant="body2">{score != null ? score : "—"}</Typography>;
    },
  }),
  columnHelper.accessor("run_status", {
    header: "Status",
    Cell: ({ cell }) => {
      const status = cell.getValue();
      return status ? (
        <Chip label={status} size="small" variant="outlined" sx={getStatusChipSx(status)} />
      ) : (
        <Typography variant="body2">—</Typography>
      );
    },
  }),
  columnHelper.accessor("cost", {
    header: "Cost",
    Cell: ({ cell }) => {
      const cost = cell.getValue();
      return <Typography variant="body2">{cost != null ? formatCost(cost, currency) : "N/A"}</Typography>;
    },
  }),
  columnHelper.accessor("created_at", {
    header: "Created",
    Cell: ({ cell }) => (
      <Typography
        variant="body2"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
        })}
      >
        {formatDateInTimezone(cell.getValue(), timezone, { hour12: !use24Hour })}
      </Typography>
    ),
  }),
  columnHelper.display({
    id: "view_trace",
    header: "",
    size: 48,
    Cell: ({ row }) => (
      <Tooltip title="View trace">
        <IconButton
          size="small"
          component={Link}
          to={`/tasks/${taskId}/traces${serializeDrawerTarget({ target: "trace", id: row.original.trace_id })}`}
          onClick={(e: React.MouseEvent) => e.stopPropagation()}
        >
          <OpenInNewIcon fontSize="small" />
        </IconButton>
      </Tooltip>
    ),
  }),
];
