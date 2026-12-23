import AddIcon from "@mui/icons-material/Add";
import { Box, Button, Typography } from "@mui/material";
import React from "react";

import { TOUR_IDS } from "@/features/task-tour/selectors";

interface DatasetsViewHeaderProps {
  onCreateDataset: () => void;
}

export const DatasetsViewHeader: React.FC<DatasetsViewHeaderProps> = ({ onCreateDataset }) => {
  return (
    <Box
      data-tour-id={TOUR_IDS.datasetsEntry}
      sx={{
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
      }}
    >
      <Box>
        <Typography
          variant="h5"
          sx={(theme) => ({
            fontWeight: 600,
            color: theme.palette.text.primary,
          })}
        >
          Datasets
        </Typography>
        <Typography
          variant="body2"
          sx={(theme) => ({
            color: theme.palette.text.secondary,
            mt: 0.5,
          })}
        >
          Manage and organize your training and evaluation datasets
        </Typography>
      </Box>
      <Button variant="contained" color="primary" startIcon={<AddIcon />} onClick={onCreateDataset}>
        Dataset
      </Button>
    </Box>
  );
};
