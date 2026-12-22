"use client";

import { Box, Button } from "@mui/material";
import React from "react";

interface TaskErrorStateProps {
  error: string;
  onBackToDashboard: () => void;
}

export const TaskErrorState: React.FC<TaskErrorStateProps> = ({ error, onBackToDashboard }) => {
  return (
    <Box className="shadow rounded-lg p-6" sx={{ backgroundColor: "background.paper" }}>
      <div className="text-center">
        <Box className="text-lg font-medium mb-2" sx={{ color: "error.main" }}>
          Error Loading Task
        </Box>
        <Box component="p" className="mb-4" sx={{ color: "text.secondary" }}>
          {error}
        </Box>
        <Button variant="outlined" onClick={onBackToDashboard}>
          Back to Dashboard
        </Button>
      </div>
    </Box>
  );
};
