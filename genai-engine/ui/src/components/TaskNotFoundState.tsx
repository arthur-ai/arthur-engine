import { Box, Button } from "@mui/material";
import React from "react";

interface TaskNotFoundStateProps {
  onBackToDashboard: () => void;
}

export const TaskNotFoundState: React.FC<TaskNotFoundStateProps> = ({ onBackToDashboard }) => {
  return (
    <Box className="shadow rounded-lg p-6" sx={{ backgroundColor: "background.paper" }}>
      <div className="text-center">
        <Box className="text-lg font-medium mb-2" sx={{ color: "text.secondary" }}>
          Task Not Found
        </Box>
        <Box component="p" className="mb-4" sx={{ color: "text.secondary" }}>
          The requested task could not be found.
        </Box>
        <Button variant="outlined" onClick={onBackToDashboard}>
          Back to Dashboard
        </Button>
      </div>
    </Box>
  );
};
