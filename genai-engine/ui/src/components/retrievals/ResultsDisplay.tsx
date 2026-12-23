import { ErrorOutlineOutlined, Search, SearchOff, ExpandMore } from "@mui/icons-material";
import { Box, CircularProgress } from "@mui/material";
import type { Theme } from "@mui/material/styles";
import React, { useState } from "react";

import type { SearchMethod } from "./types";

import { SCORE_THRESHOLDS } from "@/constants/search";
import type { WeaviateQueryResults } from "@/lib/api-client/api-client";
import { extractVectorArray, formatVectorPreview, getVectorStats } from "@/lib/vector-utils";

interface ResultsDisplayProps {
  results: WeaviateQueryResults | null;
  isLoading: boolean;
  error: string | null;
  query: string;
  searchMethod: SearchMethod;
}

interface EmptyStateContainerProps {
  children: React.ReactNode;
  centered?: boolean;
}

const EmptyStateContainer: React.FC<EmptyStateContainerProps> = ({ children, centered = true }) => {
  return (
    <Box
      className={`${centered ? "flex items-center justify-center" : ""} p-6`}
      sx={(theme) => ({ backgroundColor: theme.palette.background.paper, boxShadow: theme.shadow.subtle, borderRadius: theme.radius.card })}
    >
      {children}
    </Box>
  );
};

interface VectorEmbeddingDisplayProps {
  vector: Record<string, number[] | number[][]> | null | undefined;
}

const VectorEmbeddingDisplay: React.FC<VectorEmbeddingDisplayProps> = ({ vector }) => {
  const vectorArray = extractVectorArray(vector);
  if (!vectorArray) return null;

  const stats = getVectorStats(vectorArray);

  return (
    <div>
      <Box component="h4" className="text-sm font-medium mb-2" sx={(theme) => ({ color: theme.palette.text.primary })}>
        Vector Embedding ({vectorArray.length} dimensions)
      </Box>
      <Box
        className="border p-3"
        sx={(theme) => ({ backgroundColor: theme.palette.background.paper, borderColor: theme.palette.divider, borderRadius: theme.radius.control })}
      >
        <Box className="text-xs" sx={(theme) => ({ color: theme.palette.text.secondary })}>
          <div className="mb-2">First 10 dimensions: {formatVectorPreview(vectorArray, 10)}</div>
          {stats && (
            <Box sx={(theme) => ({ color: theme.palette.text.secondary })}>
              Min: {stats.min.toFixed(4)}, Max: {stats.max.toFixed(4)}, Mean: {stats.mean.toFixed(4)}
            </Box>
          )}
        </Box>
      </Box>
    </div>
  );
};

export const ResultsDisplay: React.FC<ResultsDisplayProps> = React.memo(({ results, isLoading, error, query, searchMethod }) => {
  const [expandedResults, setExpandedResults] = useState<Set<string>>(new Set());

  const toggleExpanded = (resultId: string) => {
    const newExpanded = new Set(expandedResults);
    if (newExpanded.has(resultId)) {
      newExpanded.delete(resultId);
    } else {
      newExpanded.add(resultId);
    }
    setExpandedResults(newExpanded);
  };

  const formatValue = (value: unknown): string => {
    try {
      if (value === null || value === undefined) {
        return "null";
      }
      if (typeof value === "object") {
        return JSON.stringify(value, null, 2);
      }
      if (typeof value === "string" && value.length > 100) {
        return value.substring(0, 100) + "...";
      }
      return String(value);
    } catch {
      return "[Error formatting value]";
    }
  };

  const getScoreColor = (theme: Theme, score: number | null | undefined, searchMethod: SearchMethod): string => {
    if (score === undefined || score === null) return theme.palette.text.secondary;

    if (searchMethod === "nearText") {
      // For distance: lower is better
      if (score < SCORE_THRESHOLDS.nearText.good) return theme.palette.success.main;
      if (score < SCORE_THRESHOLDS.nearText.medium) return theme.palette.warning.main;
      return theme.palette.error.main;
    } else {
      // For BM25/hybrid: higher is better
      if (score > SCORE_THRESHOLDS.bm25.good) return theme.palette.success.main;
      if (score > SCORE_THRESHOLDS.bm25.medium) return theme.palette.warning.main;
      return theme.palette.error.main;
    }
  };

  const getScoreLabel = (searchMethod: SearchMethod): string => {
    switch (searchMethod) {
      case "nearText":
        return "Distance";
      case "bm25":
        return "BM25 Score";
      case "hybrid":
        return "Hybrid Score";
    }
  };

  if (isLoading) {
    return (
      <EmptyStateContainer>
        <CircularProgress size={32} />
      </EmptyStateContainer>
    );
  }

  if (error) {
    return (
      <EmptyStateContainer>
        <Box
          className="border p-4 max-w-md w-full"
          sx={(theme) => ({ backgroundColor: theme.palette.error[50], borderColor: theme.palette.error[200], borderRadius: theme.radius.callout })}
        >
          <div className="flex">
            <ErrorOutlineOutlined fontSize="small" sx={(theme) => ({ fontSize: 20, color: theme.palette.error.light })} />
            <div className="ml-3">
              <Box component="h3" className="text-sm font-medium" sx={(theme) => ({ color: theme.palette.error.main })}>
                Search Error
              </Box>
              <Box className="mt-2 text-sm" sx={(theme) => ({ color: theme.palette.error.main })}>
                <p>{error}</p>
              </Box>
            </div>
          </div>
        </Box>
      </EmptyStateContainer>
    );
  }

  if (!results) {
    return (
      <EmptyStateContainer>
        <div className="text-center">
          <Search sx={(theme) => ({ fontSize: 48, color: theme.palette.text.secondary, mx: "auto" })} />
          <Box component="h3" className="mt-2 text-sm font-medium" sx={(theme) => ({ color: theme.palette.text.primary })}>
            No results yet
          </Box>
          <Box component="p" className="mt-1 text-sm" sx={(theme) => ({ color: theme.palette.text.secondary })}>
            Execute a search query to see results here.
          </Box>
        </div>
      </EmptyStateContainer>
    );
  }

  return (
    <Box
      className="p-6"
      sx={(theme) => ({ backgroundColor: theme.palette.background.paper, boxShadow: theme.shadow.subtle, borderRadius: theme.radius.card })}
    >
      {query && (
        <Box className="mb-4 p-3" sx={(theme) => ({ backgroundColor: theme.palette.action.hover, borderRadius: theme.radius.callout })}>
          <div className="text-sm">
            <Box component="span" className="font-medium" sx={(theme) => ({ color: theme.palette.text.primary })}>
              Query:
            </Box>
            <Box component="span" className="ml-2" sx={(theme) => ({ color: theme.palette.text.secondary })}>
              &quot;{query}&quot;
            </Box>
          </div>
          <div className="text-sm mt-1">
            <Box component="span" className="font-medium" sx={(theme) => ({ color: theme.palette.text.primary })}>
              Method:
            </Box>
            <Box component="span" className="ml-2 capitalize" sx={(theme) => ({ color: theme.palette.text.secondary })}>
              {searchMethod}
            </Box>
          </div>
          <div className="text-sm mt-1">
            <Box component="span" className="font-medium" sx={(theme) => ({ color: theme.palette.text.primary })}>
              Results:
            </Box>
            <Box component="span" className="ml-2" sx={(theme) => ({ color: theme.palette.text.secondary })}>
              {results.objects.length} results
            </Box>
          </div>
        </Box>
      )}

      {results.objects.length === 0 ? (
        <div className="flex items-center justify-center py-8">
          <div className="text-center">
            <SearchOff sx={(theme) => ({ fontSize: 48, color: theme.palette.text.secondary, mx: "auto" })} />
            <Box component="h3" className="mt-2 text-sm font-medium" sx={(theme) => ({ color: theme.palette.text.primary })}>
              No results found
            </Box>
            <Box component="p" className="mt-1 text-sm" sx={(theme) => ({ color: theme.palette.text.secondary })}>
              Try adjusting your search query or settings.
            </Box>
          </div>
        </div>
      ) : (
        <div className="space-y-4">
          {results.objects.map((result, index) => {
            // Defensive checks for malformed data
            if (!result || typeof result !== "object") {
              return null;
            }

            const resultId = result.uuid || `result-${index}`;
            const isExpanded = expandedResults.has(resultId);
            const { _additional, ...properties } = result.properties || {};

            return (
              <Box
                key={resultId}
                className="border overflow-hidden"
                sx={(theme) => ({ borderColor: theme.palette.divider, borderRadius: theme.radius.card })}
              >
                <Box
                  className="p-4 cursor-pointer transition-colors duration-200"
                  sx={(theme) => ({ "&:hover": { backgroundColor: theme.palette.action.hover } })}
                  onClick={() => toggleExpanded(result.uuid)}
                >
                  <div className="flex items-start justify-between">
                    <div className="flex-1">
                      <div className="flex items-center space-x-2 mb-2">
                        <Box
                          component="span"
                          className="inline-flex items-center px-2 py-1 text-xs font-medium"
                          sx={(theme) => ({
                            backgroundColor: theme.palette.primary[50],
                            color: theme.palette.primary.dark,
                            borderRadius: theme.radius.pill,
                          })}
                        >
                          #{index + 1}
                        </Box>
                        <Box component="span" className="text-sm" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                          ID: {result.uuid}
                        </Box>
                      </div>

                      {/* Show first few properties as preview */}
                      <div className="space-y-1">
                        {properties &&
                          Object.entries(properties)
                            .slice(0, 3)
                            .map(([key, value]) => (
                              <div key={key} className="text-sm">
                                <Box component="span" className="font-medium" sx={(theme) => ({ color: theme.palette.text.primary })}>
                                  {key}:
                                </Box>
                                <Box component="span" className="ml-2" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                                  {formatValue(value)}
                                </Box>
                              </div>
                            ))}
                        {properties && Object.keys(properties).length > 3 && (
                          <Box className="text-sm" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                            +{Object.keys(properties).length - 3} more properties
                          </Box>
                        )}
                      </div>
                    </div>

                    <div className="flex items-center space-x-3">
                      {result.metadata && (result.metadata.distance !== undefined || result.metadata.score !== undefined) && (
                        <div className="text-right">
                          <Box className="text-xs" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                            {getScoreLabel(searchMethod)}
                          </Box>
                          <Box
                            className="text-sm font-medium"
                            sx={(theme) => ({
                              color: getScoreColor(
                                theme,
                                searchMethod === "nearText" ? result.metadata?.distance : result.metadata?.score,
                                searchMethod === "nearText" ? "nearText" : "bm25"
                              ),
                            })}
                          >
                            {(() => {
                              if (searchMethod === "nearText") {
                                return typeof result.metadata?.distance === "number" ? result.metadata.distance.toFixed(4) : "N/A";
                              } else {
                                const score = result.metadata?.score;
                                if (typeof score === "number") {
                                  return score.toFixed(4);
                                } else if (typeof score === "string" && score !== null && score !== undefined) {
                                  return parseFloat(score).toFixed(4);
                                } else {
                                  return "N/A";
                                }
                              }
                            })()}
                          </Box>
                        </div>
                      )}

                      <ExpandMore
                        className={`transition-transform duration-200 ${isExpanded ? "rotate-180" : ""}`}
                        fontSize="small"
                        sx={(theme) => ({ color: theme.palette.text.secondary })}
                      />
                    </div>
                  </div>
                </Box>

                {isExpanded && (
                  <Box className="border-t p-4" sx={(theme) => ({ borderColor: theme.palette.divider, backgroundColor: theme.palette.action.hover })}>
                    <div className="space-y-4">
                      {properties && Object.keys(properties).length > 0 && (
                        <div>
                          <Box component="h4" className="text-sm font-medium mb-2" sx={(theme) => ({ color: theme.palette.text.primary })}>
                            Properties
                          </Box>
                          <Box
                            className="border p-3"
                            sx={(theme) => ({
                              backgroundColor: theme.palette.background.paper,
                              borderColor: theme.palette.divider,
                              borderRadius: theme.radius.control,
                            })}
                          >
                            <Box component="pre" className="text-xs overflow-x-auto" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                              {JSON.stringify(properties, null, 2)}
                            </Box>
                          </Box>
                        </div>
                      )}

                      {result.metadata && (
                        <div>
                          <Box component="h4" className="text-sm font-medium mb-2" sx={(theme) => ({ color: theme.palette.text.primary })}>
                            Metadata
                          </Box>
                          <Box
                            className="border p-3"
                            sx={(theme) => ({
                              backgroundColor: theme.palette.background.paper,
                              borderColor: theme.palette.divider,
                              borderRadius: theme.radius.control,
                            })}
                          >
                            <div className="space-y-2 text-sm">
                              {result.metadata.distance !== undefined && (
                                <div className="flex justify-between">
                                  <Box component="span" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                                    Distance:
                                  </Box>
                                  <Box
                                    component="span"
                                    className="font-medium"
                                    sx={(theme) => ({ color: getScoreColor(theme, result.metadata?.distance, "nearText") })}
                                  >
                                    {typeof result.metadata.distance === "number"
                                      ? result.metadata.distance.toFixed(6)
                                      : (result.metadata.distance ?? "N/A")}
                                  </Box>
                                </div>
                              )}
                              {result.metadata.certainty !== undefined && result.metadata.certainty !== null && (
                                <div className="flex justify-between">
                                  <Box component="span" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                                    Certainty:
                                  </Box>
                                  <Box
                                    component="span"
                                    className="font-medium"
                                    sx={(theme) => ({ color: getScoreColor(theme, 1 - (result.metadata?.certainty || 0), "nearText") })}
                                  >
                                    {typeof result.metadata.certainty === "number" ? result.metadata.certainty.toFixed(6) : "N/A"}
                                  </Box>
                                </div>
                              )}
                              {result.metadata.score !== undefined && result.metadata.score !== null && result.metadata.score !== 0 && (
                                <div className="flex justify-between">
                                  <Box component="span" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                                    Score:
                                  </Box>
                                  <Box
                                    component="span"
                                    className="font-medium"
                                    sx={(theme) => ({ color: getScoreColor(theme, result.metadata?.score, "bm25") })}
                                  >
                                    {(() => {
                                      const score = result.metadata.score;
                                      if (typeof score === "number") {
                                        return score.toFixed(6);
                                      } else if (typeof score === "string" && score !== null && score !== undefined) {
                                        return parseFloat(score).toFixed(6);
                                      } else {
                                        return "N/A";
                                      }
                                    })()}
                                  </Box>
                                </div>
                              )}
                              {result.metadata.explain_score && (
                                <div>
                                  <Box component="span" sx={(theme) => ({ color: theme.palette.text.secondary })}>
                                    Explain Score:
                                  </Box>
                                  <Box
                                    className="mt-1 text-xs p-2"
                                    sx={(theme) => ({
                                      color: theme.palette.text.secondary,
                                      backgroundColor: theme.palette.action.hover,
                                      borderRadius: theme.radius.control,
                                    })}
                                  >
                                    {result.metadata.explain_score}
                                  </Box>
                                </div>
                              )}
                            </div>
                          </Box>
                        </div>
                      )}

                      <VectorEmbeddingDisplay vector={result.vector} />
                    </div>
                  </Box>
                )}
              </Box>
            );
          })}
        </div>
      )}
    </Box>
  );
});
