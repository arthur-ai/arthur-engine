import { RuleTester } from "eslint";
import tseslint from "typescript-eslint";
import { describe, it } from "vitest";

import themePlugin from "./theme-plugin.js";

RuleTester.describe = describe;
RuleTester.it = it;

const ruleTester = new RuleTester({
  languageOptions: { parser: tseslint.parser, parserOptions: { ecmaFeatures: { jsx: true } } },
});

/** Each `invalid` snippet must be reported exactly once. */
const testRule = (name, { valid, invalid }) =>
  ruleTester.run(name, themePlugin.rules[name], { valid, invalid: invalid.map((code) => ({ code, errors: 1 })) });

testRule("no-typography-palette-path", {
  valid: [
    '<Typography color="textSecondary" />;',
    '<Typography color={failed ? "error" : "textSecondary"} />;',
    '<Typography sx={{ color: "text.secondary" }} />;',
    '<Icon color="text.secondary" />;',
    '<Typography color={status === "text.secondary" ? "error" : undefined} />;',
    "<Typography color={color} />;",
    "const slotProps = { typography: { color: 'textPrimary' } };",
  ],
  invalid: [
    '<Typography color="text.secondary" />;',
    '<StyledTypography color="error.main" />;',
    '<DialogContentText color="error.main" />;',
    '<Typography color={failed ? "error.main" : "textSecondary"} />;',
    '<Typography color={color ?? "text.secondary"} />;',
    'const color = failed ? "error.main" : "primary"; <Typography color={color} />;',
    'let color = "primary"; if (failed) color = "error.main"; <Typography color={color} />;',
    'const COLORS = { failed: "error.main" }; <Typography color={COLORS[status]} />;',
    'const colorOf = (status) => { if (status) return "error.main"; return "primary"; }; <Typography color={colorOf(status)} />;',
    'function colorOf() { return "error.main"; } <Typography color={colorOf()} />;',
    "const slotProps = { typography: { color: 'text.primary' } };",
  ],
});
