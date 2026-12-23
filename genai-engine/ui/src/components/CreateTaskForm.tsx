import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormLabel from "@mui/material/FormLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import React, { useState } from "react";

import { useApi } from "@/hooks/useApi";
import { NewTaskRequest } from "@/lib/api";

interface CreateTaskFormProps {
  onTaskCreated?: (taskId: string) => void;
  onCancel?: () => void;
  open?: boolean;
  embedded?: boolean;
}

export const CreateTaskForm: React.FC<CreateTaskFormProps> = ({ onTaskCreated, onCancel, open = true, embedded = false }) => {
  const api = useApi();
  const [taskName, setTaskName] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();

    if (!taskName.trim()) {
      setError("Task name is required");
      return;
    }

    if (!api) {
      setError("API client not available");
      return;
    }

    try {
      setIsSubmitting(true);
      setError(null);

      const taskData: NewTaskRequest = {
        name: taskName.trim(),
        is_agentic: true, // Always set to true as per requirements
      };

      const response = await api.api.createTaskApiV2TasksPost(taskData);

      // Call the callback with the new task ID
      if (onTaskCreated && response.data.id) {
        onTaskCreated(response.data.id);
      }

      // Reset form
      setTaskName("");
    } catch (err) {
      console.error("Failed to create task:", err);
      setError("Failed to create task. Please try again.");
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleCancel = () => {
    setTaskName("");
    setError(null);
    if (onCancel) {
      onCancel();
    }
  };

  const formContent = (
    <div className="space-y-4">
      <div>
        <FormLabel htmlFor="taskName">
          <Typography
            variant="body1"
            sx={(theme) => ({
              color: theme.palette.text.primary,
            })}
          >
            Task Name
          </Typography>
        </FormLabel>
        <TextField
          id="taskName"
          value={taskName}
          onChange={(e) => setTaskName(e.target.value)}
          placeholder="Enter task name..."
          disabled={isSubmitting}
          autoFocus
          fullWidth
        />
      </div>

      {error && (
        <Box
          className="border p-3"
          sx={(theme) => ({ backgroundColor: theme.palette.error[50], borderColor: theme.palette.error[200], borderRadius: theme.radius.callout })}
        >
          <Box component="p" className="text-sm" sx={(theme) => ({ color: theme.palette.error.main })}>
            {error}
          </Box>
        </Box>
      )}

      <Box
        className="p-3 border"
        sx={(theme) => ({ backgroundColor: theme.palette.primary[50], borderColor: theme.palette.primary[200], borderRadius: theme.radius.callout })}
      >
        <Box component="p" className="text-sm" sx={(theme) => ({ color: theme.palette.primary.dark })}>
          <span className="font-medium">Note:</span> This will create an agentic task that can be used for AI agent experiments and evaluations.
        </Box>
      </Box>
    </div>
  );

  if (embedded) {
    return (
      <Box
        className="p-6 max-w-md mx-auto"
        sx={(theme) => ({ backgroundColor: theme.palette.background.paper, boxShadow: theme.shadow.raised, borderRadius: theme.radius.card })}
      >
        <Box component="h3" className="text-lg font-medium mb-4" sx={(theme) => ({ color: theme.palette.text.primary })}>
          Create New Agent Task
        </Box>
        <form onSubmit={handleSubmit}>
          {formContent}
          <div className="flex space-x-3 mt-4">
            {onCancel && (
              <Button onClick={handleCancel} disabled={isSubmitting} fullWidth>
                Cancel
              </Button>
            )}
            <Button type="submit" variant="contained" disabled={isSubmitting || !taskName.trim()} fullWidth>
              {isSubmitting ? "Creating..." : "Create Task"}
            </Button>
          </div>
        </form>
      </Box>
    );
  }

  return (
    <Dialog open={open} onClose={handleCancel} maxWidth="sm" fullWidth>
      <DialogTitle>Create New Agent Task</DialogTitle>
      <form onSubmit={handleSubmit}>
        <DialogContent>{formContent}</DialogContent>
        <DialogActions>
          {onCancel && (
            <Button onClick={handleCancel} disabled={isSubmitting}>
              Cancel
            </Button>
          )}
          <Button type="submit" variant="contained" disabled={isSubmitting || !taskName.trim()} sx={{ minWidth: 120 }}>
            {isSubmitting ? "Creating..." : "Create Task"}
          </Button>
        </DialogActions>
      </form>
    </Dialog>
  );
};
