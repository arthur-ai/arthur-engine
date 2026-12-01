import { useAuth } from "@/contexts/AuthContext";
import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import type { RateStatus } from "@/lib/api-client/api-client";

/** The role in the backend's `APP_CONFIG_WRITE` (genai-engine/src/schemas/enums.py); update both together. */
const ORG_ADMIN_ROLE = "ORG-ADMIN";

const RATE_STATUSES_NEEDING_ATTENTION: ReadonlySet<RateStatus> = new Set(["stale", "unavailable"]);

export const rateNeedsAttention = (status: RateStatus) => RATE_STATUSES_NEEDING_ATTENTION.has(status);

/** Whether the signed-in user may change the cost currency. Tenant users never see engine-wide settings. */
export const useCanChangeCostCurrency = () => {
  const { me, isTenant } = useAuth();

  return !isTenant && !!me?.roles.includes(ORG_ADMIN_ROLE);
};

/** Whether the rate for the cost currency can't be refreshed. Only users who can change the currency are told, since only they can act on it. */
export const useCurrencyRateNeedsAttention = () => {
  const canChange = useCanChangeCostCurrency();
  const { rateStatus } = useDisplaySettings();

  return canChange && rateNeedsAttention(rateStatus);
};
