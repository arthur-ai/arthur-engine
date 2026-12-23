import ArrowForwardIcon from "@mui/icons-material/ArrowForward";
import ArticleOutlinedIcon from "@mui/icons-material/ArticleOutlined";
import BoltIcon from "@mui/icons-material/Bolt";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import HelpOutlineIcon from "@mui/icons-material/HelpOutlineOutlined";
import KeyIcon from "@mui/icons-material/Key";
import RocketLaunchIcon from "@mui/icons-material/RocketLaunch";
import ShowChartIcon from "@mui/icons-material/ShowChart";
import { Box, Button, Link, Paper, Stack, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import { useSnackbar } from "notistack";
import React from "react";
import { useNavigate, useParams } from "react-router";
import { useShallow } from "zustand/react/shallow";

import { useWelcomeStore } from "../stores/welcome.store";

import { useTask } from "@/hooks/useTask";
import { track } from "@/services/analytics";

export const TracesWelcomePage: React.FC = () => {
  const { task } = useTask();
  const navigate = useNavigate();
  const { id: taskId } = useParams<{ id: string }>();
  const { enqueueSnackbar } = useSnackbar();

  const welcomeStore = useWelcomeStore(taskId || "");
  const stepStatus = welcomeStore(
    useShallow((state) => ({
      apiKeyClicked: state.apiKeyClicked,
      taskIdCopied: state.taskIdCopied,
    }))
  );

  const handleApiKeyClick = () => {
    welcomeStore.getState().setApiKeyClicked(true);
    track("onboarding/api_key_clicked", {
      task_id: task?.id ?? taskId ?? "",
      source: "traces_welcome",
    });
    navigate(`/tasks/${taskId}/api-keys`);
  };

  const handleCopyTaskId = async () => {
    if (task?.id) {
      try {
        await navigator.clipboard.writeText(task.id);
        welcomeStore.getState().setTaskIdCopied(true);
        enqueueSnackbar("Task ID copied to clipboard", { variant: "success" });
        track("onboarding/task_id_copied", {
          task_id: task.id,
          source: "traces_welcome",
        });
      } catch (_err) {
        enqueueSnackbar("Failed to copy Task ID", { variant: "error" });
      }
    }
  };

  const handleSkip = () => {
    welcomeStore.getState().setDismissed(true);
    track("onboarding/skip_setup_clicked", {
      task_id: task?.id ?? taskId ?? "",
      source: "traces_welcome",
    });
  };

  return (
    <Box
      sx={{
        width: "100%",
        display: "flex",
        justifyContent: "center",
        alignItems: "flex-start",
        py: 2,
      }}
    >
      <Paper
        elevation={0}
        sx={(theme) => ({
          width: "100%",
          maxWidth: 750,
          borderRadius: theme.radius.panel,
          p: { xs: 2.5, sm: 3, md: 3.5 },
          backgroundColor: theme.palette.background.paper,
          boxShadow: theme.shadow.panel,
          border: "1px solid",
          borderColor: theme.palette.divider,
        })}
      >
        <Box
          sx={{
            width: "100%",
            mx: "auto",
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
          }}
        >
          {/* Header Section */}
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              width: "100%",
              mb: 1,
            }}
          >
            {/* Rocket Icon */}
            <Box
              sx={(theme) => ({
                width: 42,
                height: 42,
                borderRadius: "50%",
                background: `linear-gradient(135deg, ${alpha(theme.palette.primary.main, 0.2)} 0%, ${alpha(theme.palette.primary.main, 0.3)} 100%)`,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                mb: 0.75,
                boxShadow: theme.shadow.glow.medium(alpha(theme.palette.primary.main, 0.25)),
                transition: "transform 0.3s ease-in-out",
                "&:hover": {
                  transform: "scale(1.05)",
                },
              })}
            >
              <RocketLaunchIcon sx={(theme) => ({ fontSize: 24, color: theme.palette.primary.main })} />
            </Box>

            {/* Title */}
            <Typography
              variant="h4"
              component="h1"
              sx={(theme) => ({
                fontWeight: 700,
                mb: 0.375,
                fontSize: { xs: "1.25rem", sm: "1.375rem", md: "1.5rem" },
                textAlign: "center",
                color: theme.palette.text.primary,
                letterSpacing: "-0.02em",
              })}
            >
              Ready to start monitoring
            </Typography>

            {/* Subtitle */}
            <Typography
              variant="body2"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
                mb: 0,
                fontWeight: 400,
                textAlign: "center",
                maxWidth: 480,
                fontSize: { xs: "0.75rem", sm: "0.8125rem" },
                lineHeight: 1.25,
              })}
            >
              Connect your AI agent to Arthur and start capturing traces
            </Typography>
          </Box>

          {/* Quick Start Guide Section */}
          <Box sx={{ width: "100%", maxWidth: 750 }}>
            <Typography
              variant="h6"
              sx={(theme) => ({
                fontWeight: 600,
                mb: 1,
                fontSize: { xs: "0.9375rem", sm: "1rem" },
                color: theme.palette.text.primary,
              })}
            >
              Quick Start Guide
            </Typography>

            {/* Steps Container */}
            <Stack spacing={0.625} sx={{ width: "100%", mb: 1 }}>
              {/* Step 1: Install the Arthur Engine - Completed */}
              <Paper
                elevation={0}
                sx={(theme) => ({
                  p: { xs: 1, sm: 1.25 },
                  border: "2px solid",
                  borderColor: theme.palette.success.main,
                  backgroundColor: alpha(theme.palette.success.main, 0.08),
                  borderRadius: theme.radius.card,
                  transition: "all 0.3s ease-in-out",
                  "&:hover": {
                    boxShadow: theme.shadow.glow.large(alpha(theme.palette.success.main, 0.2)),
                    transform: "translateY(-1px)",
                  },
                })}
              >
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{
                    alignItems: "flex-start",
                  }}
                >
                  <Box
                    sx={(theme) => ({
                      width: 28,
                      height: 28,
                      borderRadius: "50%",
                      backgroundColor: theme.palette.success.main,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      flexShrink: 0,
                      boxShadow: theme.shadow.glow.small(alpha(theme.palette.success.main, 0.3)),
                    })}
                  >
                    <CheckCircleIcon sx={(theme) => ({ color: theme.palette.success.contrastText, fontSize: 18 })} />
                  </Box>
                  <Box sx={{ flex: 1 }}>
                    <Stack
                      direction="row"
                      spacing={0.5}
                      sx={{
                        alignItems: "center",
                        mb: 0,
                      }}
                    >
                      <Typography variant="subtitle1" sx={{ fontWeight: 600, fontSize: "0.8125rem" }}>
                        Install the Arthur Engine
                      </Typography>
                      <Box
                        sx={(theme) => ({
                          px: 0.875,
                          py: 0.25,
                          borderRadius: theme.radius.control,
                          backgroundColor: theme.palette.success.main,
                          color: theme.palette.success.contrastText,
                          display: "flex",
                          alignItems: "center",
                        })}
                      >
                        <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                          Completed
                        </Typography>
                      </Box>
                    </Stack>
                    <Typography
                      variant="body2"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        fontSize: "0.6875rem",
                      })}
                    >
                      Successfully connected to the engine
                    </Typography>
                  </Box>
                </Stack>
              </Paper>

              {/* Step 2: Configure API Keys */}
              <Paper
                elevation={0}
                sx={(theme) => ({
                  p: { xs: 1, sm: 1.25 },
                  border: "2px solid",
                  borderColor: stepStatus.apiKeyClicked ? theme.palette.success.main : theme.palette.divider,
                  backgroundColor: stepStatus.apiKeyClicked ? alpha(theme.palette.success.main, 0.08) : theme.palette.background.paper,
                  borderRadius: theme.radius.card,
                  transition: "all 0.3s ease-in-out",
                  cursor: stepStatus.apiKeyClicked ? "default" : "pointer",
                  "&:hover": {
                    boxShadow: stepStatus.apiKeyClicked
                      ? theme.shadow.glow.large(alpha(theme.palette.success.main, 0.2))
                      : theme.shadow.glow.large(alpha(theme.palette.primary.main, 0.15)),
                    borderColor: stepStatus.apiKeyClicked ? theme.palette.success.main : theme.palette.primary.main,
                    transform: "translateY(-1px)",
                  },
                })}
                onClick={!stepStatus.apiKeyClicked ? handleApiKeyClick : undefined}
              >
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{
                    alignItems: "flex-start",
                  }}
                >
                  <Box
                    sx={(theme) => ({
                      width: 28,
                      height: 28,
                      borderRadius: "50%",
                      backgroundColor: stepStatus.apiKeyClicked ? theme.palette.success.main : theme.palette.primary.main,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      flexShrink: 0,
                      boxShadow: stepStatus.apiKeyClicked
                        ? theme.shadow.glow.small(alpha(theme.palette.success.main, 0.25))
                        : theme.shadow.glow.small(alpha(theme.palette.primary.main, 0.25)),
                    })}
                  >
                    {stepStatus.apiKeyClicked ? (
                      <CheckCircleIcon sx={(theme) => ({ color: theme.palette.success.contrastText, fontSize: 18 })} />
                    ) : (
                      <KeyIcon sx={(theme) => ({ color: theme.palette.primary.contrastText, fontSize: 14 })} />
                    )}
                  </Box>
                  <Box sx={{ flex: 1 }}>
                    <Stack
                      direction="row"
                      spacing={0.5}
                      sx={{
                        alignItems: "center",
                        mb: 0,
                      }}
                    >
                      <Typography variant="subtitle1" sx={{ fontWeight: 600, fontSize: "0.8125rem" }}>
                        Configure your API Keys
                      </Typography>
                      {!stepStatus.apiKeyClicked ? (
                        <Box
                          sx={(theme) => ({
                            px: 0.875,
                            py: 0.25,
                            borderRadius: theme.radius.control,
                            backgroundColor: theme.palette.action.selected,
                            color: theme.palette.text.primary,
                            display: "flex",
                            alignItems: "center",
                          })}
                        >
                          <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                            Step 2
                          </Typography>
                        </Box>
                      ) : (
                        <Box
                          sx={(theme) => ({
                            px: 0.875,
                            py: 0.25,
                            borderRadius: theme.radius.control,
                            backgroundColor: theme.palette.success.main,
                            color: theme.palette.success.contrastText,
                            display: "flex",
                            alignItems: "center",
                          })}
                        >
                          <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                            Completed
                          </Typography>
                        </Box>
                      )}
                    </Stack>
                    <Link
                      component="button"
                      variant="body2"
                      onClick={(e) => {
                        e.stopPropagation();
                        handleApiKeyClick();
                      }}
                      sx={(theme) => ({
                        textDecoration: "none",
                        color: theme.palette.primary.main,
                        fontWeight: 500,
                        fontSize: "0.6875rem",
                        "&:hover": {
                          textDecoration: "underline",
                        },
                      })}
                    >
                      Click here to find your API keys.
                    </Link>
                  </Box>
                </Stack>
              </Paper>

              {/* Step 3: Copy Task ID */}
              <Paper
                elevation={0}
                sx={(theme) => ({
                  p: { xs: 1, sm: 1.25 },
                  border: "2px solid",
                  borderColor: stepStatus.taskIdCopied ? theme.palette.success.main : theme.palette.divider,
                  backgroundColor: stepStatus.taskIdCopied ? alpha(theme.palette.success.main, 0.08) : theme.palette.background.paper,
                  borderRadius: theme.radius.card,
                  transition: "all 0.3s ease-in-out",
                  "&:hover": {
                    boxShadow: stepStatus.taskIdCopied
                      ? theme.shadow.glow.large(alpha(theme.palette.success.main, 0.2))
                      : theme.shadow.glow.large(alpha(theme.palette.secondary.main, 0.15)),
                    transform: "translateY(-1px)",
                  },
                })}
              >
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{
                    alignItems: "flex-start",
                  }}
                >
                  <Box
                    sx={(theme) => ({
                      width: 28,
                      height: 28,
                      borderRadius: "50%",
                      backgroundColor: stepStatus.taskIdCopied ? theme.palette.success.main : theme.palette.secondary.main,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      flexShrink: 0,
                      boxShadow: stepStatus.taskIdCopied
                        ? theme.shadow.glow.small(alpha(theme.palette.success.main, 0.25))
                        : theme.shadow.glow.small(alpha(theme.palette.secondary.main, 0.25)),
                    })}
                  >
                    {stepStatus.taskIdCopied ? (
                      <CheckCircleIcon sx={(theme) => ({ color: theme.palette.success.contrastText, fontSize: 18 })} />
                    ) : (
                      <BoltIcon sx={(theme) => ({ color: theme.palette.secondary.contrastText, fontSize: 14 })} />
                    )}
                  </Box>
                  <Box sx={{ flex: 1 }}>
                    <Stack
                      direction="row"
                      spacing={0.5}
                      sx={{
                        alignItems: "center",
                        mb: 0,
                      }}
                    >
                      <Typography variant="subtitle1" sx={{ fontWeight: 600, fontSize: "0.8125rem" }}>
                        Copy your Task ID
                      </Typography>
                      {!stepStatus.taskIdCopied ? (
                        <Box
                          sx={(theme) => ({
                            px: 0.875,
                            py: 0.25,
                            borderRadius: theme.radius.control,
                            backgroundColor: theme.palette.action.selected,
                            color: theme.palette.text.primary,
                            display: "flex",
                            alignItems: "center",
                          })}
                        >
                          <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                            Step 3
                          </Typography>
                        </Box>
                      ) : (
                        <Box
                          sx={(theme) => ({
                            px: 0.875,
                            py: 0.25,
                            borderRadius: theme.radius.control,
                            backgroundColor: theme.palette.success.main,
                            color: theme.palette.success.contrastText,
                            display: "flex",
                            alignItems: "center",
                          })}
                        >
                          <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                            Completed
                          </Typography>
                        </Box>
                      )}
                    </Stack>
                    <Typography
                      variant="body2"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        mb: 0.5,
                        fontSize: "0.6875rem",
                        lineHeight: 1.25,
                      })}
                    >
                      You can pass the task ID as a resource attribute{" "}
                      <Box
                        component="code"
                        sx={(theme) => ({
                          px: 0.3,
                          py: 0.05,
                          backgroundColor: theme.palette.action.selected,
                          borderRadius: theme.radius.mark,
                          fontFamily: theme.typography.fontFamilyMonospace,
                          fontSize: "0.625rem",
                        })}
                      >
                        arthur.task
                      </Box>{" "}
                      when instrumenting your app.
                    </Typography>
                    <Box
                      sx={(theme) => ({
                        display: "flex",
                        alignItems: "center",
                        gap: 0.4,
                        p: 0.75,
                        backgroundColor: theme.palette.action.hover,
                        border: "1px solid",
                        borderColor: theme.palette.divider,
                        borderRadius: theme.radius.control,
                        transition: "all 0.2s ease-in-out",
                        "&:hover": {
                          backgroundColor: theme.palette.action.selected,
                          borderColor: theme.palette.primary.light,
                        },
                      })}
                    >
                      <Typography
                        variant="body2"
                        sx={(theme) => ({
                          flex: 1,
                          fontFamily: theme.typography.fontFamilyMonospace,
                          fontSize: "0.625rem",
                          wordBreak: "break-all",
                          color: theme.palette.text.primary,
                          fontWeight: 500,
                        })}
                      >
                        {task?.id || taskId || "Loading..."}
                      </Typography>
                      <Button
                        size="small"
                        onClick={handleCopyTaskId}
                        startIcon={<ContentCopyIcon sx={{ fontSize: 12 }} />}
                        sx={{
                          flexShrink: 0,
                          textTransform: "none",
                          fontWeight: 600,
                          minWidth: 55,
                          fontSize: "0.5625rem",
                          py: 0.375,
                        }}
                        variant={stepStatus.taskIdCopied ? "outlined" : "contained"}
                        color={stepStatus.taskIdCopied ? "success" : "primary"}
                      >
                        {stepStatus.taskIdCopied ? "Copied" : "Copy"}
                      </Button>
                    </Box>
                    <Typography
                      variant="caption"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        mt: 0.375,
                        display: "block",
                        fontSize: "0.5625rem",
                      })}
                    >
                      Need help?{" "}
                      <Link
                        href="https://docs.arthur.ai/"
                        target="_blank"
                        rel="noopener noreferrer"
                        sx={(theme) => ({ fontWeight: 500, color: theme.palette.primary.main })}
                      >
                        See other options here
                      </Link>
                    </Typography>
                  </Box>
                </Stack>
              </Paper>

              {/* Step 4: Start Tracing */}
              <Paper
                elevation={0}
                sx={(theme) => ({
                  p: { xs: 1, sm: 1.25 },
                  border: "2px solid",
                  borderColor: stepStatus.taskIdCopied ? theme.palette.success.main : theme.palette.divider,
                  backgroundColor: stepStatus.taskIdCopied ? alpha(theme.palette.success.main, 0.08) : theme.palette.background.paper,
                  borderRadius: theme.radius.card,
                  transition: "all 0.3s ease-in-out",
                  "&:hover": {
                    boxShadow: stepStatus.taskIdCopied
                      ? theme.shadow.glow.large(alpha(theme.palette.success.main, 0.2))
                      : theme.shadow.glow.large(alpha(theme.palette.warning.main, 0.15)),
                    transform: "translateY(-1px)",
                  },
                })}
              >
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{
                    alignItems: "flex-start",
                  }}
                >
                  <Box
                    sx={(theme) => ({
                      width: 28,
                      height: 28,
                      borderRadius: "50%",
                      backgroundColor: stepStatus.taskIdCopied ? theme.palette.success.main : theme.palette.warning.main,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      flexShrink: 0,
                      boxShadow: stepStatus.taskIdCopied
                        ? theme.shadow.glow.small(alpha(theme.palette.success.main, 0.25))
                        : theme.shadow.glow.small(alpha(theme.palette.warning.main, 0.25)),
                    })}
                  >
                    {stepStatus.taskIdCopied ? (
                      <CheckCircleIcon sx={(theme) => ({ color: theme.palette.success.contrastText, fontSize: 18 })} />
                    ) : (
                      <ShowChartIcon sx={(theme) => ({ color: theme.palette.warning.contrastText, fontSize: 14 })} />
                    )}
                  </Box>
                  <Box sx={{ flex: 1 }}>
                    <Stack
                      direction="row"
                      spacing={0.5}
                      sx={{
                        alignItems: "center",
                        mb: 0,
                      }}
                    >
                      <Typography variant="subtitle1" sx={{ fontWeight: 600, fontSize: "0.8125rem" }}>
                        Start tracing
                      </Typography>
                      {!stepStatus.taskIdCopied ? (
                        <Box
                          sx={(theme) => ({
                            px: 0.875,
                            py: 0.25,
                            borderRadius: theme.radius.control,
                            backgroundColor: theme.palette.action.selected,
                            color: theme.palette.text.primary,
                            display: "flex",
                            alignItems: "center",
                          })}
                        >
                          <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                            Step 4
                          </Typography>
                        </Box>
                      ) : (
                        <Box
                          sx={(theme) => ({
                            px: 0.875,
                            py: 0.25,
                            borderRadius: theme.radius.control,
                            backgroundColor: theme.palette.success.main,
                            color: theme.palette.success.contrastText,
                            display: "flex",
                            alignItems: "center",
                          })}
                        >
                          <Typography variant="caption" sx={{ fontWeight: 700, fontSize: "0.5625rem", lineHeight: 1 }}>
                            Completed
                          </Typography>
                        </Box>
                      )}
                    </Stack>
                    <Typography
                      variant="body2"
                      sx={(theme) => ({
                        color: theme.palette.text.secondary,
                        fontSize: "0.6875rem",
                        lineHeight: 1.25,
                      })}
                    >
                      Once you've configured these steps, your agent calls will automatically start to capture traces here.
                    </Typography>
                  </Box>
                </Stack>
              </Paper>
            </Stack>
          </Box>

          {/* View Traces Button */}
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              mt: 1.5,
              mb: 1,
              gap: 1,
            }}
          >
            <Button
              variant="contained"
              size="medium"
              startIcon={<ArrowForwardIcon sx={{ fontSize: 16 }} />}
              sx={(theme) => ({
                px: 3,
                py: 0.75,
                textTransform: "none",
                fontSize: "0.875rem",
                fontWeight: 600,
                borderRadius: theme.radius.callout,
                boxShadow: theme.shadow.glow.small(alpha(theme.palette.primary.main, 0.25)),
                transition: "all 0.2s ease-in-out",
                "&:hover": {
                  boxShadow: theme.shadow.glow.medium(alpha(theme.palette.primary.main, 0.35)),
                  transform: "translateY(-1px)",
                },
                "&.Mui-disabled": {
                  backgroundColor: theme.palette.action.disabledBackground,
                  color: theme.palette.action.disabled,
                },
              })}
              disabled={!stepStatus.taskIdCopied}
              onClick={() => {
                welcomeStore.getState().setDismissed(true);
                track("onboarding/view_traces_clicked", {
                  task_id: task?.id ?? taskId ?? "",
                  source: "traces_welcome",
                });
              }}
            >
              View Traces
            </Button>
            <Link
              component="button"
              variant="body2"
              onClick={handleSkip}
              sx={(theme) => ({
                color: theme.palette.text.secondary,
                fontSize: "0.75rem",
                textDecoration: "none",
                "&:hover": {
                  textDecoration: "underline",
                  color: theme.palette.text.primary,
                },
              })}
            >
              Skip setup
            </Link>
          </Box>

          {/* Footer Links */}
          <Stack
            direction="row"
            spacing={0.75}
            sx={{
              alignItems: "center",
              justifyContent: "center",
              mt: 0.75,
              mb: 0.75,
            }}
          >
            <Link
              href="https://docs.arthur.ai/"
              target="_blank"
              rel="noopener noreferrer"
              sx={(theme) => ({
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                textDecoration: "none",
                color: theme.palette.text.secondary,
                transition: "all 0.2s ease-in-out",
                "&:hover": {
                  color: theme.palette.primary.main,
                },
              })}
            >
              <ArticleOutlinedIcon sx={{ fontSize: 16 }} />
              <Typography variant="body2" sx={{ fontWeight: 500, fontSize: "0.875rem" }}>
                Platform Documentation
              </Typography>
            </Link>
            <Typography variant="body2" sx={(theme) => ({ color: theme.palette.text.secondary, fontSize: "0.875rem", mx: 0.5 })}>
              •
            </Typography>
            <Link
              href="mailto:support@arthur.ai"
              sx={(theme) => ({
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                textDecoration: "none",
                color: theme.palette.text.secondary,
                transition: "all 0.2s ease-in-out",
                "&:hover": {
                  color: theme.palette.primary.main,
                },
              })}
            >
              <HelpOutlineIcon sx={{ fontSize: 16 }} />
              <Typography variant="body2" sx={{ fontWeight: 500, fontSize: "0.875rem" }}>
                Support & Help
              </Typography>
            </Link>
          </Stack>
        </Box>
      </Paper>
    </Box>
  );
};
