import AddIcon from "@mui/icons-material/Add";
import SaveIcon from "@mui/icons-material/Save";
import { Alert, Box, Button, CircularProgress, Stack, Typography } from "@mui/material";
import React from "react";

import { RuleCard } from "./RuleCard";

import type { RuleResponse } from "@/lib/api-client/api-client";

interface RulesListProps {
  rules: RuleResponse[];
  isLoading: boolean;
  error: Error | null;
  onAddRule: () => void;
  onToggleRule: (rule: RuleResponse, enabled: boolean) => void;
  onDeleteRule: (rule: RuleResponse) => void;
  pendingRuleId: string | null;
  modifiedRuleIds: Set<string>;
  hasUnsavedChanges: boolean;
  isSaving: boolean;
  onSave: () => void;
  onDiscard: () => void;
}

export const RulesList: React.FC<RulesListProps> = ({
  rules,
  isLoading,
  error,
  onAddRule,
  onToggleRule,
  onDeleteRule,
  pendingRuleId,
  modifiedRuleIds,
  hasUnsavedChanges,
  isSaving,
  onSave,
  onDiscard,
}) => {
  return (
    <Stack spacing={2} sx={{ height: "100%" }}>
      <Stack
        direction="row"
        spacing={1}
        sx={{
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <Stack
          direction="row"
          spacing={1}
          sx={{
            alignItems: "baseline",
            minWidth: 0,
          }}
        >
          <Typography variant="h6" sx={{ fontWeight: 600 }}>
            Rules
          </Typography>
          {hasUnsavedChanges && (
            <Typography variant="caption" sx={(theme) => ({ color: theme.palette.warning.main, fontWeight: 500 })} noWrap>
              • Unsaved changes
            </Typography>
          )}
        </Stack>
        <Stack
          direction="row"
          spacing={1}
          sx={{
            alignItems: "center",
          }}
        >
          <Button variant="text" size="small" color="inherit" onClick={onDiscard} disabled={!hasUnsavedChanges || isSaving}>
            Discard
          </Button>
          <Button
            variant="contained"
            size="small"
            color="success"
            startIcon={isSaving ? <CircularProgress size={14} color="inherit" /> : <SaveIcon />}
            onClick={onSave}
            disabled={!hasUnsavedChanges || isSaving}
          >
            {isSaving ? "Saving…" : "Save"}
          </Button>
          <Button variant="contained" size="small" startIcon={<AddIcon />} onClick={onAddRule}>
            Add rule
          </Button>
        </Stack>
      </Stack>

      {isLoading && (
        <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
          <CircularProgress size={28} />
        </Box>
      )}

      {error && !isLoading && <Alert severity="error">Failed to load rules: {error.message}</Alert>}

      {!isLoading && !error && rules.length === 0 && (
        <Box
          sx={(theme) => ({
            border: "1px dashed",
            borderColor: theme.palette.divider,
            borderRadius: theme.radius.control,
            p: 4,
            textAlign: "center",
          })}
        >
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            No rules attached to this task. Click <strong>Add rule</strong> to create one.
          </Typography>
        </Box>
      )}

      <Stack spacing={1.5} sx={{ overflowY: "auto", flex: 1, minHeight: 0 }}>
        {rules.map((rule) => (
          <RuleCard
            key={rule.id}
            rule={rule}
            onToggle={onToggleRule}
            onDelete={onDeleteRule}
            isUpdating={pendingRuleId === rule.id}
            isModified={modifiedRuleIds.has(rule.id)}
          />
        ))}
      </Stack>
    </Stack>
  );
};
