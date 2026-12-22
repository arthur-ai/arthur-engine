import type { ChoiceOption, CreateEvalRequest, ModelProvider } from "@/lib/api-client/api-client";

export type OutputFormat = NonNullable<CreateEvalRequest["output_format"]>;
export type OutputFormatType = OutputFormat["type"];

export const MIN_SCORE_LEVELS = 2;
export const MAX_SCORE_LEVELS = 10;
export const DEFAULT_PASS_THRESHOLD = 0.5;

// Only ScaleDown decisions judges take an output format other than plain binary.
// The judge model picker lists only judge-capable models, so for ScaleDown that is decisions.
export const takesOutputFormat = (provider: ModelProvider | ""): boolean => provider === "scaledown";

export const defaultOutputFormat = (type: OutputFormatType): OutputFormat => {
  switch (type) {
    case "choice":
      return {
        type: "choice",
        options: [
          { name: "", description: "", passes: true },
          { name: "", description: "", passes: false },
        ],
      };
    case "score":
      return { type: "score", levels: ["", "", ""], pass_threshold: 1 };
    default:
      return { type: "binary", pass_threshold: DEFAULT_PASS_THRESHOLD };
  }
};

const choiceOptionsError = (options: ChoiceOption[]): string | null => {
  if (options.length < 2) return "Add at least two options.";
  if (options.some((option) => !option.name.trim() || !option.description.trim())) return "Every option needs a name and a description.";
  const names = options.map((option) => option.name.trim());
  if (new Set(names).size !== names.length) return "Option names must be unique.";
  if (options.every((option) => option.passes) || !options.some((option) => option.passes)) return "At least one option must pass and one must fail.";
  return null;
};

/** Mirrors the backend's validation, so the form can say what's wrong before saving. */
export const outputFormatError = (format: OutputFormat): string | null => {
  if (format.type === "choice") return choiceOptionsError(format.options);
  if (format.type === "score") {
    if (format.levels.length < MIN_SCORE_LEVELS || format.levels.length > MAX_SCORE_LEVELS) {
      return `Use between ${MIN_SCORE_LEVELS} and ${MAX_SCORE_LEVELS} levels.`;
    }
    if (format.levels.some((level) => !level.trim())) return "Every level needs a description.";
    const highest = format.levels.length - 1;
    if (!(format.pass_threshold >= 0 && format.pass_threshold <= highest)) return `The pass threshold must be between 0 and ${highest}.`;
    return null;
  }
  const threshold = format.pass_threshold ?? DEFAULT_PASS_THRESHOLD;
  if (!(threshold >= 0 && threshold <= 1)) return "The pass threshold must be between 0 and 1.";
  return null;
};

/** One line saying what the judge decides and when it passes. */
export const outputFormatSummary = (format: OutputFormat): string => {
  if (format.type === "choice") {
    return `Choice of ${format.options.map((option) => `${option.name} (${option.passes ? "passes" : "fails"})`).join(", ")}`;
  }
  if (format.type === "score") {
    return `Score from 0 (${format.levels[0]}) to ${format.levels.length - 1} (${format.levels[format.levels.length - 1]}), passes at ${format.pass_threshold} or above`;
  }
  return `Yes / no, passes at ${format.pass_threshold ?? DEFAULT_PASS_THRESHOLD} or above`;
};

/** The output format to send: trimmed, and only for models that take one. */
export const outputFormatForRequest = (provider: ModelProvider | "", format: OutputFormat): CreateEvalRequest["output_format"] => {
  if (!takesOutputFormat(provider)) return undefined;
  if (format.type === "choice") {
    return {
      type: "choice",
      options: format.options.map((option) => ({ ...option, name: option.name.trim(), description: option.description.trim() })),
    };
  }
  if (format.type === "score") {
    return { ...format, levels: format.levels.map((level) => level.trim()) };
  }
  return format;
};
