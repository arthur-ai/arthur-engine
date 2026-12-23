/** Lint rules that keep styling in the theme (CLAUDE.md, "MUI styling"). A deliberate exception disables the one rule it breaks, with a reason. */

const PALETTE_PATH = /^(primary|secondary|error|warning|info|success|text|background|action|common|grey|metrics)\.\w/;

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
    "no-shape-literals": noShapeLiterals,
    "no-typography-palette-path": noTypographyPalettePath,
  },
};
