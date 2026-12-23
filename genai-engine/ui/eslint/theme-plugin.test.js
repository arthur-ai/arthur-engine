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

testRule("no-color-literals", {
  valid: [
    "const sx = { color: theme.palette.text.primary };",
    'const sx = { color: "inherit", backgroundColor: "transparent" };',
    'const label = "white";',
    'const anchor = "/docs#section";',
  ],
  invalid: [
    'const sx = { color: "#fff" };',
    'const border = "1px solid #ECECEC";',
    'const color = "rgba(0, 0, 0, 0.5)";',
    'const color = "oklch(98% 0.02 102)";',
    'const color = "var(--color-gray-500)";',
    "const shadow = `0 0 0 ${width} hsl(0 0% 0%)`;",
    'const sx = { backgroundColor: "white" };',
    'const sx = { color: on ? "red" : undefined };',
    '<path fill="#D9D9D9" />;',
    '<path fill="black" />;',
    '<path stroke={on ? "red" : undefined} />;',
  ],
});

testRule("no-tailwind-colors", {
  valid: ['<div className="flex text-sm border border-b bg-clip-text" />;'],
  invalid: ['<div className="text-gray-500" />;', '<div className="p-2 hover:bg-white" />;', "const cls = `border-t-red-200 ${size}`;"],
});

testRule("no-font-literals", {
  valid: ["const sx = { fontFamily: theme.typography.fontFamilyMonospace };", 'const sx = { fontFamily: "inherit", font: "inherit" };'],
  invalid: [
    'const sx = { fontFamily: "Inter" };',
    'const sx = { "fontFamily": "Inter" };',
    'const sx = { fontFamily: "monospace" };',
    'const sx = { fontFamily: "fontFamilyMonospace" };',
    'const sx = { fontFamily: mono ? "Geist Mono" : font };',
    "const sx = { fontFamily: `${font}, serif` };",
    'const sx = { font: "12px monospace" };',
  ],
});

testRule("no-palette-paths", {
  valid: [
    "const sx = { color: theme.palette.text.secondary };",
    'const key = "text.unknown";',
    '<Button color="primary" />;',
    '<Typography color={failed ? "error.main" : undefined} />;',
    "const file = `${name}.png`;",
  ],
  invalid: [
    'const sx = { color: "text.secondary" };',
    'const sx = { borderColor: "divider" };',
    'const sx = { color: "primary.100" };',
    'const sx = { bgcolor: selected ? "primary.50" : undefined };',
    'const color = () => "error.main";',
    'const COLORS = { failed: "grey.800" };',
    '<Icon color="text.disabled" />;',
    "const color = `${status}.main`;",
    "const sx = { bgcolor: `metrics.${metric}.50` };",
  ],
});

testRule("single-sx-callback", {
  valid: [
    "<Box sx={(theme) => ({ color: theme.palette.text.primary })} />;",
    "<Box sx={{ mt: 1 }} />;",
    "<Box sx={[{ mt: 1 }, (theme) => ({ color: theme.palette.text.primary })]} />;",
    "const options = { onClick: () => run() };",
    "const cardSx = (theme) => ({ color: theme.palette.text.primary });",
  ],
  invalid: [
    "<Box sx={{ color: (theme) => theme.palette.text.primary }} />;",
    '<Box sx={{ "&:hover": { color: (theme) => theme.palette.text.primary } }} />;',
    "<EditableTitle typographySx={{ color: (theme) => theme.palette.text.primary }} />;",
    "const slotProps = { paper: { sx: { zIndex: (theme) => theme.zIndex.fab } } };",
    "const cardSx = { color: (theme) => theme.palette.text.primary };",
  ],
});
