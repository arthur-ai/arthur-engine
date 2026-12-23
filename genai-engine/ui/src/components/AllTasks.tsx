import { SearchBar } from "@arthur/shared-components";
import AddIcon from "@mui/icons-material/Add";
import CloseIcon from "@mui/icons-material/Close";
import InventoryIcon from "@mui/icons-material/Inventory";
import ShowChartIcon from "@mui/icons-material/ShowChart";
import VisibilityIcon from "@mui/icons-material/Visibility";
import VisibilityOffIcon from "@mui/icons-material/VisibilityOff";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  MenuItem,
  Select,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import React, { useState, useEffect, useMemo, useCallback, useRef } from "react";
import { useNavigate } from "react-router";

import { ArthurLogo } from "./common/ArthurLogo";
import { CreateTaskForm } from "./CreateTaskForm";
import { TaskCard } from "./TaskCard";

import { SettingsMenuButton } from "@/components/settings/SettingsMenuButton";
import { useAuth } from "@/contexts/AuthContext";
import { useTasksOverview } from "@/hooks/tasks/useTasksOverview";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useActiveTasksQuery, useArchivedTasksQuery } from "@/hooks/useTasksList";
import type { PaginationSortMethod, TaskSortField } from "@/lib/api-client/api-client";
import { queryKeys } from "@/lib/queryKeys";
import { type InactiveDays, useTaskListStore } from "@/stores/task-list.store";

export const AllTasks: React.FC = () => {
  const navigate = useNavigate();
  const { isTenant } = useAuth();
  const queryClient = useQueryClient();
  const [archivedDialogOpen, setArchivedDialogOpen] = useState(false);
  const [showCreateForm, setShowCreateForm] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const debouncedSearchQuery = useDebouncedValue(searchQuery, 300);
  const { hideSystemTasks, inactiveDays, setHideSystemTasks, setInactiveDays } = useTaskListStore();

  const sortField: TaskSortField = "created_at";
  const sortDirection: PaginationSortMethod = "desc";

  const lastActiveStartTime = useMemo(() => {
    if (typeof inactiveDays === "number" && inactiveDays > 0) {
      return new Date(Date.now() - inactiveDays * 24 * 60 * 60 * 1000).toISOString();
    }
    return undefined;
  }, [inactiveDays]);

  const { tasks, totalCount, isLoading, isError, isFetchingNextPage, hasNextPage, fetchNextPage } = useActiveTasksQuery({
    search: debouncedSearchQuery,
    sortField,
    sort: sortDirection,
    lastActiveStartTime,
  });

  const {
    tasks: archivedTasks,
    totalCount: archivedTotalCount,
    isLoading: isLoadingArchived,
    isError: archivedIsError,
    isFetchingNextPage: archivedIsFetchingNextPage,
    hasNextPage: archivedHasNextPage,
    fetchNextPage: archivedFetchNextPage,
  } = useArchivedTasksQuery({ enabled: archivedDialogOpen, sortField, sort: sortDirection });

  const sentinelRef = useRef<HTMLDivElement>(null);
  const archivedSentinelRef = useRef<HTMLDivElement>(null);
  const archivedScrollRef = useRef<HTMLDivElement>(null);
  const isSearching = debouncedSearchQuery.trim().length > 0;

  const filteredTasks = useMemo(() => {
    if (!hideSystemTasks) return tasks;
    return tasks.filter((t) => !t.is_system_task);
  }, [tasks, hideSystemTasks]);

  const filteredArchivedTasks = useMemo(() => {
    if (!hideSystemTasks) return archivedTasks;
    return archivedTasks.filter((t) => !t.is_system_task);
  }, [archivedTasks, hideSystemTasks]);

  const visibleTaskIds = useMemo(() => [...filteredTasks, ...filteredArchivedTasks].map((t) => t.id), [filteredTasks, filteredArchivedTasks]);
  // 7-day window powers the metric tiles (traces/tokens/success). A second
  // unbounded call supplies the true "Last active" so a task active before the
  // 7-day window (e.g. matched by "Active in last 30 days") isn't mislabeled
  // "Inactive" on its card.
  const { data: overviewByTask = {} } = useTasksOverview(visibleTaskIds);
  const { data: lastActiveByTask = {} } = useTasksOverview(visibleTaskIds, { sinceCreated: true });

  const invalidateTaskQueries = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: queryKeys.tasks.all() });
  }, [queryClient]);

  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel) return;

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && hasNextPage && !isFetchingNextPage && !isLoading && !isError) {
          fetchNextPage();
        }
      },
      { threshold: 0.1 }
    );

    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasNextPage, isFetchingNextPage, isLoading, isError, fetchNextPage]);

  useEffect(() => {
    if (!archivedDialogOpen) return;
    const sentinel = archivedSentinelRef.current;
    const root = archivedScrollRef.current;
    if (!sentinel || !root) return;

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && archivedHasNextPage && !archivedIsFetchingNextPage && !isLoadingArchived && !archivedIsError) {
          archivedFetchNextPage();
        }
      },
      { root, threshold: 0.1 }
    );

    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [archivedDialogOpen, archivedHasNextPage, archivedIsFetchingNextPage, isLoadingArchived, archivedIsError, archivedFetchNextPage]);

  const handleTaskCreated = (taskId: string) => {
    invalidateTaskQueries();
    navigate(`/tasks/${taskId}/overview`);
  };

  const filterToolbar = (
    <Stack
      direction="row"
      spacing={1.5}
      sx={{
        alignItems: "center",
      }}
    >
      <Stack
        direction="row"
        spacing={0.5}
        sx={{
          alignItems: "center",
        }}
      >
        <FormControl size="small" variant="standard">
          <Select
            value={inactiveDays}
            onChange={(e) => setInactiveDays(e.target.value as InactiveDays)}
            disableUnderline
            sx={(theme) => ({ fontSize: "0.875rem", color: theme.palette.text.secondary })}
          >
            <MenuItem value={0}>All time</MenuItem>
            <MenuItem value={7}>Active in last 7 days</MenuItem>
            <MenuItem value={14}>Active in last 14 days</MenuItem>
            <MenuItem value={30}>Active in last 30 days</MenuItem>
          </Select>
        </FormControl>
      </Stack>

      <Tooltip title={hideSystemTasks ? "Show system tasks" : "Hide system tasks"}>
        <Stack
          direction="row"
          spacing={0.5}
          onClick={() => setHideSystemTasks(!hideSystemTasks)}
          sx={{
            alignItems: "center",
            cursor: "pointer",
            "&:hover": { opacity: 0.7 },
          }}
        >
          {hideSystemTasks ? (
            <VisibilityOffIcon sx={(theme) => ({ fontSize: 16, color: theme.palette.text.disabled })} />
          ) : (
            <VisibilityIcon sx={(theme) => ({ fontSize: 16, color: theme.palette.text.disabled })} />
          )}
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            {hideSystemTasks ? "System tasks hidden" : "System tasks visible"}
          </Typography>
        </Stack>
      </Tooltip>
    </Stack>
  );

  const isDefaultRange = inactiveDays === 0;
  const isFilterApplied = isSearching || !isDefaultRange;
  const hasNoResults = !isLoading && tasks.length === 0;

  return (
    <>
      <Box className="min-h-screen" sx={(theme) => ({ backgroundColor: theme.palette.background.default })}>
        {/* Header */}
        <Box component="header" sx={(theme) => ({ backgroundColor: theme.palette.background.paper, boxShadow: theme.shadow.subtle })}>
          <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
            <div className="flex justify-between items-center py-3">
              <div className="flex flex-col items-start">
                <ArthurLogo className="size-6" />
              </div>
              <Box sx={{ display: "flex", alignItems: "center", gap: 2 }}>
                <SettingsMenuButton />
              </Box>
            </div>
          </div>
        </Box>

        {/* Main Content */}
        <main className="max-w-7xl mx-auto py-3 sm:px-6 lg:px-8">
          <div className="px-4 py-3 sm:px-0">
            {isLoading ? (
              <Box sx={{ display: "flex", justifyContent: "center", alignItems: "center", height: 256 }}>
                <CircularProgress />
              </Box>
            ) : isError ? (
              <Alert severity="error">Failed to load tasks. Please check your authentication.</Alert>
            ) : hasNoResults && !isFilterApplied ? (
              <Box sx={{ textAlign: "center", py: 6 }}>
                <Typography
                  variant="h6"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                  })}
                >
                  No tasks found
                </Typography>
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.disabled,
                    mb: 4,
                  })}
                >
                  Get started by creating your first agent task.
                </Typography>
                <CreateTaskForm embedded={true} onTaskCreated={handleTaskCreated} onCancel={() => {}} />
              </Box>
            ) : (
              <>
                {/* Title + CTA */}
                <Box sx={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", mb: 2 }}>
                  <Box>
                    <Typography variant="h6">Tasks ({totalCount})</Typography>
                    <Typography variant="body2" sx={(theme) => ({ color: theme.palette.text.secondary, mt: 0.5 })}>
                      {filteredTasks.length < tasks.length
                        ? `Showing ${filteredTasks.length} of ${tasks.length} loaded`
                        : "Click on any task to open the toolkit"}
                    </Typography>
                  </Box>
                  {!isTenant && (
                    <Button variant="contained" onClick={() => setShowCreateForm(true)} startIcon={<AddIcon />}>
                      Task
                    </Button>
                  )}
                </Box>

                {/* Search */}
                <Box sx={{ mb: 2, maxWidth: 400 }}>
                  <SearchBar value={searchQuery} onChange={setSearchQuery} onClear={() => setSearchQuery("")} placeholder="Search tasks by name..." />
                </Box>

                {/* Filter toolbar */}
                <Box sx={{ display: "flex", alignItems: "center", justifyContent: "space-between", mb: 3 }}>
                  {filterToolbar}
                  <Stack
                    direction="row"
                    spacing={1.5}
                    sx={{
                      alignItems: "center",
                    }}
                  >
                    <Stack
                      direction="row"
                      spacing={0.5}
                      sx={{
                        alignItems: "center",
                      }}
                    >
                      <ShowChartIcon sx={(theme) => ({ fontSize: 16, color: theme.palette.text.disabled })} />
                      <Typography
                        variant="body2"
                        sx={(theme) => ({
                          color: theme.palette.text.secondary,
                        })}
                      >
                        Metrics from last 7 days
                      </Typography>
                    </Stack>
                    <Tooltip title="View archived tasks">
                      <IconButton size="small" onClick={() => setArchivedDialogOpen(true)} sx={(theme) => ({ color: theme.palette.text.disabled })}>
                        <InventoryIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </Tooltip>
                  </Stack>
                </Box>

                {/* Active task grid */}
                {hasNoResults && isSearching ? (
                  <Box sx={{ textAlign: "center", py: 6 }}>
                    <Typography
                      variant="h6"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                      })}
                    >
                      No tasks match &quot;{debouncedSearchQuery}&quot;
                    </Typography>
                    <Typography
                      variant="body2"
                      sx={(theme) => ({
                        color: theme.palette.text.disabled,
                      })}
                    >
                      Try a different search term.
                    </Typography>
                  </Box>
                ) : filteredTasks.length === 0 ? (
                  <Box sx={{ textAlign: "center", py: 6 }}>
                    <Typography
                      variant="h6"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                      })}
                    >
                      {inactiveDays === 0
                        ? "No tasks found"
                        : inactiveDays === "archived"
                          ? "No archived tasks found"
                          : `No tasks active in the last ${inactiveDays} days`}
                    </Typography>
                    {inactiveDays !== 0 && inactiveDays !== "archived" && (
                      <Typography
                        variant="body2"
                        sx={(theme) => ({
                          color: theme.palette.text.disabled,
                        })}
                      >
                        Try expanding the time range or selecting &quot;All time&quot;.
                      </Typography>
                    )}
                  </Box>
                ) : (
                  <Box
                    sx={{
                      display: "grid",
                      gap: 2,
                      gridTemplateColumns: { xs: "minmax(0, 1fr)", sm: "repeat(2, minmax(0, 1fr))", lg: "repeat(3, minmax(0, 1fr))" },
                    }}
                  >
                    {filteredTasks.map((task) => (
                      <TaskCard
                        key={task.id}
                        task={task}
                        overview={overviewByTask[task.id]}
                        lastActiveOverride={lastActiveByTask[task.id]?.last_active ?? null}
                        onArchiveToggle={invalidateTaskQueries}
                      />
                    ))}
                  </Box>
                )}

                {/* Infinite scroll sentinel */}
                <Box ref={sentinelRef} sx={{ height: 1 }} />

                {/* Load-more feedback */}
                {isFetchingNextPage && (
                  <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
                    <CircularProgress size={24} />
                  </Box>
                )}
                {!hasNextPage && tasks.length > 0 && (
                  <Box sx={{ textAlign: "center", py: 2 }}>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.disabled,
                      })}
                    >
                      All {totalCount} tasks loaded
                    </Typography>
                  </Box>
                )}
              </>
            )}
          </div>
        </main>

        {/* Archived Tasks Dialog */}
        <Dialog open={archivedDialogOpen} onClose={() => setArchivedDialogOpen(false)} maxWidth="lg" fullWidth>
          <DialogTitle sx={{ pb: 1 }}>
            <Stack
              direction="row"
              sx={{
                justifyContent: "space-between",
                alignItems: "flex-start",
              }}
            >
              <Box>
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{
                    alignItems: "center",
                  }}
                >
                  <InventoryIcon sx={(theme) => ({ fontSize: 20, color: theme.palette.text.secondary })} />
                  <Typography variant="h6">Archived Tasks</Typography>
                  {!isLoadingArchived && archivedTasks.length > 0 && (
                    <Chip
                      label={
                        filteredArchivedTasks.length === archivedTotalCount
                          ? archivedTotalCount
                          : `${filteredArchivedTasks.length} of ${archivedTotalCount}`
                      }
                      size="small"
                      variant="outlined"
                    />
                  )}
                </Stack>
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                    mt: 0.5,
                  })}
                >
                  Unarchive a task to restore it to your active list
                </Typography>
              </Box>
              <IconButton onClick={() => setArchivedDialogOpen(false)} size="small" sx={{ mt: -0.5 }}>
                <CloseIcon />
              </IconButton>
            </Stack>
          </DialogTitle>
          <DialogContent dividers ref={archivedScrollRef}>
            {isLoadingArchived ? (
              <Box sx={{ display: "flex", justifyContent: "center", alignItems: "center", height: 200 }}>
                <CircularProgress />
              </Box>
            ) : archivedIsError ? (
              <Alert severity="error">Failed to load archived tasks. Please check your authentication.</Alert>
            ) : filteredArchivedTasks.length === 0 ? (
              <Box sx={{ textAlign: "center", py: 6 }}>
                <InventoryIcon sx={(theme) => ({ fontSize: 40, color: theme.palette.text.disabled, mb: 1 })} />
                <Typography
                  variant="h6"
                  sx={(theme) => ({
                    color: theme.palette.text.secondary,
                  })}
                >
                  No archived tasks
                </Typography>
                <Typography
                  variant="body2"
                  sx={(theme) => ({
                    color: theme.palette.text.disabled,
                  })}
                >
                  Tasks you archive will appear here. Unarchive any task to restore it.
                </Typography>
              </Box>
            ) : (
              <>
                <Box sx={{ display: "grid", gap: 2, gridTemplateColumns: { xs: "1fr", sm: "repeat(2, 1fr)", lg: "repeat(3, 1fr)" }, pb: 1 }}>
                  {filteredArchivedTasks.map((task) => (
                    <TaskCard
                      key={task.id}
                      task={task}
                      overview={overviewByTask[task.id]}
                      lastActiveOverride={lastActiveByTask[task.id]?.last_active ?? null}
                      onArchiveToggle={invalidateTaskQueries}
                    />
                  ))}
                </Box>
                <Box ref={archivedSentinelRef} sx={{ height: 1 }} />
                {archivedIsFetchingNextPage && (
                  <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
                    <CircularProgress size={24} />
                  </Box>
                )}
                {!archivedHasNextPage && archivedTasks.length > 0 && (
                  <Box sx={{ textAlign: "center", py: 2 }}>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.disabled,
                      })}
                    >
                      All {archivedTotalCount} archived tasks loaded
                    </Typography>
                  </Box>
                )}
              </>
            )}
          </DialogContent>
        </Dialog>

        {/* Create Task Modal */}
        <CreateTaskForm
          open={showCreateForm}
          onTaskCreated={(taskId) => {
            setShowCreateForm(false);
            handleTaskCreated(taskId);
          }}
          onCancel={() => setShowCreateForm(false)}
        />
      </Box>
    </>
  );
};
