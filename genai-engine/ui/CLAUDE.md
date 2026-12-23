# GenAI Engine UI

React 19 + TypeScript + Vite SPA for the GenAI Engine (tasks, prompts, datasets, traces). MUI is the component library; TanStack Query/Form/Table for data, Zustand for client state, nuqs for URL state, Zod v4 for validation, Yarn 4.

## Commands

```bash
yarn dev                  # dev server
yarn check                # type-check + lint + format:check — required before committing, CI enforced
yarn format               # auto-fix formatting
yarn test:run             # vitest — also CI enforced, in the same job as yarn check
yarn generate-api:clean   # regenerate API client after backend OpenAPI spec changes
```

## API client & data fetching

- `src/lib/api-client/` is generated from the backend OpenAPI spec — never hand-edit it; regenerate. Import backend types from it instead of re-declaring them (derive with `Pick<>` etc.).
- Fetch with `useApiQuery` and mutate with `useApiMutation` (`src/hooks/`) — the mutation hook takes `invalidateQueries` and handles cache invalidation. Query keys come from the central `queryKeys` object in [src/lib/queryKeys.ts](src/lib/queryKeys.ts).
- Never fetch in a raw `useEffect`; more generally, prefer values derived during render over effects and extra state.

## Forms (TanStack Form + Zod v4)

Custom typed wrappers live in [src/components/traces/components/filtering/hooks/form.tsx](src/components/traces/components/filtering/hooks/form.tsx): `useAppForm(options)` creates the form, `form.AppField name="path"` renders typed fields, `form.Subscribe` / `useStore(form.store, selector)` for reactive reads.

- Prefer `withForm({ ...formOpts, props?, render })` over `withFieldGroup` for sub-components that display validation errors — `withFieldGroup` error types resolve to `never` (no `.message`). Use named render functions to satisfy ESLint hook rules.
- Zod v4 custom messages use `{ error: "..." }`, not `{ message: "..." }`; target a nested field on `.refine()` with `path: ["field"]`.
- Form-level validators (`parseValuesWithSchema`) propagate field errors to `field.state.meta.errors`, but `resetField()` does NOT clear them — clear explicitly:
  ```tsx
  form.setFieldMeta(path, (prev) => ({ ...prev, errorMap: { ...prev.errorMap, onSubmit: undefined } }));
  ```
- `form.state.isDirty` is persistent — stays true once any field changed, even if reverted.
- Multi-step forms track the step in a `section` field: forward navigation uses `form.handleSubmit()` (validates), back sets `form.setFieldValue("section", prev)` (skips validation).

## MUI styling (mandatory)

- Always use MUI components — never plain HTML (`<button>`, `<table>`, custom modals, `<div>` layout) when an MUI equivalent exists, and don't add UI libraries that duplicate MUI.
- Style via the `sx` prop — no inline `style={{}}`, no raw hex/rgb values. Read the theme in one callback around the whole object, `sx={(theme) => ({ color: theme.palette.text.secondary })}`, never with a string path (`"text.secondary"`) or a callback per property: TypeScript checks `theme.palette`, while `sx` silently drops a path the theme doesn't define (`"primary.100"`).
- Typography's own `color` prop takes only a palette name (`"error"`, `"textSecondary"`); MUI 9 ignores a path there. Use `sx` for anything else.
- A lookup map of colors holds functions, `Record<Status, (theme: Theme) => string>`. A component that merges a caller's `sx` with its own uses `toSxArray` from [src/utils/sx.ts](src/utils/sx.ts).
- Tinted surfaces use `theme.palette.<color>[50]` with a `[200]` border, and code/ids use `theme.typography.fontFamilyMonospace`; both come from [src/theme/tokens.ts](src/theme/tokens.ts), through [mui-theme.ts](src/theme/mui-theme.ts).
- Corners come from `theme.radius` (`mark`, `control`, `callout`, `card`, `panel`, `pill`; a circle is `"50%"`) and shadows from an MUI elevation (`boxShadow: 3`) or `theme.shadow`.
- The rules in [eslint/theme-plugin.js](eslint/theme-plugin.js) enforce this, and reject hardcoded colors and fonts and Tailwind colors; the few fixed-color artwork files are listed in [eslint.config.js](eslint.config.js).
- Component tests import `render` from `@/test/render`, which provides the theme.
- Tailwind is only for supplementary layout utilities (flex, spacing); never for colors, typography, corners or shadows.
- Conventions: buttons `variant="contained"`/`outlined`/`text` for primary/secondary/tertiary; `variant="filled"` TextFields; icons from `@mui/icons-material`; `<Alert>` for inline messages, notistack's `enqueueSnackbar` for toasts.

## Misc gotchas

- Currency display: API costs are always USD. `useDisplaySettings()` provides `currency`, a `DisplayCurrency` (code plus the rate from USD, from `GET /api/v2/display-settings`; the code is set by the `CURRENCY_DEFAULT_CURRENCY` env var). Format costs with `formatCost(amountUsd, currency)` from `@arthur/shared-components`, which converts them; never convert on the backend.
- The auth token lives in localStorage, managed by `AuthContext`.
- Keep `/@arthur\//` in `test.server.deps.inline` (vitest.config.ts) — `@arthur/*` packages ship ESM with extensionless relative imports that Vitest's resolver can't handle otherwise.

## Dependency cooldown

`npmMinimalAgeGate: 3d` in `.yarnrc.yml` refuses any version published less than 3 days ago, so a compromised release (usually yanked within hours) is never resolved. Renovate enforces the same window repo-wide via `minimumReleaseAge` in [renovate.json](../../renovate.json) — that only gates Renovate PRs, this gates every local `yarn add`.

- The gate applies at **resolution** time only. `yarn install --immutable` replays locked resolutions and never consults it, so CI and existing lockfile entries are unaffected — only `yarn add`, `yarn up`, and Renovate bumps are.
- A pinned request that is too fresh fails with `YN0016: All versions satisfying "<range>" are quarantined`. An unpinned `yarn add` silently resolves to the newest version older than 3 days instead.
- `npmPreapprovedPackages: ["@arthur/*"]` exempts first-party packages (`@arthur/shared-components` resolves from the GitLab registry, not `workspace:*`). They carry no third-party supply-chain risk, and GitLab's npm registry may omit per-version publish times — a missing timestamp is treated as quarantined, so without the exemption a bump could be blocked indefinitely. Mirrors the first-party rule in `renovate.json` and `exclude-newer-package` in the `pyproject.toml` files.
- To land something genuinely urgent, add it to `npmPreapprovedPackages` (glob patterns allowed) rather than lowering the gate.
- **Never put comments in `.yarnrc.yml`** — Yarn rewrites that file and strips them on `yarn config set` / `yarn set version`. Document here instead.
