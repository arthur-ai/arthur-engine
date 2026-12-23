import {
  TrendingUpOutlined,
  DescriptionOutlined,
  ScienceOutlined,
  BalanceOutlined,
  TableChartOutlined,
  StorageOutlined,
  ArrowBackOutlined,
  InsightsOutlined,
  ChevronRightOutlined,
  ChatOutlined,
  SecurityOutlined,
} from "@mui/icons-material";
import { Box, Link, Typography } from "@mui/material";
import type { Theme } from "@mui/material/styles";
import React from "react";
import { useParams } from "react-router";

import { SIDEBAR_WIDTH_PX } from "@/constants/layout";
import { useDemoMode } from "@/contexts/EngineConfigContext";
import { TOUR_IDS } from "@/features/task-tour/selectors";
import { dispatchTourEvent, TASK_TOUR_ACTIONS, type TaskTourEventName } from "@/features/task-tour/tourEvents";

interface SidebarNavigationProps {
  onBackToDashboard: () => void;
  onNavigate: (sectionId: string) => void;
  activeSection?: string;
  taskName?: string;
  /** When provided, renders a pinned assistant launcher at the bottom of the
   * sidebar. Omitted when the chatbot is disabled or on the chatbot page. */
  onOpenChatbot?: () => void;
}

interface NavigationSection {
  id: string;
  label: string;
  items: NavigationItem[];
}

interface NavigationItem {
  id: string;
  label: string;
  icon: React.ReactNode;
  onClick?: () => void;
  /** Optional `data-tour-id` attribute used by the in-task guided tour. */
  tourId?: string;
  /** Tour events dispatched when this nav item is activated. */
  tourEvents?: TaskTourEventName[];
}

function buildNavigationSections(demoMode: boolean): NavigationSection[] {
  const agentItems: NavigationItem[] = [{ id: "test", label: "Test", icon: <ScienceOutlined />, tourId: TOUR_IDS.navTest }];
  if (demoMode) {
    agentItems.push({
      id: "chatbot",
      label: "Demo Agent",
      icon: <ChatOutlined />,
      tourId: TOUR_IDS.navDemoAgent,
      tourEvents: [TASK_TOUR_ACTIONS.demoAgentOpened],
    });
  }
  return [
    {
      id: "observability",
      label: "Observability",
      items: [
        {
          id: "traces",
          label: "Observe",
          icon: <TrendingUpOutlined />,
          tourId: TOUR_IDS.navObserve,
          tourEvents: [TASK_TOUR_ACTIONS.observeOpened, TASK_TOUR_ACTIONS.deployVerified],
        },
      ],
    },
    {
      id: "prompts",
      label: "Prompts",
      items: [
        {
          id: "prompts",
          label: "Prompt",
          icon: <DescriptionOutlined />,
          tourId: TOUR_IDS.navPrompts,
          tourEvents: [TASK_TOUR_ACTIONS.promptsOpened],
        },
      ],
    },
    {
      id: "rag",
      label: "RAG",
      items: [{ id: "rag", label: "RAG", icon: <StorageOutlined /> }],
    },
    {
      id: "evals",
      label: "Evals",
      items: [
        {
          id: "evaluate",
          label: "Evaluate",
          icon: <BalanceOutlined />,
          tourId: TOUR_IDS.navEvaluate,
          tourEvents: [TASK_TOUR_ACTIONS.evaluateOpened],
        },
        { id: "guardrails", label: "Guardrails", icon: <SecurityOutlined /> },
        {
          id: "datasets",
          label: "Dataset",
          icon: <TableChartOutlined />,
          tourId: TOUR_IDS.navDatasets,
          tourEvents: [TASK_TOUR_ACTIONS.datasetsOpened, TASK_TOUR_ACTIONS.datasetRowVerified],
        },
        { id: "transforms", label: "Transform", icon: <StorageOutlined /> },
      ],
    },
    {
      id: "agents",
      label: "Agents",
      items: agentItems,
    },
  ];
}

const getNavItemSx = (isActive: boolean) => (theme: Theme) => ({
  borderRadius: theme.radius.callout,
  ...(isActive ? { backgroundColor: theme.palette.primary[50] } : { "&:hover": { backgroundColor: theme.palette.action.hover } }),
});

export const SidebarNavigation: React.FC<SidebarNavigationProps> = ({
  onBackToDashboard,
  onNavigate,
  activeSection = "overview",
  taskName,
  onOpenChatbot,
}) => {
  const { id } = useParams<{ id: string }>();
  const { demoMode } = useDemoMode();
  const navigationSections = buildNavigationSections(demoMode);

  return (
    <Box
      component="nav"
      className="border-r flex flex-col h-full"
      sx={(theme) => ({
        width: SIDEBAR_WIDTH_PX,
        backgroundColor: theme.palette.background.paper,
        borderColor: theme.palette.divider,
        boxShadow: theme.shadow.subtle,
      })}
    >
      <div className="p-4 overflow-y-auto flex-1 min-h-0">
        <div className="mb-4">
          <Box
            component="button"
            onClick={onBackToDashboard}
            className="w-full text-left px-3 py-2 text-sm font-medium transition-colors duration-200 flex items-center gap-2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
              "&:hover": { backgroundColor: theme.palette.action.hover, color: theme.palette.text.primary },
              borderRadius: theme.radius.callout,
            })}
          >
            <ArrowBackOutlined fontSize="small" />
            <span>Back to All Tasks</span>
          </Box>
          {taskName && (
            <Typography variant="subtitle1" sx={(theme) => ({ fontWeight: "bold", px: 1.5, pt: 2, pb: 1, color: theme.palette.text.primary })}>
              {taskName}
            </Typography>
          )}
        </div>

        <ul className="space-y-3">
          {/* Overview / Analyze */}
          <li>
            <Link
              href={`/tasks/${id}/overview`}
              underline="none"
              onClick={(e) => {
                e.preventDefault();
                onNavigate("overview");
              }}
              className="w-full text-left px-3 py-2 text-sm font-medium transition-colors duration-200 flex items-center gap-3"
              sx={getNavItemSx(activeSection === "overview")}
            >
              <span className="shrink-0">
                <InsightsOutlined />
              </span>
              <span>Analyze</span>
              {activeSection === "overview" && <ChevronRightOutlined sx={{ ml: "auto", fontSize: 16 }} />}
            </Link>
          </li>

          {navigationSections.flatMap((section) =>
            section.items.map((item) => {
              const isActive = item.id === activeSection;
              return (
                <li key={item.id}>
                  <Link
                    href={`/tasks/${id}/${item.id}`}
                    underline="none"
                    data-tour-id={item.tourId}
                    onClick={(e) => {
                      e.preventDefault();
                      item.tourEvents?.forEach((eventName) => dispatchTourEvent(eventName));
                      onNavigate(item.id);
                    }}
                    className="w-full text-left px-3 py-2 text-sm font-medium transition-colors duration-200 flex items-center gap-3"
                    sx={getNavItemSx(isActive)}
                  >
                    <span className="shrink-0">{item.icon}</span>
                    <span>{item.label}</span>
                    {isActive && <ChevronRightOutlined sx={{ ml: "auto", fontSize: 16 }} />}
                  </Link>
                </li>
              );
            })
          )}
        </ul>
      </div>

      {onOpenChatbot && (
        <Box sx={(theme) => ({ p: 2, borderTop: 1, borderColor: theme.palette.divider })}>
          <Link
            component="button"
            type="button"
            underline="none"
            onClick={onOpenChatbot}
            className="w-full text-left px-3! py-2! text-sm font-medium transition-colors duration-200 flex items-center gap-3 cursor-pointer"
            sx={getNavItemSx(false)}
          >
            <span className="shrink-0">
              <ChatOutlined sx={{ fontSize: 24 }} />
            </span>
            <span>Assistant</span>
          </Link>
        </Box>
      )}
    </Box>
  );
};
