import AppsOutlined from "@mui/icons-material/AppsOutlined";
import KeyOutlined from "@mui/icons-material/KeyOutlined";
import LogoutOutlined from "@mui/icons-material/LogoutOutlined";
import SettingsIcon from "@mui/icons-material/Settings";
import { Badge, Box, Divider, IconButton, ListItemIcon, ListItemText, Menu, MenuItem } from "@mui/material";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "axios";
import { useSnackbar } from "notistack";
import React, { useState } from "react";
import { useNavigate } from "react-router";

import { ThemeToggle } from "../common/ThemeToggle";

import { useDefaultModelProvider } from "@/components/model-providers/hooks/useDefaultModelProvider";
import { useCanChangeCostCurrency, useCurrencyRateNeedsAttention } from "@/components/settings/costCurrency";
import { UserSettingsModal } from "@/components/UserSettingsModal";
import type { UserSettings } from "@/components/UserSettingsModal/types";
import { useAuth } from "@/contexts/AuthContext";
import { DISPLAY_SETTINGS_QUERY_KEY, useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { useApi } from "@/hooks/useApi";
import { useApplicationConfiguration } from "@/hooks/useApplicationConfiguration";
import type { ApplicationConfigurationUpdateRequest } from "@/lib/api-client/api-client";
import { track } from "@/services/analytics";

const CHATBOT_CONFIG_QUERY_KEY = ["getChatbotConfigApiV1ChatbotConfigGet"] as const;

export const SettingsMenuButton: React.FC = () => {
  const navigate = useNavigate();
  const api = useApi();
  const queryClient = useQueryClient();
  const { logout, isTenant } = useAuth();
  const {
    timezone,
    use24Hour,
    setTimezone,
    setUse24Hour,
    serverChatbotEnabled,
    enableChatbot,
    setEnableChatbot,
    defaultCurrency,
    rateStatus,
    rateUpdatedAt,
  } = useDisplaySettings();
  const canChangeCostCurrency = useCanChangeCostCurrency();
  const rateNeedsAttention = useCurrencyRateNeedsAttention();
  const {
    data: appConfig,
    isLoading: isLoadingAppConfig,
    error: appConfigError,
    updateConfiguration,
  } = useApplicationConfiguration({ enabled: !isTenant });
  const { enqueueSnackbar } = useSnackbar();
  const [menuAnchorEl, setMenuAnchorEl] = useState<null | HTMLElement>(null);
  const [userSettingsModalOpen, setUserSettingsModalOpen] = useState(false);
  const [isSavingSettings, setIsSavingSettings] = useState(false);

  const isMenuOpen = Boolean(menuAnchorEl);
  const hasAppConfig = !appConfigError && !!appConfig;
  const costCurrency = hasAppConfig
    ? {
        savedCurrency: defaultCurrency,
        currencies: appConfig.supported_currencies,
        canChange: canChangeCostCurrency,
        rateStatus,
        rateUpdatedAt,
      }
    : undefined;

  // eslint-disable-next-line @tanstack/query/exhaustive-deps
  const chatbotConfigQuery = useQuery({
    queryKey: CHATBOT_CONFIG_QUERY_KEY,
    queryFn: async () => {
      if (!api) throw new Error("API client not available");
      const res = await api.api.getChatbotConfigApiV1ChatbotConfigGet();
      return res.data;
    },
    enabled: !!api && userSettingsModalOpen && !isTenant,
    retry: (failureCount, error) => {
      if (axios.isAxiosError(error) && error.response?.status === 403) return false;
      return failureCount < 1;
    },
  });

  const { data: defaultModel } = useDefaultModelProvider(userSettingsModalOpen && !isTenant);
  const defaultModelLabel = defaultModel?.provider && defaultModel?.model_name ? `${defaultModel.provider} · ${defaultModel.model_name}` : null;
  const blacklistEndpoints: string[] = chatbotConfigQuery.data?.blacklist_endpoints ?? [];
  const availableEndpoints: string[] = chatbotConfigQuery.data?.available_endpoints ?? [];

  const handleMenuClose = () => {
    setMenuAnchorEl(null);
  };

  const handleLogout = () => {
    logout();
  };

  const handleSettingsSave = async (settings: UserSettings) => {
    if (settings.timezone !== undefined) setTimezone(settings.timezone);
    if (settings.use24Hour !== undefined) setUse24Hour(settings.use24Hour);
    if (settings.enableChatbot !== undefined) setEnableChatbot(settings.enableChatbot);

    setIsSavingSettings(true);
    try {
      const blacklistChanged = JSON.stringify(settings.blacklistEndpoints ?? []) !== JSON.stringify(blacklistEndpoints);

      if (api && blacklistChanged) {
        try {
          await api.api.updateChatbotConfigApiV1ChatbotConfigPut({ blacklist_endpoints: settings.blacklistEndpoints });
          await queryClient.invalidateQueries({ queryKey: CHATBOT_CONFIG_QUERY_KEY });
        } catch (err) {
          const message = err instanceof Error ? err.message : "Failed to update chatbot settings";
          enqueueSnackbar(message, { variant: "error" });
        }
      }

      const configUpdate: ApplicationConfigurationUpdateRequest = {
        ...(settings.traceRetentionDays !== undefined && { trace_retention_days: settings.traceRetentionDays }),
        ...(settings.defaultCurrency !== undefined && { default_currency: settings.defaultCurrency }),
      };
      const hasConfigUpdate = Object.keys(configUpdate).length > 0;

      if (hasConfigUpdate) {
        try {
          await updateConfiguration(configUpdate);
          if (settings.defaultCurrency !== undefined) {
            track("settings/cost_currency_changed", { currency: settings.defaultCurrency });
            await queryClient.invalidateQueries({ queryKey: DISPLAY_SETTINGS_QUERY_KEY });
          }
          enqueueSnackbar("Application configuration updated", { variant: "success" });
        } catch (err) {
          const message = err instanceof Error ? err.message : "Failed to update configuration";
          enqueueSnackbar(message, { variant: "error" });
        }
      }
    } finally {
      setIsSavingSettings(false);
    }

    setUserSettingsModalOpen(false);
  };

  return (
    <>
      <IconButton
        aria-label="settings"
        onClick={(e) => setMenuAnchorEl(e.currentTarget)}
        sx={(theme) => ({
          bgcolor: theme.palette.background.paper,
          border: 1,
          borderColor: theme.palette.divider,
          borderRadius: theme.radius.control,
          padding: "8px",
          width: "40px",
          height: "40px",
        })}
      >
        <Badge variant="dot" color="warning" invisible={!rateNeedsAttention} data-testid="settings-rate-warning">
          <SettingsIcon />
        </Badge>
      </IconButton>
      <Menu
        anchorEl={menuAnchorEl}
        open={isMenuOpen}
        onClose={handleMenuClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          onClick={() => {
            handleMenuClose();
            setUserSettingsModalOpen(true);
          }}
        >
          <ListItemIcon>
            <Badge variant="dot" color="warning" invisible={!rateNeedsAttention}>
              <SettingsIcon />
            </Badge>
          </ListItemIcon>
          <ListItemText>Settings</ListItemText>
        </MenuItem>
        {!isTenant && (
          <MenuItem
            onClick={() => {
              handleMenuClose();
              navigate("/settings/model-providers");
            }}
          >
            <ListItemIcon>
              <AppsOutlined />
            </ListItemIcon>
            <ListItemText>Model Providers</ListItemText>
          </MenuItem>
        )}
        {!isTenant && (
          <MenuItem
            onClick={() => {
              handleMenuClose();
              navigate("/settings/api-keys");
            }}
          >
            <ListItemIcon>
              <KeyOutlined />
            </ListItemIcon>
            <ListItemText>API Keys</ListItemText>
          </MenuItem>
        )}
        <Divider />
        <Box sx={{ px: 2, py: 1 }}>
          <ThemeToggle />
        </Box>
        <Divider />
        <MenuItem onClick={handleLogout}>
          <ListItemIcon>
            <LogoutOutlined />
          </ListItemIcon>
          <ListItemText>Logout</ListItemText>
        </MenuItem>
      </Menu>
      <UserSettingsModal
        open={userSettingsModalOpen}
        onClose={() => setUserSettingsModalOpen(false)}
        isTenant={isTenant}
        initialSettings={{
          timezone,
          use24Hour,
          enableChatbot,
          blacklistEndpoints,
        }}
        chatbotEnabled={serverChatbotEnabled}
        defaultModelLabel={defaultModelLabel}
        onOpenModelProviders={() => {
          setUserSettingsModalOpen(false);
          navigate("/settings/model-providers");
        }}
        availableEndpoints={availableEndpoints}
        traceRetentionEnabled={hasAppConfig}
        costCurrency={costCurrency}
        initialTraceRetentionDays={appConfig?.trace_retention_days}
        allowedTraceRetentionDays={appConfig?.allowed_trace_retention_days}
        isLoadingTraceRetention={isLoadingAppConfig}
        isSaving={isSavingSettings}
        onSave={handleSettingsSave}
      />
    </>
  );
};
