import { Storage } from "@mui/icons-material";
import { Box, Typography } from "@mui/material";

export const RagProvidersEmptyState = () => {
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        minHeight: "300px",
        gap: 2,
        px: 3,
        py: 4,
      }}
    >
      <Storage sx={(theme) => ({ fontSize: 64, color: theme.palette.text.secondary, opacity: 0.5 })} />
      <Typography
        variant="h6"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
        })}
      >
        No RAG Providers Yet
      </Typography>
      <Typography
        variant="body2"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
          textAlign: "center",
          maxWidth: "400px",
        })}
      >
        Get started by creating your first RAG provider. Connect to your vector database to enable semantic search and retrieval-augmented generation
        for your tasks.
      </Typography>
      <Typography
        variant="caption"
        sx={(theme) => ({
          color: theme.palette.text.secondary,
          textAlign: "center",
          mt: 1,
        })}
      >
        Click the "Create Provider" button above to get started
      </Typography>
    </Box>
  );
};
