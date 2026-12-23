"use client";

import { Box, Button } from "@mui/material";
import React from "react";

interface TaskErrorStateProps {
  error: string;
  onBackToDashboard: () => void;
}

export const TaskErrorState: React.FC<TaskErrorStateProps> = ({ error, onBackToDashboard }) => {
  return (
    <Box
      className="p-6"
      sx={(theme) => ({ backgroundColor: theme.palette.background.paper, boxShadow: theme.shadow.subtle, borderRadius: theme.radius.card })}
    >
      <div className="text-center">
        <Box className="text-lg font-medium mb-2" sx={(theme) => ({ color: theme.palette.error.main })}>
          Error Loading Task
        </Box>
        <Box component="p" className="mb-4" sx={(theme) => ({ color: theme.palette.text.secondary })}>
          {error}
        </Box>
        <Button variant="outlined" onClick={onBackToDashboard}>
          Back to Dashboard
        </Button>
      </div>
    </Box>
  );
};
