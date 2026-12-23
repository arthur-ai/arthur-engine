import Box from "@mui/material/Box";
import React from "react";

interface ResultLimitInputProps {
  limit: number;
  onChange: (limit: number) => void;
  isExecuting: boolean;
}

export const ResultLimitInput: React.FC<ResultLimitInputProps> = React.memo(({ limit, onChange, isExecuting }) => {
  const handleLimitChange = (e: React.ChangeEvent<HTMLInputElement>): void => {
    const value = e.target.value;
    const numValue = parseInt(value);

    if (value === "" || isNaN(numValue)) {
      return;
    }

    const clampedValue = Math.max(1, Math.min(100, numValue));
    onChange(clampedValue);
  };

  return (
    <div>
      <Box component="label" htmlFor="limit" className="block text-sm font-medium mb-2" sx={{ color: "text.primary" }}>
        Result Limit
      </Box>
      <Box
        component="input"
        type="number"
        id="limit"
        min="1"
        max="100"
        value={limit}
        onChange={handleLimitChange}
        className="w-full px-3 py-2 border focus:outline-none"
        sx={(theme) => ({
          color: "text.primary",
          backgroundColor: "background.paper",
          borderColor: "divider",
          "&:focus": { borderColor: "primary.main" },
          boxShadow: theme.shadow.subtle,
          borderRadius: theme.radius.callout,
        })}
        disabled={isExecuting}
      />
      <Box component="p" className="mt-1 text-xs" sx={{ color: "text.secondary" }}>
        Maximum number of results to return (1-100)
      </Box>
    </div>
  );
});
