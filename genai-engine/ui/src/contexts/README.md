# Contexts

React Context providers for app-wide state. This document covers display settings and how they relate to the backend currency conversion service.

## DisplaySettingsContext

**Purpose:** Provides the current display settings from the API, including the currency costs (e.g. AI usage) are shown in.

- **API:** Fetches `GET /api/v2/display-settings`, which returns `default_currency`, `usd_exchange_rate` (units of that currency one USD buys) and `exchange_rate_updated_at`.
- **Hook:** `useDisplaySettings()` returns `{ currency, isLoading, ... }`, where `currency` is a `DisplayCurrency` (`{ code, usdRate, rateDate }`) from `@arthur/shared-components`. Must be used inside `DisplaySettingsProvider`.
- **Default:** If the API is pending or fails, or returns no rate, `currency` is USD with a rate of 1.

### Costs are USD; conversion happens for display

- Every cost in the engine's API responses is in USD, whatever the configured currency.
- The display currency starts as **`CURRENCY_DEFAULT_CURRENCY`** (e.g. `CURRENCY_DEFAULT_CURRENCY=EUR` in `.env` or Docker). Org admins can change it in Settings, which wins. The display settings API returns it together with the rate from USD and its `rate_status`; the backend fetches and caches rates, or takes them from `CURRENCY_USD_RATES` on air-gapped engines.
- The UI converts USD costs with that rate only when it formats them, so data never mixes currencies.

### Showing a cost in the UI

Pass the USD amount and the display currency to `formatCost` from `@arthur/shared-components`, which converts and formats it:

```tsx
import { formatCost } from "@arthur/shared-components";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";

const { currency } = useDisplaySettings();
// ...
formatCost(trace.total_token_cost, currency);
```

`formatCost` shows small amounts with three significant digits, larger ones with the currency's usual decimals, zero as zero, and `null`/`undefined` as "—" (unknown, not free). Pass the cost as the API returns it; replacing a missing cost with `0` would show it as free.
