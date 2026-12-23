import { CurrencySelect, formatCurrencyOption } from "@arthur/shared-components";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import React from "react";

import { rateNeedsAttention } from "@/components/settings/costCurrency";
import type { RateStatus, SupportedCurrency } from "@/lib/api-client/api-client";

// A rate's fetch time is shown as a calendar day in UTC, matching when the provider publishes.
const rateDateFormat = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeZone: "UTC" });

export interface CostCurrencyFieldProps {
  /** The currency picked in the dialog, not yet saved. */
  value: string;
  /** The currency the engine is saved with; the rate warning is about this one. */
  savedCurrency: string;
  currencies: readonly SupportedCurrency[];
  canChange: boolean;
  rateStatus: RateStatus;
  rateUpdatedAt: string | null;
  disabled?: boolean;
  onChange: (currency: SupportedCurrency) => void;
}

const getRateWarning = (savedCurrency: string, rateStatus: RateStatus, rateUpdatedAt: string | null) => {
  if (rateStatus === "stale" && rateUpdatedAt) {
    return `The ${savedCurrency} exchange rate couldn't be refreshed. Costs use the rate from ${rateDateFormat.format(new Date(rateUpdatedAt))}.`;
  }

  return `No exchange rate is available for ${savedCurrency}, so costs are shown in USD.`;
};

/** The currency LLM costs are shown in across the engine. Org admins pick it; others see it. */
export const CostCurrencyField: React.FC<CostCurrencyFieldProps> = ({
  value,
  savedCurrency,
  currencies,
  canChange,
  rateStatus,
  rateUpdatedAt,
  disabled,
  onChange,
}) => {
  const showRateWarning = canChange && rateNeedsAttention(rateStatus);

  return (
    <Box sx={{ mt: 2 }} data-testid="cost-currency">
      <Typography variant="body2" sx={{ mb: 1 }}>
        Cost currency
      </Typography>
      {canChange ? (
        <CurrencySelect
          value={value as SupportedCurrency}
          currencies={currencies}
          onChange={onChange}
          disabled={disabled}
          label="Cost currency"
          data-testid="cost-currency-select"
          sx={{ width: "100%" }}
        />
      ) : (
        <Typography sx={{ fontWeight: 500 }} data-testid="cost-currency-value">
          {formatCurrencyOption(savedCurrency)}
        </Typography>
      )}
      <Typography variant="caption" sx={(theme) => ({ mt: 1, display: "block", color: theme.palette.text.secondary })}>
        Costs are estimated in USD and converted from USD for everyone using this engine.
      </Typography>
      {showRateWarning && (
        <Alert
          severity="warning"
          sx={{ mt: 1 }}
          data-testid="cost-currency-rate-warning"
          action={
            <Tooltip title="Engines without internet access take rates from the CURRENCY_USD_RATES environment variable.">
              <InfoOutlinedIcon fontSize="small" sx={{ mt: 0.75, mr: 1 }} data-testid="cost-currency-offline-rates-hint" />
            </Tooltip>
          }
        >
          {getRateWarning(savedCurrency, rateStatus, rateUpdatedAt)}
        </Alert>
      )}
    </Box>
  );
};
