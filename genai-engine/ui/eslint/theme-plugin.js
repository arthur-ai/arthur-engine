/** Lint rules that keep styling in the theme (CLAUDE.md, "MUI styling"). A deliberate exception disables the one rule it breaks, with a reason. */

const PALETTE_PATH = /^(primary|secondary|error|warning|info|success|text|background|action|common|grey|metrics)\.\w/;
const EXACT_PALETTE_PATH =
  /^((primary|secondary|error|warning|info|success)\.(main|light|dark|contrastText|50|200)|text\.(primary|secondary|disabled)|background\.(paper|default)|common\.(white|black)|action\.(active|hover|selected|disabled|disabledBackground|focus)|grey\.(50|[1-9]00))$/;
const COLOR_KEY = /^(color|bgcolor|background|backgroundColor|fill|stroke|outlineColor|caretColor|border(Top|Right|Bottom|Left)?Color)$/;
const COLOR_LITERAL = /#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b|\b(rgb|hsl)a?\(|\boklch\(|var\(--color-/;
const NAMED_COLORS = /^(white|black|gray|grey|red|orange|yellow|green|teal|blue|purple|pink)$/;
const TAILWIND_COLOR =
  /(^|[\s:])(bg|text|border(-[trblxyse])?|outline|ring|shadow|divide|fill|stroke|from|via|to|accent|caret|decoration|placeholder)-((slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-[0-9]|(white|black)\b)/;

/** A rule that reports every node matching one of the `[selector, message]` pairs. */
const selectorRule = (description, reports) => ({
  meta: { type: "problem", docs: { description }, schema: [] },
  create: (context) => Object.fromEntries(reports.map(([selector, message]) => [selector, (node) => context.report({ node, message })])),
});

/** Selects the string literals and template parts that match `pattern`. */
const strings = (pattern) => `:matches(Literal[value=${pattern}], TemplateElement[value.raw=${pattern}])`;

const noColorLiterals = selectorRule("Disallow colors set outside the theme.", [
  [strings(COLOR_LITERAL), "Read the color from the theme, e.g. `theme.palette.primary[50]` or `alpha(theme.palette.primary.main, 0.1)`."],
  [
    `:matches(Property[key.name=/color|background|fill|stroke/i], JSXAttribute[name.name=/color|fill|stroke/i]) Literal[value=${NAMED_COLORS}]`,
    "Use a theme color instead of a named one, e.g. `theme.palette.common.white` or `theme.palette.primary.contrastText`.",
  ],
]);

const noTailwindColors = selectorRule("Disallow Tailwind color classes.", [
  [strings(TAILWIND_COLOR), "Tailwind is for layout only. Set colors through `sx` with `theme.palette`."],
]);

const isTypographyColor = (attribute) =>
  attribute?.type === "JSXAttribute" && attribute.name.name === "color" && /(Typography|^DialogContentText)$/.test(attribute.parent.name.name);

const noPalettePaths = {
  meta: { type: "problem", docs: { description: "Disallow palette path strings, which are untyped." }, schema: [] },
  create: (context) => {
    const report = (node) => {
      // Typography's `color` has its own rule.
      if (context.sourceCode.getAncestors(node).some(isTypographyColor)) return;
      context.report({
        node,
        message: "A palette path string is untyped, so a typo renders nothing. Use sx={(theme) => ({ color: theme.palette.text.secondary })}.",
      });
    };

    return {
      [`:matches(Property[key.name=${COLOR_KEY}] Literal[value=${PALETTE_PATH}], Property[key.name=${COLOR_KEY}] Literal[value='divider'], Literal[value=${EXACT_PALETTE_PATH}])`]:
        report,
      // `${color}.main`, `metrics.${metric}.50`
      "TemplateLiteral[expressions.length>0]": (node) => {
        const text = node.quasis.map((quasi) => quasi.value.raw).join("x");
        if (PALETTE_PATH.test(text) || /^x\.(main|light|dark|contrastText|50|200)$/.test(text)) report(node);
      },
    };
  },
};

const singleSxCallback = selectorRule("Require one theme callback around the whole `sx` object.", [
  [
    ":matches(JSXAttribute[name.name=/^(sx|\\w+Sx)$/], Property[key.name=/^(sx|\\w+Sx)$/], VariableDeclarator[id.name=/^(sx|\\w+Sx)$/]) Property > :matches(ArrowFunctionExpression, FunctionExpression).value",
    "Read the theme in one callback around the whole object, sx={(theme) => ({ … })}, not in a callback per property.",
  ],
]);

const nameOf = (key) => key.name ?? key.value;

const findVariable = (scope, name) => {
  for (let current = scope; current; current = current.upper) {
    const variable = current.set.get(name);
    if (variable) return variable;
  }
};

/**
 * The nodes an expression can evaluate to: a condition's branches, and what a variable, a lookup map or a helper defined in
 * the same file holds.
 */
const resolveValues = (context, node, seen = new Set()) => {
  if (!node || seen.has(node)) return [];
  seen.add(node);
  const resolve = (next) => resolveValues(context, next, seen);
  const definitionOf = (identifier) => findVariable(context.sourceCode.getScope(identifier), identifier.name)?.defs[0]?.node;

  switch (node.type) {
    case "JSXExpressionContainer":
    case "TSAsExpression":
    case "TSSatisfiesExpression":
    case "TSNonNullExpression":
      return resolve(node.expression);
    case "ConditionalExpression":
      return [node.consequent, node.alternate].flatMap(resolve);
    case "LogicalExpression":
      return [node.left, node.right].flatMap(resolve);
    case "ObjectExpression":
      return node.properties.flatMap((property) => resolve(property.value));
    case "Identifier": {
      const variable = findVariable(context.sourceCode.getScope(node), node.name);
      const writes = variable?.references.map((reference) => reference.writeExpr) ?? [];
      return writes.flatMap(resolve);
    }
    case "MemberExpression":
      return node.object.type === "Identifier" ? resolve(node.object) : [];
    case "CallExpression": {
      const definition = node.callee.type === "Identifier" ? definitionOf(node.callee) : undefined;
      const helper = definition?.type === "VariableDeclarator" ? definition.init : definition;
      return returnsOf(helper?.body).flatMap(resolve);
    }
    default:
      return [node];
  }
};

/** The expressions a function body returns, not counting functions nested in it. */
const returnsOf = (body) => {
  if (!body) return [];
  switch (body.type) {
    case "BlockStatement":
      return body.body.flatMap(returnsOf);
    case "IfStatement":
      return [body.consequent, body.alternate].flatMap(returnsOf);
    case "SwitchStatement":
      return body.cases.flatMap((branch) => branch.consequent.flatMap(returnsOf));
    case "ReturnStatement":
      return body.argument ? [body.argument] : [];
    default:
      return /Statement$|Declaration$/.test(body.type) ? [] : [body];
  }
};

const noTypographyPalettePath = {
  meta: { type: "problem", docs: { description: "Disallow a palette path in Typography's `color`, which MUI 9 ignores." }, schema: [] },
  create: (context) => {
    const check = (node, value) => {
      const isPath = ({ type, value }) => type === "Literal" && PALETTE_PATH.test(value);
      if (!resolveValues(context, value).some(isPath)) return;
      context.report({
        node,
        message:
          'Typography silently ignores a palette path in `color` since MUI 9. Set it in `sx`, or use a palette key such as color="error" or color="textSecondary".',
      });
    };

    return {
      "JSXOpeningElement[name.name=/(Typography|^DialogContentText)$/] > JSXAttribute[name.name='color']": (node) => check(node, node.value),
      // slotProps={{ typography: { color } }}
      Property: (node) => {
        if (nameOf(node.key) !== "typography" || node.value.type !== "ObjectExpression") return;
        node.value.properties
          .filter((property) => property.type === "Property" && nameOf(property.key) === "color")
          .forEach((property) => check(property, property.value));
      },
    };
  },
};

/** The expressions a property's value can end in: a condition's branches, each breakpoint of `{ xs: … }`, an arrow's body. */
const valuesOf = (node) => {
  switch (node.type) {
    case "ConditionalExpression":
      return [node.consequent, node.alternate].flatMap(valuesOf);
    case "LogicalExpression":
      return [node.left, node.right].flatMap(valuesOf);
    case "ObjectExpression":
      return node.properties.filter((property) => property.type === "Property").flatMap((property) => valuesOf(property.value));
    case "ArrowFunctionExpression":
      return valuesOf(node.body);
    default:
      return [node];
  }
};

/** Reports the values of the properties named `key` for which `isLiteral` is true. */
const valueReporter = (context, key, isLiteral, message) => (property) => {
  if (!key.test(nameOf(property.key))) return;
  valuesOf(property.value)
    .filter(isLiteral)
    .forEach((node) => context.report({ node, message }));
};

const noFontLiterals = {
  meta: { type: "problem", docs: { description: "Disallow font families set outside the theme." }, schema: [] },
  create: (context) => {
    const message = "Read the font from the theme: `theme.typography.fontFamilyMonospace`.";

    return {
      Property: valueReporter(
        context,
        /^fontFamily$/,
        (node) => node.type === "TemplateLiteral" || (typeof node.value === "string" && node.value !== "inherit"),
        message
      ),
      // In a `font` shorthand, an inline style or a variable.
      [`:not(Property[key.name='fontFamily']) > ${strings(/\bmonospace\b/)}`]: (node) => context.report({ node, message }),
    };
  },
};

const LENGTH = /\d(px|rem|em)\b/;
const TAILWIND_SHAPE = /(^|[\s:])(rounded|shadow)(-(?!none)[\w[-][^\s]*)?!?(?=\s|$)/;

const hasLength = (node) =>
  node.type === "TemplateLiteral"
    ? node.quasis.some((quasi) => LENGTH.test(quasi.value.raw))
    : typeof node.value === "string" && LENGTH.test(node.value);
const isNonZeroNumber = (node) => node.type === "Literal" && node.value !== null && Number(node.value) > 0;
const isSpacingCall = (node) => node.type === "CallExpression" && node.callee.property?.name === "spacing";

const noShapeLiterals = {
  meta: { type: "problem", docs: { description: "Disallow corners and shadows set outside the theme." }, schema: [] },
  create: (context) => {
    // `0`, "50%" (a circle) and "inherit" are fine.
    const checkRadius = valueReporter(
      context,
      /^border\w*Radius$/,
      (node) => hasLength(node) || isNonZeroNumber(node) || [node, ...(node.expressions ?? [])].some(isSpacingCall),
      "Use a corner from the theme, e.g. `theme.radius.card` (mark, control, callout, card, panel, pill)."
    );
    // "none" and an elevation number are fine.
    const checkShadow = valueReporter(
      context,
      /^(box|text)Shadow$/,
      hasLength,
      "Use a theme elevation (`boxShadow: 3`) or a named shadow, e.g. `theme.shadow.subtle`."
    );
    const checkClasses = (node) => {
      if (!TAILWIND_SHAPE.test(node.type === "TemplateElement" ? node.value.raw : node.value)) return;
      context.report({ node, message: "Tailwind is for layout only. Set corners and shadows through `sx` with `theme.radius` and `theme.shadow`." });
    };

    return {
      Property: (node) => {
        checkRadius(node);
        checkShadow(node);
      },
      ":matches(JSXAttribute[name.name=/^(className|\\w+ClassName)$/], CallExpression[callee.name=/^(cn|clsx|twMerge)$/]) :matches(Literal, TemplateElement)":
        checkClasses,
    };
  },
};

export default {
  rules: {
    "no-color-literals": noColorLiterals,
    "no-font-literals": noFontLiterals,
    "no-palette-paths": noPalettePaths,
    "no-shape-literals": noShapeLiterals,
    "no-tailwind-colors": noTailwindColors,
    "no-typography-palette-path": noTypographyPalettePath,
    "single-sx-callback": singleSxCallback,
  },
};
