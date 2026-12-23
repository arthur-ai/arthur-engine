import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import OpenInFullIcon from "@mui/icons-material/OpenInFull";
import { Box, IconButton, Typography, Dialog, DialogTitle, DialogContent, DialogActions, Button, Tooltip } from "@mui/material";
import type { Theme } from "@mui/material/styles";
import React, { useState } from "react";

interface Message {
  role: "system" | "user" | "assistant";
  content: string;
}

interface RoleStyles {
  backgroundColor: (theme: Theme) => string;
  borderColor: (theme: Theme) => string;
  label: string;
  labelColor: (theme: Theme) => string;
}

interface MessageDisplayProps {
  message: Message;
}

export const MessageDisplay: React.FC<MessageDisplayProps> = ({ message }) => {
  const getRoleStyles = (role: Message["role"]): RoleStyles => {
    switch (role) {
      case "system":
        return {
          backgroundColor: (theme) => theme.palette.action.hover,
          borderColor: (theme) => theme.palette.divider,
          label: "System",
          labelColor: (theme) => theme.palette.text.secondary,
        };
      case "user":
        return {
          backgroundColor: (theme) => theme.palette.primary[50],
          borderColor: (theme) => theme.palette.primary[200],
          label: "User",
          labelColor: (theme) => theme.palette.primary.dark,
        };
      case "assistant":
        return {
          backgroundColor: (theme) => theme.palette.success[50],
          borderColor: (theme) => theme.palette.success[200],
          label: "Assistant",
          labelColor: (theme) => theme.palette.success.main,
        };
      default:
        return {
          backgroundColor: (theme) => theme.palette.action.hover,
          borderColor: (theme) => theme.palette.divider,
          label: role,
          labelColor: (theme) => theme.palette.text.secondary,
        };
    }
  };

  const styles = getRoleStyles(message.role);

  return (
    <Box
      className="p-3 border mb-2"
      sx={(theme) => ({ backgroundColor: styles.backgroundColor(theme), borderColor: styles.borderColor(theme), borderRadius: theme.radius.control })}
    >
      <Typography variant="caption" className="font-semibold block mb-1" sx={(theme) => ({ color: styles.labelColor(theme) })}>
        {styles.label}
      </Typography>
      <Typography variant="body2" className="whitespace-pre-wrap" sx={(theme) => ({ color: theme.palette.text.primary })}>
        {message.content}
      </Typography>
    </Box>
  );
};

interface VariableTileProps {
  variableName: string;
  value: string;
}

const MAX_TILE_LENGTH = 200;

export const VariableTile: React.FC<VariableTileProps> = ({ variableName, value }) => {
  const [isModalOpen, setIsModalOpen] = useState(false);
  const isTruncated = value.length > MAX_TILE_LENGTH;
  const displayValue = isTruncated ? value.substring(0, MAX_TILE_LENGTH) + "..." : value;

  const handleCopy = () => {
    navigator.clipboard.writeText(value);
  };

  return (
    <>
      <Box
        className="p-3 border relative"
        onClick={isTruncated ? () => setIsModalOpen(true) : undefined}
        sx={(theme) => ({
          backgroundColor: theme.palette.action.hover,
          borderColor: theme.palette.divider,
          cursor: isTruncated ? "pointer" : "default",
          minWidth: 0,
          overflow: "hidden",
          borderRadius: theme.radius.control,
        })}
      >
        <Typography variant="caption" className="font-medium" sx={(theme) => ({ color: theme.palette.text.secondary })}>
          {variableName}:
        </Typography>
        <Box className="flex items-start gap-1 mt-1" sx={{ minWidth: 0 }}>
          <Typography
            variant="body2"
            className="flex-1"
            sx={(theme) => ({ color: theme.palette.text.primary, wordBreak: "break-word", overflowWrap: "break-word", minWidth: 0 })}
          >
            {displayValue}
          </Typography>
          {isTruncated && (
            <Tooltip title="View full content">
              <IconButton
                size="small"
                sx={{
                  opacity: 0.5,
                  "&:hover": { opacity: 1 },
                  padding: 0.25,
                  flexShrink: 0,
                }}
                onClick={(e) => {
                  e.stopPropagation();
                  setIsModalOpen(true);
                }}
              >
                <OpenInFullIcon sx={{ fontSize: 14 }} />
              </IconButton>
            </Tooltip>
          )}
        </Box>
      </Box>

      <Dialog open={isModalOpen} onClose={() => setIsModalOpen(false)} maxWidth="md" fullWidth onClick={(e) => e.stopPropagation()}>
        <DialogTitle>
          <Box className="flex justify-between items-start gap-2">
            <Box className="flex-1">
              <Typography variant="h6" gutterBottom>
                {variableName}
              </Typography>
              <Typography variant="caption" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                {value.length.toLocaleString()} characters
              </Typography>
            </Box>
            <IconButton
              size="small"
              onClick={handleCopy}
              title="Copy to clipboard"
              sx={(theme) => ({
                "&:hover": { color: theme.palette.primary.main },
                flexShrink: 0,
              })}
            >
              <ContentCopyIcon fontSize="small" />
            </IconButton>
          </Box>
        </DialogTitle>

        <DialogContent dividers>
          <Box
            sx={(theme) => ({
              p: 2,
              bgcolor: theme.palette.background.default,
              borderRadius: theme.radius.control,
              fontSize: "0.875rem",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              minHeight: "200px",
              maxHeight: "60vh",
              overflow: "auto",
              border: 1,
              borderColor: theme.palette.divider,
              lineHeight: 1.6,
            })}
          >
            {value}
          </Box>
        </DialogContent>

        <DialogActions sx={{ px: 3, py: 2 }}>
          <Button onClick={handleCopy} variant="outlined" size="small">
            Copy
          </Button>
          <Button onClick={() => setIsModalOpen(false)} variant="contained">
            Close
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
};
