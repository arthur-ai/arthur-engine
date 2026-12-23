import { Edit, Delete, Warning, SmartToy } from "@mui/icons-material";
import {
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
  Alert,
  Stack,
} from "@mui/material";
import type { Theme } from "@mui/material/styles";
import { isAxiosError } from "axios";
import { useSnackbar } from "notistack";
import React, { useState } from "react";

import { DefaultModelCard } from "./components/default-model-card";
import { EditForm } from "./components/edit-form";
import { useDefaultModelProvider } from "./hooks/useDefaultModelProvider";
import { useProviders } from "./hooks/useProviders";
import { useRemoveProvider } from "./hooks/useRemoveProvider";
import { useSaveModelWhitelist } from "./hooks/useSaveModelWhitelist";
import { useSaveProvider } from "./hooks/useSaveProvider";

import { getContentHeight } from "@/constants/layout";
import { ModelProviderResponse, PutModelProviderCredentials } from "@/lib/api-client/api-client";

export const ModelProviders: React.FC = () => {
  const { enqueueSnackbar } = useSnackbar();
  const { data: providers, isLoading, error } = useProviders();
  const { data: defaultModel } = useDefaultModelProvider();
  const enabledProviders = providers?.filter((p) => p.enabled).map((p) => p.provider) ?? [];
  const [deleteModal, setDeleteModal] = useState<{
    isOpen: boolean;
    provider: ModelProviderResponse | null;
  }>({ isOpen: false, provider: null });

  const [editModal, setEditModal] = useState<{
    isOpen: boolean;
    provider: ModelProviderResponse | null;
  }>({ isOpen: false, provider: null });

  const [whitelist, setWhitelist] = useState<string[] | null>(null);
  const [whitelistDirty, setWhitelistDirty] = useState(false);

  const saveWhitelistMutation = useSaveModelWhitelist();

  const saveProviderMutation = useSaveProvider();

  const deleteProviderMutation = useRemoveProvider({
    onSuccess: async () => {
      setDeleteModal({ isOpen: false, provider: null });
    },
  });

  const handleDeleteClick = (provider: ModelProviderResponse) => {
    setDeleteModal({ isOpen: true, provider });
  };

  const handleDeleteConfirm = async () => {
    if (!deleteModal.provider) return;

    deleteProviderMutation.mutate(deleteModal.provider.provider);
  };

  const handleDeleteCancel = () => {
    setDeleteModal({ isOpen: false, provider: null });
  };

  const handleEditClick = (provider: ModelProviderResponse) => {
    setWhitelist(null);

    setWhitelistDirty(false);
    setEditModal({ isOpen: true, provider });
  };

  const handleWhitelistChange = (models: string[] | null) => {
    setWhitelist(models);
    setWhitelistDirty(true);
  };

  const handleEditSave = async (data: PutModelProviderCredentials) => {
    if (!editModal.provider) return;

    try {
      await saveProviderMutation.mutateAsync({ provider: editModal.provider, data });
    } catch (err) {
      const detail = isAxiosError(err) ? err.response?.data?.detail : undefined;
      enqueueSnackbar(detail || "Failed to save credentials", { variant: "error" });
      return;
    }

    if (whitelistDirty) {
      try {
        await saveWhitelistMutation.mutateAsync({
          provider: editModal.provider.provider,
          models: whitelist,
        });
      } catch (err) {
        const detail = isAxiosError(err) ? err.response?.data?.detail : undefined;
        enqueueSnackbar(detail || "Credentials saved, but updating visible models failed", { variant: "error" });
        return;
      }
    }

    setEditModal({ isOpen: false, provider: null });
  };

  const handleEditCancel = () => {
    setEditModal({ isOpen: false, provider: null });
  };

  if (isLoading) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: 256,
        }}
      >
        <CircularProgress />
      </Box>
    );
  }

  const isDeleting = deleteProviderMutation.isPending;

  if (error) {
    return (
      <Alert severity="error" sx={{ m: 2 }}>
        <Typography variant="h6">Error loading model providers</Typography>
        <Typography>{error.message}</Typography>
      </Alert>
    );
  }

  return (
    <>
      <Stack sx={{ height: getContentHeight() }}>
        <Box
          sx={(theme) => ({
            px: 3,
            pt: 3,
            pb: 2,
            borderBottom: 1,
            borderColor: theme.palette.divider,
            backgroundColor: theme.palette.background.paper,
          })}
        >
          <Typography
            variant="h5"
            sx={(theme) => ({
              color: theme.palette.text.primary,
              fontWeight: 600,
            })}
          >
            Model Providers
          </Typography>
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              mt: 0.5,
            })}
          >
            Manage and configure model providers to use LLM features
          </Typography>
        </Box>

        <Box sx={{ p: 3, display: "flex", flexDirection: "column", gap: 3 }}>
          <DefaultModelCard enabledProviders={enabledProviders} getProviderDisplayName={getProviderDisplayName} />
          <Card variant="outlined">
            <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
              <TableContainer sx={{ maxHeight: "calc(100vh - 300px)", overflow: "auto" }}>
                <Table stickyHeader size="small" sx={{ width: "100%" }}>
                  <TableHead>
                    <TableRow>
                      <TableCell
                        sx={{
                          fontWeight: "bold",
                          width: "33.33%",
                        }}
                      >
                        Provider
                      </TableCell>
                      <TableCell
                        sx={{
                          fontWeight: "bold",
                          width: "33.33%",
                        }}
                        align="center"
                      >
                        Status
                      </TableCell>
                      <TableCell
                        sx={{
                          fontWeight: "bold",
                          width: "33.33%",
                        }}
                        align="right"
                      >
                        Actions
                      </TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {providers?.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={3} align="center">
                          <Typography
                            variant="body2"
                            sx={(theme) => ({
                              color: theme.palette.text.secondary,
                            })}
                          >
                            No model providers found
                          </Typography>
                        </TableCell>
                      </TableRow>
                    ) : (
                      providers?.map((provider) => (
                        <TableRow key={provider.provider} hover>
                          <TableCell>
                            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                              {getProviderIcon(provider.provider)}
                              <Typography
                                variant="body2"
                                sx={{
                                  fontWeight: "medium",
                                }}
                              >
                                {getProviderDisplayName(provider.provider)}
                              </Typography>
                              {defaultModel?.provider === provider.provider && (
                                <Chip label="Default" size="small" color="primary" variant="outlined" />
                              )}
                            </Box>
                          </TableCell>
                          <TableCell align="center">{getStatusBadge(provider.enabled)}</TableCell>
                          <TableCell align="right">
                            <Box
                              sx={{
                                display: "flex",
                                gap: 1,
                                justifyContent: "flex-end",
                              }}
                            >
                              <IconButton size="small" color="primary" onClick={() => handleEditClick(provider)} title="Configure provider">
                                <Edit />
                              </IconButton>
                              <IconButton
                                size="small"
                                color="error"
                                onClick={() => handleDeleteClick(provider)}
                                disabled={!provider.enabled || defaultModel?.provider === provider.provider}
                                title={
                                  defaultModel?.provider === provider.provider
                                    ? "Delete provider (disabled - it is the default model provider)"
                                    : provider.enabled
                                      ? "Delete provider"
                                      : "Delete provider (disabled - provider not enabled)"
                                }
                              >
                                <Delete />
                              </IconButton>
                            </Box>
                          </TableCell>
                        </TableRow>
                      ))
                    )}
                  </TableBody>
                </Table>
              </TableContainer>
            </CardContent>
          </Card>
        </Box>
      </Stack>
      {/* Delete Confirmation Modal */}
      <Dialog open={deleteModal.isOpen} onClose={handleDeleteCancel} maxWidth="sm" fullWidth>
        <DialogTitle sx={{ textAlign: "center", pb: 1 }}>
          <Box
            sx={{
              display: "flex",
              justifyContent: "center",
              mb: 2,
            }}
          >
            <Box
              sx={(theme) => ({
                width: 48,
                height: 48,
                borderRadius: "50%",
                bgcolor: theme.palette.error.light,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              })}
            >
              <Warning sx={(theme) => ({ color: theme.palette.error.main, fontSize: 24 })} />
            </Box>
          </Box>
          Delete Model Provider
        </DialogTitle>
        <DialogContent sx={{ textAlign: "center" }}>
          <Typography variant="body1" sx={{ mb: 2 }}>
            Are you sure you want to delete{" "}
            <Typography
              component="span"
              sx={{
                fontWeight: "bold",
              }}
            >
              {getProviderDisplayName(deleteModal.provider?.provider || "")}
            </Typography>
            ?
          </Typography>
          <Alert severity="warning" sx={{ mt: 2 }}>
            <Typography variant="body2">Any agents or evals currently using this provider will no longer work.</Typography>
          </Alert>
        </DialogContent>
        <DialogActions sx={{ p: 3 }}>
          <Button onClick={handleDeleteCancel} disabled={isDeleting} variant="outlined">
            Cancel
          </Button>
          <Button
            onClick={handleDeleteConfirm}
            disabled={isDeleting}
            color="error"
            variant="contained"
            startIcon={isDeleting ? <CircularProgress size={16} /> : null}
          >
            {isDeleting ? "Deleting..." : "Delete"}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Edit/Configure Modal */}
      <Dialog open={editModal.isOpen} onClose={handleEditCancel} maxWidth="sm" fullWidth>
        <DialogTitle sx={{ textAlign: "center", pb: 1 }}>
          <Box
            sx={{
              display: "flex",
              justifyContent: "center",
              mb: 2,
            }}
          >
            <Box
              sx={(theme) => ({
                width: 48,
                height: 48,
                borderRadius: "50%",
                bgcolor: theme.palette.primary.light,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              })}
            >
              <Edit sx={(theme) => ({ color: theme.palette.primary.main, fontSize: 24 })} />
            </Box>
          </Box>
          Configure {getProviderDisplayName(editModal.provider?.provider || "")}
        </DialogTitle>
        {editModal.provider?.provider && (
          <EditForm
            provider={editModal.provider.provider}
            providerDisplayName={getProviderDisplayName(editModal.provider.provider)}
            providerEnabled={editModal.provider.enabled}
            whitelist={whitelist}
            whitelistDirty={whitelistDirty}
            onWhitelistChange={handleWhitelistChange}
            onSubmit={handleEditSave}
            onClose={handleEditCancel}
          />
        )}
      </Dialog>
    </>
  );
};

const getProviderDisplayName = (provider: string): string => {
  const displayNames: Record<string, string> = {
    anthropic: "Anthropic",
    openai: "OpenAI",
    gemini: "Google Gemini",
    vertex_ai: "Vertex AI",
    bedrock: "Amazon Bedrock",
    hosted_vllm: "vLLM",
  };
  return displayNames[provider] || provider.charAt(0).toUpperCase() + provider.slice(1);
};

const darkModeInvertSx = (theme: Theme) => ({
  width: 20,
  height: 20,
  filter: theme.palette.mode === "dark" ? "invert(1)" : "none",
});

const getProviderIcon = (provider: string) => {
  const iconMap: Record<string, React.ReactElement> = {
    anthropic: <Box component="img" src="/logos/model_providers/anthropic-logo.svg" alt="Anthropic" sx={darkModeInvertSx} />,
    openai: <Box component="img" src="/logos/model_providers/openai-logo.svg" alt="OpenAI" sx={darkModeInvertSx} />,
    gemini: <img src="/logos/model_providers/gemini-logo.svg" alt="Google Gemini" style={{ width: 20, height: 20 }} />,
    vertex_ai: <img src="/logos/model_providers/vertex-logo.svg" alt="Google Vertex AI" style={{ width: 20, height: 20 }} />,
    bedrock: <img src="/logos/model_providers/bedrock-logo.svg" alt="Amazon Bedrock" style={{ width: 20, height: 20 }} />,
    hosted_vllm: <img src="/logos/model_providers/vllm-logo.svg" alt="vLLM" style={{ width: 20, height: 20 }} />,
    azure: <img src="/logos/model_providers/azure-logo.svg" alt="Azure" style={{ width: 20, height: 20 }} />,
  };
  return iconMap[provider] || <SmartToy sx={(theme) => ({ color: theme.palette.primary.main })} />;
};

const getStatusBadge = (enabled: boolean) => {
  if (enabled) {
    return (
      <Chip
        label="Enabled"
        size="small"
        variant="filled"
        sx={(theme) => ({
          backgroundColor: theme.palette.primary.main,
          color: theme.palette.primary.contrastText,
          "& .MuiChip-label": { fontWeight: "medium" },
        })}
      />
    );
  } else {
    return (
      <Chip
        label="Disabled"
        size="small"
        variant="outlined"
        sx={(theme) => ({
          borderColor: theme.palette.grey[400],
          color: theme.palette.grey[600],
          "& .MuiChip-label": { fontWeight: "medium" },
        })}
      />
    );
  }
};
