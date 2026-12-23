import CloseIcon from "@mui/icons-material/Close";
import { Box, Button, Chip, CircularProgress, IconButton, Stack, Typography } from "@mui/material";
import React, { useCallback } from "react";

import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { useDatasetVersionHistory } from "@/hooks/useDatasetVersionHistory";
import { DatasetVersionMetadataResponse } from "@/lib/api-client/api-client";
import { formatDateInTimezone } from "@/utils/formatters";

interface VersionDrawerProps {
  taskId: string;
  datasetId: string;
  datasetName: string;
  currentVersionNumber?: number;
  latestVersionNumber?: number;
  selectedVersionNumber: number | null;
  onVersionClick: (versionNumber: number) => void;
  onClose: () => void;
  onVersionSelect?: (versionNumber: number) => void;
  onVersionRestore?: (versionNumber: number) => void;
  isRestoring?: boolean;
}

export const VersionDrawer: React.FC<VersionDrawerProps> = ({
  datasetId,
  datasetName,
  currentVersionNumber,
  latestVersionNumber,
  selectedVersionNumber,
  onVersionClick,
  onClose,
  onVersionSelect,
  onVersionRestore,
  isRestoring = false,
}) => {
  const { versions, totalCount, isLoading, error } = useDatasetVersionHistory(datasetId);
  const { timezone, use24Hour } = useDisplaySettings();

  const handleVersionClick = useCallback(
    (version: DatasetVersionMetadataResponse) => {
      onVersionClick(version.version_number);
    },
    [onVersionClick]
  );

  const handleSwitchToVersion = useCallback(
    (versionNumber: number) => {
      if (onVersionSelect) {
        onVersionSelect(versionNumber);
      }
    },
    [onVersionSelect]
  );

  const handleRestoreVersion = useCallback(
    (versionNumber: number) => {
      onVersionRestore?.(versionNumber);
    },
    [onVersionRestore]
  );

  return (
    <Box
      sx={(theme) => ({
        flex: "0 0 400px",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        bgcolor: theme.palette.background.paper,
        borderLeft: 1,
        borderColor: theme.palette.divider,
        overflow: "hidden",
      })}
    >
      {/* Header - Fixed */}
      <Box
        sx={(theme) => ({
          p: 2,
          borderBottom: 1,
          borderColor: theme.palette.divider,
          flexShrink: 0,
        })}
      >
        <Stack
          direction="row"
          sx={{
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          <Box>
            <Typography variant="h6" sx={(theme) => ({ fontWeight: 600, mb: 0.5, color: theme.palette.text.primary })}>
              Version History
            </Typography>
            <Typography
              variant="caption"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
              })}
            >
              {datasetName}
            </Typography>
          </Box>
          <IconButton onClick={onClose} size="small">
            <CloseIcon />
          </IconButton>
        </Stack>
      </Box>

      {/* Content - Scrollable */}
      <Box sx={{ flex: 1, overflow: "auto", p: 2 }}>
        {isLoading && (
          <Box
            sx={{
              display: "flex",
              justifyContent: "center",
              alignItems: "center",
              py: 4,
            }}
          >
            <CircularProgress size={32} />
          </Box>
        )}

        {error && (
          <Box sx={{ py: 2 }}>
            <Typography variant="body2" color="error">
              {error.message || "Failed to load versions"}
            </Typography>
          </Box>
        )}

        {!isLoading && !error && versions.length === 0 && (
          <Box sx={{ py: 4, textAlign: "center" }}>
            <Typography
              variant="body2"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
              })}
            >
              No versions yet
            </Typography>
            <Typography
              variant="caption"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
                mt: 1,
              })}
            >
              Versions are created when you save changes
            </Typography>
          </Box>
        )}

        {!isLoading && !error && versions.length > 0 && (
          <Stack spacing={1.5}>
            {versions.map((version) => {
              const isSelected = selectedVersionNumber === version.version_number;
              const isViewing = currentVersionNumber === version.version_number;
              const isLatest = version.version_number === latestVersionNumber;

              return (
                <Box
                  key={version.version_number}
                  onClick={() => handleVersionClick(version)}
                  sx={(theme) => ({
                    p: 2,
                    border: 1,
                    borderColor: isSelected ? theme.palette.primary.main : theme.palette.divider,
                    borderRadius: theme.radius.control,
                    backgroundColor: isSelected ? theme.palette.action.selected : theme.palette.background.paper,
                    cursor: "pointer",
                    transition: "all 0.2s ease",
                    "&:hover": {
                      borderColor: theme.palette.primary.main,
                      backgroundColor: theme.palette.action.hover,
                    },
                  })}
                >
                  <Stack spacing={1.5}>
                    <Stack
                      direction="row"
                      sx={{
                        justifyContent: "space-between",
                        alignItems: "center",
                        flexWrap: "wrap",
                        gap: 0.5,
                      }}
                    >
                      <Typography
                        variant="subtitle2"
                        sx={(theme) => ({
                          fontWeight: 600,
                          color: isSelected ? theme.palette.primary.main : theme.palette.text.primary,
                        })}
                      >
                        Version {version.version_number}
                      </Typography>
                      <Box sx={{ display: "flex", gap: 0.5 }}>
                        {isLatest && <Chip label="Latest" size="small" color="primary" sx={{ height: 20, fontSize: "0.7rem" }} />}
                        {isViewing && <Chip label="Viewing" size="small" color="success" sx={{ height: 20, fontSize: "0.7rem" }} />}
                      </Box>
                    </Stack>

                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                      })}
                    >
                      {formatDateInTimezone(version.created_at, timezone, { hour12: !use24Hour })}
                    </Typography>

                    {isSelected && !isViewing && (
                      <Button
                        variant="contained"
                        size="small"
                        fullWidth
                        onClick={(e) => {
                          e.stopPropagation();
                          handleSwitchToVersion(version.version_number);
                        }}
                        sx={{ mt: 1 }}
                      >
                        View this version
                      </Button>
                    )}

                    {isSelected && !isLatest && (
                      <Button
                        variant="outlined"
                        size="small"
                        fullWidth
                        disabled={isRestoring}
                        startIcon={isRestoring ? <CircularProgress size={16} /> : undefined}
                        onClick={(e) => {
                          e.stopPropagation();
                          handleRestoreVersion(version.version_number);
                        }}
                      >
                        {isRestoring ? "Restoring..." : "Restore this version"}
                      </Button>
                    )}
                  </Stack>
                </Box>
              );
            })}
          </Stack>
        )}
      </Box>

      {!isLoading && !error && versions.length > 0 && (
        <Box
          sx={(theme) => ({
            p: 2,
            borderTop: 1,
            borderColor: theme.palette.divider,
            backgroundColor: theme.palette.action.hover,
            flexShrink: 0,
          })}
        >
          <Typography
            variant="caption"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            {totalCount} version{totalCount !== 1 ? "s" : ""} total
          </Typography>
        </Box>
      )}
    </Box>
  );
};
