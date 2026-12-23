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

testRule("no-shape-literals", {
  valid: [
    'const sx = { borderRadius: 0, borderTopLeftRadius: "50%", borderBottomRightRadius: "inherit" };',
    "const sx = { borderRadius: on ? theme.radius.card : 0 };",
    "const sx = { borderRadius: `${theme.radius.card} ${theme.radius.card} 0 0` };",
    'const sx = { boxShadow: on ? 2 : "none" };',
    "const sx = { boxShadow: theme.shadow.glow.small(alpha(color, 0.2)) };",
    "const chart = { outerRadius: 80 };",
    '<Skeleton variant="rounded" />;',
    '<div className="flex shadow-none rounded-none drop-shadow-hint" />;',
  ],
  invalid: [
    "const sx = { borderRadius: 2 };",
    'const sx = { borderRadius: "8px" };',
    'const sx = { borderRadius: "0 0 8px 8px" };',
    "const sx = { borderTopLeftRadius: 0.5 };",
    "const sx = { borderRadius: on ? 4 : 0 };",
    "const sx = { borderRadius: { xs: 0, sm: 3 } };",
    "const sx = { borderRadius: theme.spacing(1) };",
    "const sx = { borderRadius: `${theme.spacing(1)} 0` };",
    'const sx = { boxShadow: "0 1px 2px black" };',
    "const sx = { boxShadow: (theme) => `0 0 0 2px ${theme.palette.primary.main}` };",
    '<div className="p-2 rounded" />;',
    '<div className="rounded-md! p-2" />;',
    '<div className="p-2 rounded-[2px]" />;',
    '<div className="shadow" />;',
    "<div className={`${layout} hover:shadow-sm`} />;",
    'cn("p-2", "rounded-lg");',
  ],
});
