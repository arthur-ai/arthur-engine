import { TokenCostTooltip, TokenCountTooltip } from "@arthur/shared-components/traces";
import { Stack, Typography } from "@mui/material";

import { getSessionTotals } from "../../utils/sessions";
import { TraceRenderer } from "../session/TraceRenderer";

import { TraceResponse } from "@/lib/api";
import { SessionTracesResponse } from "@/lib/api-client/api-client";

type SessionDrawerBodyProps = {
  session: SessionTracesResponse;
};

export const SessionDrawerBody = ({ session }: SessionDrawerBodyProps) => {
  const { token, cost } = getSessionTotals(session);

  return (
    <Stack spacing={0} sx={{ height: "100%" }}>
      <Stack
        direction="row"
        sx={(theme) => ({
          justifyContent: "space-between",
          alignItems: "center",
          px: 4,
          py: 2,
          backgroundColor: theme.palette.action.hover,
          borderBottom: "1px solid",
          borderColor: theme.palette.divider,
        })}
      >
        <Stack
          direction="column"
          sx={{
            gap: 1,
          }}
        >
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            Session Details
          </Typography>
          <Typography
            variant="h5"
            sx={(theme) => ({
              color: theme.palette.text.primary,
              fontWeight: "bold",
            })}
          >
            {session.session_id}
          </Typography>
        </Stack>
      </Stack>

      <Stack
        sx={{
          gap: 2,
          p: 4,
        }}
      >
        <Stack
          direction="row"
          sx={{
            alignItems: "center",
            gap: 2,
          }}
        >
          <TokenCountTooltip prompt={token.prompt} completion={token.completion} total={token.total} />
          <TokenCostTooltip prompt={cost.prompt} completion={cost.completion} total={cost.total} unpricedSpanCount={cost.unpricedSpanCount} />
        </Stack>
        <Typography
          variant="body1"
          sx={(theme) => ({
            color: theme.palette.text.primary,
            my: 0,
          })}
        >
          <strong>{session.count} trace(s)</strong> in this session
        </Typography>
        {session.traces.map((trace: TraceResponse) => (
          <TraceRenderer key={trace.trace_id} trace={trace} />
        ))}
      </Stack>
    </Stack>
  );
};
