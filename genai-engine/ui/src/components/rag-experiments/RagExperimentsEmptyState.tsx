import AddIcon from "@mui/icons-material/Add";
import ScienceOutlinedIcon from "@mui/icons-material/ScienceOutlined";
import { Box, Button, Typography } from "@mui/material";
import React from "react";

interface RagExperimentsEmptyStateProps {
  onCreateExperiment: () => void;
}

export const RagExperimentsEmptyState: React.FC<RagExperimentsEmptyStateProps> = ({ onCreateExperiment }) => {
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        height: "100%",
        textAlign: "center",
        py: 8,
      }}
    >
      <ScienceOutlinedIcon sx={(theme) => ({ fontSize: 64, color: theme.palette.text.secondary, mb: 2 })} />
      <Typography variant="h5" gutterBottom sx={(theme) => ({ fontWeight: 500, color: theme.palette.text.primary })}>
        No RAG experiments yet
      </Typography>
      <Typography
        variant="body1"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
          mb: 3,
        })}
      >
        Get started by creating your first RAG experiment from a notebook
      </Typography>
      <Button variant="contained" color="primary" startIcon={<AddIcon />} onClick={onCreateExperiment} size="large">
        Experiment
      </Button>
    </Box>
  );
};
