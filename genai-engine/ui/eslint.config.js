import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import tseslint from "typescript-eslint";
import importPlugin from "eslint-plugin-import-x";
import pluginQuery from "@tanstack/eslint-plugin-query";
import { defineConfig, globalIgnores } from "eslint/config";
import prettier from "eslint-config-prettier";

import themePlugin from "./eslint/theme-plugin.js";

const NAMED_COLORS = "white|black|gray|grey|red|orange|yellow|green|teal|blue|purple|pink";
const TAILWIND_COLORS =
  "slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose";
const TAILWIND_COLOR_UTILITIES =
  "bg|text|border(-[trblxyse])?|outline|ring|shadow|divide|fill|stroke|from|via|to|accent|caret|decoration|placeholder";

const restrictStrings = (pattern, message) =>
  [`Literal[value=/${pattern}/]`, `TemplateElement[value.raw=/${pattern}/]`].map((selector) => ({ selector, message }));

// Colors and fonts come from src/theme/tokens.ts through the theme, so light and dark mode stay in one place.
const HARDCODED_STYLES = [
  ...restrictStrings(
    "#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\\b|\\b(rgb|hsl)a?\\(|var\\(--color-",
    'Use a theme color instead, e.g. "text.secondary", "primary.50" or alpha(theme.palette.primary.main, 0.1).'
  ),
  {
    selector: `:matches(Property[key.name=/color|background|fill|stroke/i], JSXAttribute[name.name=/color|fill|stroke/i]) Literal[value=/^(${NAMED_COLORS})$/]`,
    message: 'Use a theme color instead of a named one, e.g. "common.white" or "primary.contrastText".',
  },
  ...restrictStrings(
    `(^|[\\s:])(${TAILWIND_COLOR_UTILITIES})-((${TAILWIND_COLORS})-[0-9]|(white|black)\\b)`,
    "Tailwind is for layout only. Set colors through `sx` with theme keys."
  ),
  ...restrictStrings("\\bmonospace\\b", 'Use fontFamily: "fontFamilyMonospace" from the theme.'),
];

export default defineConfig([
  globalIgnores(["dist", ".pnp.*", ".yarn"]),
  ...pluginQuery.configs["flat/recommended"],
  {
    files: ["**/*.{ts,tsx}"],
    extends: [js.configs.recommended, tseslint.configs.recommended, reactRefresh.configs.vite, prettier],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    plugins: {
      "import-x": importPlugin,
      theme: themePlugin,
      // eslint-plugin-react-hooks v7 moved its flat configs under `configs.flat`, so
      // `configs["recommended-latest"]` is now an eslintrc-style config that flat config
      // rejects. Register the plugin directly instead.
      "react-hooks": reactHooks,
    },
    rules: {
      // v7's recommended set additionally turns on the React Compiler rules; keep
      // enforcing the two hook rules this project already linted with and adopt the rest
      // as a separate change.
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "warn",
      "react-refresh/only-export-components": "off",
      "@typescript-eslint/no-unused-vars": [
        "error",
        {
          argsIgnorePattern: "^_",
          varsIgnorePattern: "^_",
          caughtErrorsIgnorePattern: "^_",
        },
      ],
      "import-x/order": [
        "error",
        {
          groups: [
            "builtin", // Node built-in modules
            "external", // npm packages
            "internal", // Internal modules (if you have any)
            "parent", // Parent directory imports
            "sibling", // Same directory imports
            "index", // Index file imports
          ],
          "newlines-between": "always",
          alphabetize: {
            order: "asc",
            caseInsensitive: true,
          },
        },
      ],
    },
  },
  {
    files: ["src/**/*.{ts,tsx}"],
    ignores: [
      "**/*.test.{ts,tsx}",
      "src/lib/api-client/**",
      // Where the values are defined.
      "src/theme/tokens.ts",
      // Artwork with fixed colors, the same in light and dark mode.
      "src/components/common/ArthurLogo.tsx",
      "src/features/task-tour/components/arthur-seal/**",
      "src/features/task-tour/components/CertificateDialog.tsx",
    ],
    rules: {
      "theme/no-shape-literals": "error",
      "theme/no-typography-palette-path": "error",
      "no-restricted-syntax": ["error", ...HARDCODED_STYLES],
    },
  },
]);
