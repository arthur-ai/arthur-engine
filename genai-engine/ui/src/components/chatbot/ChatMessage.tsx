import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutlineOutlined";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutlineOutlined";
import { Box, Button, Chip, CircularProgress, keyframes, Paper, Table, Tooltip, Typography } from "@mui/material";
import type { Theme } from "@mui/material/styles";
import ReactMarkdown from "react-markdown";
import { useNavigate } from "react-router";
import remarkGfm from "remark-gfm";

import { ApiToolCallPayload, ChatMessage as ChatMessageType, ToolCallPayload, WikiToolCallPayload } from "@/hooks/useChatbot";

interface ChatMessageProps {
  message: ChatMessageType;
}

function shortenPath(path: string): string {
  const taskMatch = path.match(/\/api\/v\d+\/tasks\/[^/]+\/(.*)/);
  if (taskMatch) return taskMatch[1];
  return path.replace(/^\/api\/v\d+/, "");
}

function ApiToolCallChip({ payload }: { payload: ApiToolCallPayload }) {
  const hasStatus = payload.status_code !== undefined;
  const success = hasStatus ? (payload.status_code ?? 0) < 400 : true;
  const fullLabel = `${payload.method} ${payload.path}`;
  const shortLabel = `${payload.method} ${shortenPath(payload.path)}`;
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1, pl: 0.5, minWidth: 0 }}>
      {success ? (
        <CheckCircleOutlineIcon sx={(theme) => ({ fontSize: 14, color: theme.palette.success.main, flexShrink: 0 })} />
      ) : (
        <ErrorOutlineIcon sx={(theme) => ({ fontSize: 14, color: theme.palette.error.main, flexShrink: 0 })} />
      )}
      <Tooltip title={fullLabel} placement="top">
        <Chip
          label={shortLabel}
          size="small"
          variant="outlined"
          color={success ? "success" : "error"}
          sx={(theme) => ({
            fontFamily: theme.typography.fontFamilyMonospace,
            fontSize: "0.7rem",
            maxWidth: "100%",
            "& .MuiChip-label": { overflow: "hidden", textOverflow: "ellipsis" },
          })}
        />
      </Tooltip>
    </Box>
  );
}

function WikiToolCallChip({ payload }: { payload: WikiToolCallPayload }) {
  const arg = payload.query ?? payload.title ?? "";
  const label = `${payload.name}(${arg})`;
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1, pl: 0.5, minWidth: 0 }}>
      <CheckCircleOutlineIcon sx={(theme) => ({ fontSize: 14, color: theme.palette.success.main, flexShrink: 0 })} />
      <Tooltip title={label} placement="top">
        <Chip
          label={label}
          size="small"
          variant="outlined"
          color="success"
          sx={(theme) => ({
            fontFamily: theme.typography.fontFamilyMonospace,
            fontSize: "0.7rem",
            maxWidth: "100%",
            "& .MuiChip-label": { overflow: "hidden", textOverflow: "ellipsis" },
          })}
        />
      </Tooltip>
    </Box>
  );
}

function SetDefaultModelButton() {
  const navigate = useNavigate();
  return (
    <Button size="small" variant="outlined" sx={{ mt: 1 }} onClick={() => navigate("/settings/model-providers")}>
      Open Model Providers
    </Button>
  );
}

/** Rounded like a panel, except the corner next to its sender. */
const bubbleRadius = ({ radius }: Theme, side: "left" | "right") =>
  side === "right"
    ? `${radius.panel} ${radius.panel} ${radius.mark} ${radius.panel}`
    : `${radius.panel} ${radius.panel} ${radius.panel} ${radius.mark}`;

export function ChatMessage({ message }: ChatMessageProps) {
  const isUser = message.role === "user";

  if (message.role === "tool_call" && message.toolCall) {
    if (message.toolCall.kind === "api") return <ApiToolCallChip payload={message.toolCall} />;
    return <WikiToolCallChip payload={message.toolCall} />;
  }

  return (
    <Box
      sx={{
        display: "flex",
        justifyContent: isUser ? "flex-end" : "flex-start",
        mb: 1.5,
      }}
    >
      <Paper
        elevation={0}
        sx={(theme) => ({
          px: 2,
          py: 1.5,
          maxWidth: "80%",
          bgcolor: isUser ? theme.palette.primary.main : theme.palette.action.hover,
          color: isUser ? theme.palette.primary.contrastText : theme.palette.text.primary,
          borderRadius: bubbleRadius(theme, isUser ? "right" : "left"),
          wordBreak: "break-word",
        })}
      >
        {isUser ? (
          <Typography variant="body2">{message.content}</Typography>
        ) : (
          <Typography
            variant="body2"
            component="div"
            sx={(theme) => ({
              "& th, & td": {
                border: "1px solid",
                borderColor: theme.palette.divider,
                px: 1,
                py: 0.5,
                maxWidth: 400,
                whiteSpace: "normal",
                wordBreak: "break-word",
              },
            })}
          >
            <ReactMarkdown
              remarkPlugins={[remarkGfm]}
              components={{
                table: ({ children }) => (
                  <Box sx={{ overflowX: "auto" }}>
                    <Table sx={{ borderCollapse: "collapse", width: "max-content" }}>{children}</Table>
                  </Box>
                ),
              }}
            >
              {message.content}
            </ReactMarkdown>
            {message.action === "set_default_model" && <SetDefaultModelButton />}
          </Typography>
        )}
      </Paper>
    </Box>
  );
}

interface ToolCallIndicatorProps {
  toolCall: ToolCallPayload;
}

export function ToolCallIndicator({ toolCall }: ToolCallIndicatorProps) {
  const label = toolCall.kind === "api" ? `${toolCall.method} ${toolCall.path}` : `${toolCall.name}(${toolCall.query ?? toolCall.title ?? ""})`;
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1.5, pl: 0.5 }}>
      <CircularProgress size={14} />
      <Chip
        label={label}
        size="small"
        variant="outlined"
        sx={(theme) => ({ fontFamily: theme.typography.fontFamilyMonospace, fontSize: "0.7rem" })}
      />
    </Box>
  );
}

const bounce = keyframes`
  0%, 80%, 100% { transform: translateY(0); opacity: 0.4; }
  40% { transform: translateY(-4px); opacity: 1; }
`;

export function ThinkingIndicator() {
  return (
    <Box sx={{ display: "flex", justifyContent: "flex-start", mb: 1.5 }}>
      <Paper elevation={0} sx={(theme) => ({ px: 2, py: 1.5, bgcolor: theme.palette.action.hover, borderRadius: bubbleRadius(theme, "left") })}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
          {[0, 1, 2].map((i) => (
            <Box
              key={i}
              sx={(theme) => ({
                width: 6,
                height: 6,
                borderRadius: "50%",
                bgcolor: theme.palette.text.secondary,
                animation: `${bounce} 1.2s ease-in-out infinite`,
                animationDelay: `${i * 0.2}s`,
              })}
            />
          ))}
        </Box>
      </Paper>
    </Box>
  );
}
