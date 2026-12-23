import { CopyableChip } from "@arthur/shared-components";
import ArchiveOutlinedIcon from "@mui/icons-material/ArchiveOutlined";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CheckIcon from "@mui/icons-material/Check";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutlineOutlined";
import GeneratingTokensOutlinedIcon from "@mui/icons-material/GeneratingTokensOutlined";
import SettingsIcon from "@mui/icons-material/Settings";
import TrendingUpIcon from "@mui/icons-material/TrendingUp";
import UnarchiveOutlinedIcon from "@mui/icons-material/UnarchiveOutlined";
import { Box, Card, CardContent, Chip, CircularProgress, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import { keyframes } from "@mui/system";
import React, { useState } from "react";
import { useNavigate } from "react-router";

import { useDisplaySettings } from "@/contexts/DisplaySettingsContext";
import { useApi } from "@/hooks/useApi";
import { TaskResponse } from "@/lib/api";
import type { TraceOverviewResponse } from "@/lib/api-client/api-client";
import { formatDateInTimezone } from "@/utils/formatters";

interface TaskCardProps {
  task: TaskResponse;
  overview?: TraceOverviewResponse;
  // True most-recent activity, computed over an unbounded window. Overrides the
  // 7-day overview's last_active so a task active before the metrics window is
  // not mislabeled "Inactive". The tiles still reflect the 7-day overview.
  lastActiveOverride?: string | null;
  onArchiveToggle?: () => void;
}

export const TaskCard: React.FC<TaskCardProps> = React.memo(({ task, overview, lastActiveOverride, onArchiveToggle }) => {
  const navigate = useNavigate();
  const api = useApi();
  const { timezone, use24Hour } = useDisplaySettings();
  const [copiedTaskId, setCopiedTaskId] = useState<string | null>(null);
  const [isArchiving, setIsArchiving] = useState(false);

  const metrics = {
    traceCount: overview?.trace_count ?? 0,
    totalTokens: overview?.trace_token_count ?? 0,
    successRate: Math.round((overview?.continuous_eval_success_rate ?? 1) * 100),
    lastActive: lastActiveOverride ?? overview?.last_active ?? null,
  };

  const formatNumber = (num: number) => {
    if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`;
    if (num >= 1000) return `${(num / 1000).toFixed(1)}K`;
    return num.toString();
  };

  const formatLastActive = (lastActive: string | null) => {
    if (!lastActive) return "Inactive";

    const now = new Date();
    const lastActiveDate = new Date(lastActive);

    // Handle invalid dates
    if (isNaN(lastActiveDate.getTime())) return "Inactive";

    const diffMs = now.getTime() - lastActiveDate.getTime();

    // Handle future dates (clock skew)
    if (diffMs < 0) return "Just now";

    const diffMins = Math.floor(diffMs / 60000);
    const diffHours = Math.floor(diffMs / 3600000);
    const diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) return "Just now";
    if (diffMins < 60) return `${diffMins} min${diffMins === 1 ? "" : "s"} ago`;
    if (diffHours < 24) return `${diffHours} hour${diffHours === 1 ? "" : "s"} ago`;
    return `${diffDays} day${diffDays === 1 ? "" : "s"} ago`;
  };

  const handleArchiveToggle = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!api || isArchiving) return;

    try {
      setIsArchiving(true);
      if (task.is_archived) {
        await api.api.unarchiveTaskApiV2TasksTaskIdUnarchivePost(task.id);
      } else {
        await api.api.archiveTaskApiV2TasksTaskIdDelete(task.id);
      }
      onArchiveToggle?.();
    } catch (err) {
      console.error("Failed to toggle archive status:", err);
    } finally {
      setIsArchiving(false);
    }
  };

  const handleTaskClick = () => {
    if (task.is_archived) return;
    navigate(`/tasks/${task.id}/traces`);
  };

  const fadeIn = keyframes`
    from {
      opacity: 0;
      transform: translateY(-4px);
    }
    to {
      opacity: 1;
      transform: translateY(0);
    }
  `;

  return (
    <Tooltip title={task.is_archived ? "This task is archived. Unarchive it to view its traces." : ""} placement="top" arrow>
      <Box component="span">
        <Card
          onClick={handleTaskClick}
          sx={(theme) => ({
            cursor: task.is_archived ? "not-allowed" : "pointer",
            transition: "all 0.2s",
            border: "1px solid",
            borderColor: theme.palette.divider,
            opacity: task.is_archived ? 0.6 : 1,
            ...(!task.is_archived && {
              "&:hover": {
                borderColor: theme.palette.primary.main,
                boxShadow: 3,
                background: `linear-gradient(to bottom right, ${alpha(theme.palette.primary.main, 0.03)}, transparent)`,
                "& .view-traces-text": {
                  opacity: 1,
                },
              },
            }),
          })}
        >
          <CardContent sx={{ p: 2.5, height: "100%", display: "flex", flexDirection: "column" }}>
            <Stack spacing={2} sx={{ height: "100%" }}>
              {/* Header with badge */}
              <Box sx={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 1 }}>
                <Typography
                  variant="subtitle1"
                  sx={{
                    fontWeight: 600,
                    lineHeight: 1.3,
                    flex: 1,
                    minWidth: 0,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {task.name}
                </Typography>
                <Stack direction="row" spacing={0.5} sx={{ flexShrink: 0 }}>
                  {task.is_system_task && (
                    <Tooltip title="System Task - Managed by Arthur" arrow placement="top">
                      <Chip
                        icon={<SettingsIcon />}
                        size="small"
                        sx={(theme) => ({
                          height: 24,
                          bgcolor: theme.palette.mode === "dark" ? theme.palette.grey[800] : theme.palette.grey[100],
                          color: theme.palette.mode === "dark" ? theme.palette.grey[300] : theme.palette.grey[700],
                          "& .MuiChip-icon": {
                            fontSize: 16,
                            color: theme.palette.mode === "dark" ? theme.palette.grey[400] : theme.palette.grey[600],
                            ml: 0.5,
                          },
                          "& .MuiChip-label": {
                            px: 0.5,
                          },
                        })}
                      />
                    </Tooltip>
                  )}
                  {task.is_autocreated && (
                    <Tooltip title="Auto-created - Created automatically by Arthur" arrow placement="top">
                      <Chip
                        icon={<AutoAwesomeIcon />}
                        size="small"
                        sx={(theme) => ({
                          height: 24,
                          bgcolor: theme.palette.primary[50],
                          color: theme.palette.mode === "dark" ? theme.palette.primary.light : theme.palette.primary.dark,
                          "& .MuiChip-icon": {
                            fontSize: 16,
                            color: theme.palette.primary.main,
                            ml: 0.5,
                          },
                          "& .MuiChip-label": {
                            px: 0.5,
                          },
                        })}
                      />
                    </Tooltip>
                  )}
                </Stack>
              </Box>

              {/* Metrics */}
              <Box
                sx={(theme) => ({
                  display: "flex",
                  bgcolor: theme.palette.mode === "dark" ? theme.palette.grey[900] : theme.palette.grey[50],
                  borderRadius: theme.radius.control,
                  border: 1,
                  borderColor: theme.palette.divider,
                  overflow: "hidden",
                })}
              >
                <Tooltip title="Total traces recorded in the last 7 days" arrow placement="top">
                  <Box sx={(theme) => ({ flex: 1, p: 1.5, textAlign: "center", borderRight: 1, borderColor: theme.palette.divider })}>
                    <TrendingUpIcon sx={(theme) => ({ fontSize: 20, color: theme.palette.primary.main, mb: 0.5 })} />
                    <Typography variant="h6" sx={{ fontWeight: 600 }}>
                      {formatNumber(metrics.traceCount)}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        mt: 0.5,
                      })}
                    >
                      Traces
                    </Typography>
                  </Box>
                </Tooltip>
                <Tooltip title="Total tokens consumed in the last 7 days" arrow placement="top">
                  <Box sx={(theme) => ({ flex: 1, p: 1.5, textAlign: "center", borderRight: 1, borderColor: theme.palette.divider })}>
                    <GeneratingTokensOutlinedIcon sx={(theme) => ({ fontSize: 20, color: theme.palette.secondary.main, mb: 0.5 })} />
                    <Typography variant="h6" sx={{ fontWeight: 600 }}>
                      {formatNumber(metrics.totalTokens)}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        mt: 0.5,
                      })}
                    >
                      Tokens
                    </Typography>
                  </Box>
                </Tooltip>
                <Tooltip
                  title={
                    metrics.successRate <= 50
                      ? "Warning: Low continuous-eval pass rate in the last 7 days. This task needs attention."
                      : "Continuous-eval pass rate over the last 7 days"
                  }
                  arrow
                  placement="top"
                >
                  <Box
                    sx={(theme) => ({
                      flex: 1,
                      p: 1.5,
                      textAlign: "center",
                      bgcolor:
                        metrics.successRate <= 50
                          ? theme.palette.mode === "dark"
                            ? alpha(theme.palette.error.main, 0.1)
                            : theme.palette.error[50]
                          : "transparent",
                    })}
                  >
                    {metrics.successRate <= 50 ? (
                      <ErrorOutlineIcon sx={(theme) => ({ fontSize: 20, color: theme.palette.error.main, mb: 0.5 })} />
                    ) : (
                      <CheckCircleIcon sx={(theme) => ({ fontSize: 20, color: theme.palette.success.main, mb: 0.5 })} />
                    )}
                    <Typography
                      variant="h6"
                      sx={(theme) => ({
                        fontWeight: 600,
                        color: metrics.successRate <= 50 ? theme.palette.error.main : theme.palette.text.primary,
                      })}
                    >
                      {metrics.successRate}%
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        mt: 0.5,
                        color: metrics.successRate <= 50 ? theme.palette.error.main : theme.palette.text.secondary,
                      })}
                    >
                      Success
                    </Typography>
                  </Box>
                </Tooltip>
              </Box>

              {/* Metadata */}
              <Stack direction="row" spacing={4}>
                <Box>
                  <Typography
                    variant="caption"
                    sx={(theme) => ({
                      color: theme.palette.text.disabled,
                    })}
                  >
                    Last active
                  </Typography>
                  <Typography
                    variant="caption"
                    sx={(theme) => ({
                      display: "block",
                      fontWeight: 500,
                      color: metrics.lastActive ? theme.palette.text.primary : theme.palette.text.disabled,
                    })}
                  >
                    {formatLastActive(metrics.lastActive)}
                  </Typography>
                </Box>
                <Box>
                  <Typography
                    variant="caption"
                    sx={(theme) => ({
                      color: theme.palette.text.disabled,
                    })}
                  >
                    Created
                  </Typography>
                  <Typography variant="caption" sx={(theme) => ({ display: "block", fontWeight: 500, color: theme.palette.text.primary })}>
                    {formatDateInTimezone(task.created_at, timezone, { hour12: !use24Hour })}
                  </Typography>
                </Box>
              </Stack>

              {/* Footer */}
              <Box
                sx={(theme) => ({
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  pt: 1.5,
                  borderTop: 1,
                  borderColor: theme.palette.divider,
                  mt: "auto",
                })}
              >
                <Typography
                  className="view-traces-text"
                  variant="body2"
                  color="primary"
                  sx={{
                    fontWeight: 500,
                    opacity: task.is_archived ? 0 : undefined,
                    transition: "opacity 0.15s",
                  }}
                >
                  {task.is_archived ? "" : "View traces →"}
                </Typography>
                <Stack
                  direction="row"
                  spacing={0.5}
                  sx={{
                    alignItems: "center",
                  }}
                >
                  <Box sx={{ position: "relative" }}>
                    {copiedTaskId === task.id ? (
                      <Box
                        sx={(theme) => ({
                          bgcolor: theme.palette.success[50],
                          border: 1,
                          borderColor: theme.palette.success.light,
                          borderRadius: theme.radius.control,
                          px: 1.5,
                          py: 0.5,
                          display: "flex",
                          alignItems: "center",
                          gap: 0.75,
                          animation: `${fadeIn} 0.2s ease-in`,
                        })}
                      >
                        <CheckIcon sx={(theme) => ({ fontSize: 14, color: theme.palette.success.main })} />
                        <Typography variant="caption" sx={(theme) => ({ color: theme.palette.success.dark, fontWeight: 500 })}>
                          Copied!
                        </Typography>
                      </Box>
                    ) : (
                      <CopyableChip
                        label={task.id}
                        size="small"
                        onCopy={() => {
                          setCopiedTaskId(task.id);
                          setTimeout(() => setCopiedTaskId(null), 2000);
                        }}
                        sx={(theme) => ({
                          maxWidth: "140px",
                          height: "24px",
                          fontSize: "0.6875rem",
                          bgcolor: theme.palette.mode === "dark" ? theme.palette.grey[800] : theme.palette.grey[50],
                          "& .MuiChip-label": {
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                            px: 1,
                          },
                          "& .MuiChip-icon": {
                            fontSize: "0.875rem",
                            ml: 0.5,
                          },
                        })}
                      />
                    )}
                  </Box>
                  {!task.is_system_task && (
                    <Tooltip title={task.is_archived ? "Unarchive task" : "Archive task"} arrow placement="top">
                      <IconButton
                        size="small"
                        onClick={handleArchiveToggle}
                        disabled={isArchiving}
                        sx={(theme) => ({
                          color: theme.palette.text.disabled,
                          "&:hover": { color: task.is_archived ? theme.palette.success.main : theme.palette.error.main },
                        })}
                      >
                        {isArchiving ? (
                          <CircularProgress size={16} />
                        ) : task.is_archived ? (
                          <UnarchiveOutlinedIcon sx={{ fontSize: 18 }} />
                        ) : (
                          <ArchiveOutlinedIcon sx={{ fontSize: 18 }} />
                        )}
                      </IconButton>
                    </Tooltip>
                  )}
                </Stack>
              </Box>
            </Stack>
          </CardContent>
        </Card>
      </Box>
    </Tooltip>
  );
});

TaskCard.displayName = "TaskCard";
