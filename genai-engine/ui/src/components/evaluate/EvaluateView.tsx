import AddIcon from "@mui/icons-material/Add";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { parseAsStringEnum, useQueryState } from "nuqs";
import { Suspense, useState, type SyntheticEvent } from "react";

import Evaluators from "@/components/evaluators/Evaluators";
import { Results } from "@/components/live-evals/components/results";
import { FilterStoreProvider } from "@/components/traces/stores/filter.store";
import { TOUR_IDS } from "@/features/task-tour/selectors";
import { dispatchTourEvent, TASK_TOUR_EVENTS } from "@/features/task-tour/tourEvents";

type EvaluateTab = "evaluators" | "results";

export const EvaluateView = () => {
  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false);

  const [activeTab, setActiveTab] = useQueryState("section", parseAsStringEnum<EvaluateTab>(["evaluators", "results"]).withDefault("evaluators"));

  const handleTabChange = (_: SyntheticEvent, value: EvaluateTab) => {
    void setActiveTab(value);
    if (value === "results") {
      dispatchTourEvent(TASK_TOUR_EVENTS.evaluateResultsOpened);
    }
  };

  return (
    <Box
      sx={(theme) => ({
        height: "100%",
        width: "100%",
        display: "flex",
        flexDirection: "column",
        bgcolor: theme.palette.background.default,
        overflow: "hidden",
      })}
    >
      <Box
        sx={(theme) => ({
          px: 3,
          pt: 3,
          pb: 2,
          borderBottom: 1,
          borderColor: theme.palette.divider,
          backgroundColor: theme.palette.background.paper,
        })}
      >
        <Box sx={{ display: "flex", flexDirection: "row", alignItems: "flex-start", justifyContent: "space-between" }}>
          <Box>
            <Typography
              variant="h5"
              sx={(theme) => ({
                fontWeight: 600,
                color: theme.palette.text.primary,
              })}
            >
              Evaluate
            </Typography>
            <Typography
              variant="body2"
              sx={(theme) => ({
                color: theme.palette.text.secondary,
                mt: 0.5,
              })}
            >
              Manage evaluators and monitor continuous evaluation performance
            </Typography>
          </Box>
          {activeTab === "evaluators" && (
            <Button variant="contained" color="primary" startIcon={<AddIcon />} onClick={() => setIsCreateModalOpen(true)}>
              Evaluator
            </Button>
          )}
        </Box>
      </Box>

      <Tabs
        variant="fullWidth"
        value={activeTab}
        onChange={handleTabChange}
        sx={(theme) => ({ backgroundColor: theme.palette.background.paper, borderBottom: 1, borderColor: theme.palette.divider })}
      >
        <Tab label="Evaluators" value="evaluators" />
        <Tab label="Results" value="results" data-tour-id={TOUR_IDS.evaluateResultsTab} />
      </Tabs>

      <Box sx={{ flex: 1, overflow: "hidden", display: "flex", flexDirection: "column" }}>
        {activeTab === "evaluators" && (
          <Evaluators
            embedded
            isCreateModalOpen={isCreateModalOpen}
            onCreateModalOpen={() => setIsCreateModalOpen(true)}
            onCreateModalClose={() => setIsCreateModalOpen(false)}
          />
        )}
        {activeTab === "results" && (
          <Suspense
            fallback={
              <Box sx={{ p: 3 }}>
                <Skeleton variant="rectangular" height="50%" sx={(theme) => ({ borderRadius: theme.radius.control })} />
              </Box>
            }
          >
            <FilterStoreProvider timeRange="3 months">
              <Results />
            </FilterStoreProvider>
          </Suspense>
        )}
      </Box>
    </Box>
  );
};
