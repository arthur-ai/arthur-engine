import AddIcon from "@mui/icons-material/Add";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Divider from "@mui/material/Divider";
import Typography from "@mui/material/Typography";
import React from "react";

import type { PromptsManagementHeaderProps } from "./types";

const PromptsManagementHeader = ({ onCreatePrompt }: PromptsManagementHeaderProps) => {
  return (
    <div>
      <Box
        sx={(theme) => ({
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          px: 3,
          pt: 3,
          pb: 2,
          backgroundColor: theme.palette.background.paper,
        })}
      >
        <Box>
          <Typography
            variant="h5"
            sx={(theme) => ({
              fontWeight: 600,
              color: theme.palette.text.primary,
            })}
          >
            Prompts Management
          </Typography>
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              mt: 0.5,
            })}
          >
            Manage and organize your prompts
          </Typography>
        </Box>
        <Button variant="contained" color="primary" startIcon={<AddIcon />} onClick={onCreatePrompt}>
          Prompt
        </Button>
      </Box>
      <Divider />
    </div>
  );
};

export default PromptsManagementHeader;
