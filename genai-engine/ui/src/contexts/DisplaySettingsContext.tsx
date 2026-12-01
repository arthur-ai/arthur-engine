import { type DisplayCurrency, USD } from "@arthur/shared-components";
import React, { createContext, useContext, ReactNode } from "react";

import { useApi } from "@/hooks/useApi";
import { useApiQuery } from "@/hooks/useApiQuery";
import type { DisplaySettingsResponse, RateStatus } from "@/lib/api-client/api-client";
import { useUserSettingsStore } from "@/stores/user-settings.store";

/** Query key used by the display settings API call (for cache invalidation). */
export const DISPLAY_SETTINGS_QUERY_KEY = ["getDisplaySettingsApiV2DisplaySettingsGet"] as const;

const defaultDisplaySettings: DisplaySettingsResponse = { default_currency: "USD" };

interface DisplaySettingsContextValue {
  /** Currency the API's USD costs are shown in, with the rate to convert them. USD when the engine has no rate. */
  currency: DisplayCurrency;
  /** The currency the engine is set to, even while its rate is unavailable and costs show in USD. */
  defaultCurrency: string;
  /** Where the rate came from, and whether it is current. */
  rateStatus: RateStatus;
  /** When the rate was fetched, as an ISO timestamp; null for USD and for a rate the deployment sets. */
  rateUpdatedAt: string | null;
  /** True only when BOTH server and user have chatbot enabled. */
  chatbotEnabled: boolean;
  /** Whether the server allows chatbot at all. */
  serverChatbotEnabled: boolean;
  enableChatbot: boolean;
  setEnableChatbot: (enableChatbot: boolean) => void;
  isLoading: boolean;
  timezone: string;
  setTimezone: (timezone: string) => void;
  use24Hour: boolean;
  setUse24Hour: (use24Hour: boolean) => void;
  /** URL of the Arthur Platform (Scope) for this deployment. Null if not configured. */
  scopeUrl: string | null;
}

const DisplaySettingsContext = createContext<DisplaySettingsContextValue | undefined>(undefined);

export const useDisplaySettings = () => {
  const ctx = useContext(DisplaySettingsContext);
  if (ctx === undefined) {
    throw new Error("useDisplaySettings must be used within DisplaySettingsProvider");
  }
  return ctx;
};

const getDisplayCurrency = (settings: DisplaySettingsResponse): DisplayCurrency => {
  if (settings.usd_exchange_rate == null) return USD;

  return {
    code: settings.default_currency ?? "USD",
    usdRate: settings.usd_exchange_rate,
    rateDate: settings.exchange_rate_updated_at ?? null,
  };
};

interface DisplaySettingsProviderProps {
  children: ReactNode;
}

export const DisplaySettingsProvider: React.FC<DisplaySettingsProviderProps> = ({ children }) => {
  const api = useApi();
  const { data, isPending } = useApiQuery<"getDisplaySettingsApiV2DisplaySettingsGet">({
    method: "getDisplaySettingsApiV2DisplaySettingsGet",
    args: [],
    enabled: !!api,
    queryOptions: { staleTime: 5 * 60 * 1000 },
  });
  const settings: DisplaySettingsResponse = data ?? defaultDisplaySettings;
  const timezone = useUserSettingsStore((s) => s.timezone);
  const setTimezone = useUserSettingsStore((s) => s.setTimezone);
  const use24Hour = useUserSettingsStore((s) => s.use24Hour);
  const setUse24Hour = useUserSettingsStore((s) => s.setUse24Hour);
  const enableChatbot = useUserSettingsStore((s) => s.enableChatbot);
  const setEnableChatbot = useUserSettingsStore((s) => s.setEnableChatbot);

  const serverChatbotEnabled = (settings as DisplaySettingsResponse & { chatbot_enabled?: boolean }).chatbot_enabled ?? true;

  const value: DisplaySettingsContextValue = {
    currency: getDisplayCurrency(settings),
    defaultCurrency: settings.default_currency ?? "USD",
    rateStatus: settings.rate_status ?? "not_needed",
    rateUpdatedAt: settings.exchange_rate_updated_at ?? null,
    chatbotEnabled: serverChatbotEnabled && enableChatbot,
    serverChatbotEnabled,
    enableChatbot,
    setEnableChatbot,
    isLoading: isPending,
    timezone,
    setTimezone,
    use24Hour,
    setUse24Hour,
    scopeUrl: settings.scope_url ?? null,
  };

  return <DisplaySettingsContext.Provider value={value}>{children}</DisplaySettingsContext.Provider>;
};
