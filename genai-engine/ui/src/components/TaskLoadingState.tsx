"use client";

import CircularProgress from "@mui/material/CircularProgress";
import React from "react";

export const TaskLoadingState: React.FC = () => {
  return (
    <div className="flex items-center justify-center h-64">
      <CircularProgress size={32} />
    </div>
  );
};
