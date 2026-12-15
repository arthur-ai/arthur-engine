import type { SupportedCurrency } from "@/lib/api-client/api-client";

export interface SettingsEvents {
  "settings/cost_currency_changed": { currency: SupportedCurrency };
}
