# Standalone Agent Discovery

The ML Engine can run as a single-container agent discovery runner: it scans the
discovery sources named in a config file on an interval and sends every agent it finds
to a SIEM, a webhook or a CSV file. In this mode it talks to no Arthur Platform and no GenAI Engine.

- [Turning it on](#turning-it-on)
- [The config file](#the-config-file)
  - [Supplying secrets](#supplying-secrets)
  - [Sources](#sources)
  - [Destination](#destination)
- [What the destination receives](#what-the-destination-receives)
- [Running it](#running-it)
- [How scans are scheduled](#how-scans-are-scheduled)
- [Changing the config while it runs](#changing-the-config-while-it-runs)
- [Asking for a scan now](#asking-for-a-scan-now)

## Turning it on

Set `ML_ENGINE_DISCOVERY_CONFIG` to the config file's path. That is the whole switch:

| `ML_ENGINE_DISCOVERY_CONFIG` | What the engine does |
|---|---|
| unset or empty | Polls the Arthur Platform for jobs, as it always has |
| set, file has `enabled: true` (the default) | Runs standalone discovery from the file |
| set, file has `enabled: false` | Polls the Arthur Platform; the rest of the file is not read |

A file that cannot be used stops the container at startup with a message naming what is
wrong. It never falls back to the Platform, and no error message quotes a value from the
file.

## The config file

```yaml
version: 1
enabled: true

schedule:
  interval: 6h              # 90s, 15m, 6h, 1d, or a number of seconds; at least 1m
  run_on_start: true        # scan once at startup instead of waiting one interval
  max_concurrent_scans: 2   # (source, config) pairs scanned at once
  scan_timeout: 6h          # default 6h, at least 1m; a longer run gives up its slot

sources:
  - name: vertex-prod
    vendor: gcp_vertex
    fields:
      - {key: project_id, value: my-gcp-project}
      - {key: location, value: us-central1}
      - {key: service_account_key, value: {file: secrets/gcp-key.json}}
    configs:
      - name: agent-engines
        query: ""
        query_language: none
        lookback_window_seconds: 86400

destination:
  type: splunk_hec
  url: https://splunk.example.com:8088/services/collector/event
  token: ${SPLUNK_HEC_TOKEN}
  index: ai_inventory

emit_scan_outcomes: true    # also send each scan's outcome to the destination
```

A complete, commented example lives in
[`deployment/docker-compose/ml-engine-standalone-discovery/discovery.example.yaml`](../../deployment/docker-compose/ml-engine-standalone-discovery/discovery.example.yaml).

Unknown keys at the top level, in `schedule` and in `destination` are refused, so a
misspelt key there fails at startup instead of being ignored. Sources use the Platform's
own types, which ignore unknown keys the way the Platform does; a misspelt required key
still fails, because the real one is then missing.

### Supplying secrets

Two ways to keep a value out of the file itself:

- **`${NAME}`** anywhere in a string is replaced with the environment variable `NAME`.
  An unset variable stops startup with its name. Substitution happens after the YAML is
  parsed, so a value full of quotes or newlines (a JSON key) cannot break the file.
- **`{file: path}`** in place of a source field's `value`, a config's `query`, or a
  destination secret reads that file. A relative path is relative to the config file's
  directory. Secrets are trimmed of surrounding whitespace; a query is kept exactly.
  File contents are never `${...}`-substituted.

Files are read as UTF-8. A destination secret that is empty after trimming is refused at
startup — including one from a variable that is set but blank, as Docker Compose sets a
variable an env file lists with no value.

Source fields hold credentials in plain strings, so make the config file and anything it
reads readable only by the engine. The image runs as UID `65532`.

### Sources

A source is written in the same shape the Arthur Platform uses for one: a
`PostDiscoverySource` (`name`, `vendor`, and `fields` as key/value pairs) with a list of
`configs`, each a `DiscoverySourceConfigSpec` (`name`, `query`, `query_language`,
`lookback_window_seconds`). A config takes its source's vendor and ID; setting either on
a config is refused.

Each (source, config) pair is one scan. Source names must be unique, and so must config
names within a source. The engine checks the vendor has a connector and which of its
fields are secret; everything else about the fields is checked by the connector, and a
problem there fails the first scan with the reason in its outcome.

`lookback_window_seconds` is rounded up to whole hours. For a source that reads a window
of activity, nothing is kept between scans, so a window shorter than the interval misses
whatever happens in the gap; the engine warns at startup when one is. A window of `0` asks
a connector that supports it to enumerate everything. A source that lists an inventory
instead, like `gcp_vertex`, does not apply the window at all.

#### `gcp_vertex` — Vertex AI Agent Engine

Lists the Agent Engines in each of the source's projects, in each region.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `project_id` | no | one of three | Comma-separated project IDs. `project_ids` is read as well |
| `organization_id` | no | one of three | The organization's number: every active project under it, folders walked |
| `folder_ids` | no | one of three | Comma-separated folder numbers: every active project under each |
| `exclude_project_ids` | no | no | Comma-separated project IDs (not numbers) to leave out, named or listed; exclude wins |
| `exclude_folder_ids` | no | no | Comma-separated folder numbers to leave out, with everything under them, named subfolders included. A project the source names is still read |
| `location` | no | no | Comma-separated region names, to list every project in exactly those. Blank: the regions Cloud Asset Inventory finds Agent Engines in (below). A value that is not a region name is refused |
| `service_account_key` | yes | no | A service account JSON key. Without one, the engine uses Application Default Credentials only if `ARTHUR_ENGINE_GCP_VERTEX_ALLOW_ADC=true` is set |

The service account needs permission to list Agent Engines
(`aiplatform.reasoningEngines.list`, e.g. `roles/aiplatform.viewer`). Use
`query: ""` and `query_language: none`.

Under an organization or a folder it also needs `roles/browser` there, to list the
projects, with `roles/aiplatform.viewer` granted there rather than per project. A listed
project where the Vertex AI API is not enabled is counted in the scan log and passed
over. A listed project and region the scan is refused is a denied scope in the scan's
outcome and the scan reads the rest; refused every listing, the scan fails. A project
the source names still fails the scan when it is refused.

Agent Engines are regional and Vertex AI has no all-regions listing. With `location`
blank, the scan first searches Cloud Asset Inventory for
`aiplatform.googleapis.com/ReasoningEngine` assets, once per organization, folder and
named project, then lists engines only in the project regions that hold one; a project
with none costs no Vertex AI call. That needs `cloudasset.assets.searchAllResources` on
the scope (in `roles/cloudasset.viewer`) and the Cloud Asset API enabled in the service
account's own project, where its quota is charged. Under a parent it also needs
`resourcemanager.projects.get` (in `roles/browser`) to turn the project number a hit
carries into its ID. The index is eventually consistent and can trail Vertex AI by
hours, so a newly deployed engine may be missed by the scans in between. A search that is refused or does not answer is
logged, and the projects it would have placed are listed in `us-central1` as well as
any region another search found. With `read_audit_logs` on, a project with no engine
is still listed in `us-central1`, so its audit log is read only where the Vertex AI API
is enabled, as before.

The lookback window is not applied: Google's list API is an inventory, so every scan
reports every engine in the region whatever `lookback_window_seconds` says, and a short
window misses nothing.

#### `gcp_agent_registry` — Google Cloud Agent Registry MCP servers

Lists the MCP servers registered in one Google Cloud project's Agent Registry. It
reports [MCP servers](#what-the-destination-receives) and no agents, so it exists only
in standalone mode.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `project_id` | no | yes | The project whose registry is read |
| `locations` | no | no | Comma-separated registry locations, such as `us,europe-west1`. Empty reads every location the project lists. `global` is always read |
| `service_account_key` | yes | no | The service account's JSON key. Without one, the engine uses its Application Default Credentials only if `ARTHUR_ENGINE_GCP_AGENT_REGISTRY_ALLOW_ADC=true` is set |

The account needs `roles/agentregistry.viewer` on the project, and the project needs
the Agent Registry API (`agentregistry.googleapis.com`) enabled; a scan of a project
without it fails as `permission_denied` naming `SERVICE_DISABLED`. Use `query: ""` and
`query_language: none`.

The registry keeps servers per location, so the scan reads each one in turn. `global`
holds the MCP servers Google runs for its own products, which appear there once a
product's API is enabled on the project. Each registered server is one event with
`detection: registered`. `external_id` is the server's resource name,
`projects/{project}/locations/{location}/mcpServers/{id}`, `last_seen` is when its
registration last changed, and `tools` lists the tools the registry holds for it. A
server's addresses are in the same listing and are never read. The registry does not
say who calls a server, so there is no `used_by`.

The registry holds what was registered: Google's own servers, workloads on runtimes
that register themselves, and servers someone added. An MCP server running on Cloud Run
or GKE that nobody registered is not in it. Nor does it say whether IAM allows anyone to
call a server it lists.

The lookback window is not applied: the list is an inventory. A location the account
cannot read is a warning and the rest of the scan goes on; a refused credential, or
every location refused, fails the scan.

#### `gcp_containers` — Cloud Run and GKE workloads

Lists every Cloud Run service, Cloud Run job and GKE workload in the projects, and
reports a workload when one of its images is an agent's in the catalog (`images:`), when
it runs as a service account that called a Vertex AI model in the lookback (read off the
project's Data Access audit log by the scan itself), or every workload when
`report_all_workloads` is true. Each record names the GCP service account the workload
runs as, with `shared by N workloads` when several run as it (a match through a shared
account cannot tell them apart), and lists the models that account called as
`llm_models`.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `project_ids` | no | one of three | Comma-separated project **IDs**, not numbers |
| `organization_id` | no | one of three | The organization's number: every active project under it, folders walked |
| `folder_ids` | no | one of three | Comma-separated folder numbers: every active project under each |
| `exclude_project_ids` | no | no | Comma-separated project IDs (not numbers) to leave out, named or listed; exclude wins |
| `exclude_folder_ids` | no | no | Comma-separated folder numbers to leave out, with everything under them, named subfolders included. A project the source names is still read |
| `regions` | no | no | Comma-separated regions to list Cloud Run jobs in. Empty asks Cloud Run for every region it serves, one call each, which takes most of a scan's time |
| `report_all_workloads` | no | no | `true` to report every workload, not only catalog matches. Defaults to `false` |
| `service_account_key` | yes | no | A service account JSON key. Without one, the engine uses Application Default Credentials only if `ARTHUR_ENGINE_GCP_CONTAINERS_ALLOW_ADC=true` is set |

The service account needs `roles/run.viewer` and `roles/container.viewer`. The second
grants the Kubernetes reads too (`container.deployments.list`, `container.pods.list`,
`container.serviceAccounts.list` and the rest), because GKE authorises a Google identity's
Kubernetes calls against its IAM roles as well as RBAC; it does not grant reading
Secrets. Selecting by AI caller also needs `roles/logging.privateLogViewer` and Data
Access audit logs on for `aiplatform.googleapis.com`; without them that project's
workloads are selected by catalog image (or `report_all_workloads`) only. `query` is the
catalog, as for Jamf; `query_language: none`.

Under an organization or a folder the service account also needs `roles/browser` there,
to list the projects, with the roles above granted there rather than per project. A
listed project where the Cloud Run or GKE API is not enabled is counted in the scan log
and passed over, since nothing can run there; in a project the source names, an API that
is off is a denied scope. Cloud Run jobs are listed one region at a time in every
project, so set `regions` on a large organization. Every project's workloads are
collected before the first record is published.

A GKE workload is its controller -- Deployment, StatefulSet, DaemonSet, CronJob -- or a
Job or Pod no listed workload owns (a CronJob's Jobs, and the pods of a Deployment's
ReplicaSet, a StatefulSet, DaemonSet or Job, fold into their owner; an operator's, such
as a Ray cluster's pods or an Argo Rollout's, are their own; if ReplicaSets cannot be
read, every ReplicaSet's pods fold); `kube-system`, `kube-public`, `kube-node-lease` and the `gke-`
and `gmp-` namespaces are left out. A pod without Workload Identity calls Google as its
node pool's service account, which every pod on the node shares, so that account is
labelled `node account` and an AI call from it does not select the workload; only the
workload's own (Workload Identity) account does. The engine must be able to reach each cluster's
endpoint; a cluster it cannot reach is logged, reported on the run as a denied scope,
and the rest of the scan goes on, as is a project where an API, or its audit log, is off
or refused. Two refusals do end the scan: a credential
refused outright (HTTP 401) stops it at once, and a scan that could list nothing at all
fails with the first refusal's status, so a key with no access reads as denied rather
than as a project without workloads.

The lookback window bounds only the audit-log read of AI callers (30 days for a zero
lookback): every scan lists every workload.

#### `vercel_ai` — Vercel

Lists one team's projects and reports each project that looks like it calls an LLM or
runs an AI agent.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `team_id` | no | yes | The team's ID (`team_...`), from the team's Settings > General |
| `access_token` | yes | yes | A Vercel access token scoped to that team |
| `include_projects` | no | no | Comma-separated project names or IDs to limit the scan to; empty scans every project |
| `read_deployment_sources` | no | no | `true` to read the `package.json` of each project's latest production deployment (CLI, API and v0 deployments only). `false` or absent leaves code unread; any other value fails the scan as not configured |

Use `query: ""` and `query_language: none`.

**Lookback.** The project list is an inventory, so it ignores `lookback_window_seconds`:
every scan reports every flagged project, however long ago it was deployed. Agent Runs
and the Observability Plus metrics are activity, so they are the exception: they read
the lookback window, capped at 30 days (what Observability Plus keeps), and a window of
`0` reads the full 30 days. A short window therefore misses a project whose only signal
is traffic or runs outside it.

Vercel has no agent resource, so this is a heuristic. A project is reported when any of
these fires for it:

| Signal | What it is | Endpoint |
|---|---|---|
| Environment variable | One of the project's variables is named exactly as an LLM provider key (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AI_GATEWAY_API_KEY` and the other names in `LLM_PROVIDER_ENV_KEYS`), for any target | `GET /v10/projects/{id}/env` |
| Shared variable | A team-shared variable with one of those names is linked to the project | `GET /v1/env` |
| AI integration | A Vercel Marketplace integration tagged AI or Agents by Vercel, or a known AI provider (OpenAI, xAI, Groq, ...), is installed with access to the project | `GET /v1/integrations/configurations?view=account` |
| Agent Runs | Vercel lists the project among the team's projects with production Agent Runs | `GET https://vercel.com/api/observability/agent-runs?teamSlug=...&view=team&environment=production` (**undocumented**) |
| AI Gateway | Observability Plus counts AI Gateway requests from the project (`vercel.ai_gateway_request.count` by `project_name`, `ai_model`, `auth_method`) | `POST /v2/observability/query` |
| LLM API host | Observability Plus counts the project's requests to an LLM provider's API: `api.openai.com`, `api.anthropic.com`, `bedrock-runtime.*.amazonaws.com`, `ai-gateway.vercel.sh`, `generativelanguage.googleapis.com`, `aiplatform.googleapis.com` and `*-aiplatform.googleapis.com`, `*.openai.azure.com`, `api.groq.com`, `api.mistral.ai` (`vercel.external_api_request.count` by `project_name`, `request_hostname`) | `POST /v2/observability/query` |
| Package | Opt-in. The latest production deployment's `src/package.json` (or root `package.json`) depends on `ai`, `@ai-sdk/*`, `openai`, `@anthropic-ai/*`, `@aws-sdk/client-bedrock*`, `langchain`, `@mastra/*` or `eve` | `GET /v6/deployments/{id}/files`, `GET /v8/deployments/{id}/files/{fileId}` |

Variable names are matched exactly, so a key under another name (`LLM_TOKEN`) is not
seen by name; there is deliberately no `*_TOKEN` guess. Such a project, one that calls
the AI Gateway with its deployment's OIDC token (no key at all), or one that loads its
key from a secrets manager is found by its traffic when the team has Observability Plus,
by Agent Runs, or by its `package.json` when `read_deployment_sources` is on. A key set
only for `preview` or `development` still flags the project: the code that reads it is
in the project either way. The evidence says which targets it is set for.

**One LLM call is not an agent, and only Agent Runs says "agent".** A single-call
summarizer with `OPENAI_API_KEY` is flagged exactly like an agent with tools. To let a
reviewer tell them apart, the scan logs one line per flagged project naming every
signal that fired: `Vercel project prj_... flagged by: environment variable(s)
OPENAI_API_KEY (production, preview); Agent Runs (12 production run(s)); AI Gateway
requests (models openai/gpt-5; auth oidc); ...`. Only names are logged: variable names
and targets, integration slugs, package names, model names, hosts. The record contract
has no field for evidence yet, so it is in the job log, not on the record. The AI
Gateway's model names are on the record as `llm_models`.

What is read, all reads:

- `GET /v10/projects`: project IDs, names, deployment/update times and the production
  deployment's ID and `meta` (to tell a Git deployment).
- `GET /v10/projects/{id}/env` and `GET /v1/env`: environment variable **names** (and
  their type and target, and for a shared one its linked projects). Values are never
  requested decrypted and are discarded as soon as the answer arrives; they are never
  logged, stored or sent to the destination. The single-variable endpoints, which
  decrypt, are never called.
- `GET /v1/integrations/configurations?view=account`: which integrations are installed
  and which projects they can access.
- `GET /v2/teams/{teamId}`: the team's slug, which Agent Runs is addressed by. If it
  cannot be read, Agent Runs is asked with the team ID, as the Vercel CLI does.
- Agent Runs, on `vercel.com` rather than `api.vercel.com`. **This endpoint is not
  documented by Vercel and may change**: it is what `vercel agent-runs projects` calls
  (Vercel CLI 65.2.0), and works with a token on any plan. It carries `teamSlug`, not
  `teamId`.
- `POST /v2/observability/query`, twice, scoped to the team (`{"type": "owner",
  "ownerId": <team_id>}`). It needs **Observability Plus**; Pro alone answers 402.
- Only with `read_deployment_sources: true`: one deployment's file tree and one file
  from it, `package.json`, per project. Vercel keeps a file tree only for deployments
  made with the CLI, the API or v0; a Git deployment is skipped, by its `meta` when that
  names a commit and otherwise by Vercel's 404 ("File tree not found"). Only the
  dependency names are kept; nothing else in the file is logged or stored, and a file
  over 512 KiB is not read.

Every call except Agent Runs carries `teamId`. Nothing is written.

**What can fail a scan.** Only the inventory. The project list failing fails the scan:
a 404 is a `team_id` that does not exist (not configured); a 403 is a token that is
invalid, expired or revoked (Vercel answers a bad token with 403, not 401) or that
cannot see the team. If one project's variables answer 403, 404 or 5xx (after retries),
they are skipped with a warning naming the project's ID and the status; the project is
still reported if another signal flagged it, and skipped otherwise. A 401 fails the
scan, and so does an integrations failure other than 403. If a call fails part way, the
records found before it are published and the scan then fails with Vercel's error.

None of the other signals can fail a scan. A 402 from observability is logged once as
"Observability Plus not enabled"; a 403, a 404, an unexpected answer or an unreachable
host on shared variables, Agent Runs, observability or deployment files is one warning
naming the call and the status, and the scan goes on without that signal. The summary
line `Vercel signals read: ...` says which signals were read for every scan.

Each record's address is the team ID, the scope `global` (Vercel has no region) and the
project ID, which is also its `external_id`. `last_seen` is the latest of the project's
update time and its deployments' times, so a project redeployed without a settings
change still reads as active.

Least privilege: Vercel tokens have no read-only scope; a token carries the permissions
of the user who created it, within the team chosen as its scope. Create it from a
dedicated team member, scope it to the one team, and give it an expiration. Which role
is enough depends on the plan: on Enterprise, Enterprise Viewer can read everything the
scan calls; on Pro, a Pro Viewer can read projects and deployments, but Vercel's role
docs say it cannot see observability data or team settings, so Observability Plus
signals (and possibly team-shared variables) need a Member or Owner token. Neither
viewer role has yet been verified against a live team. Production variables the token's user cannot see are counted in the scan log
(`hiddenProductionEnvCount`) rather than silently missed. Leave `read_deployment_sources`
off unless reading deployed code is acceptable: the token can read it either way, and
the field is what keeps the scan from doing so.

#### `wiz` — Wiz

Reads two inventories from one Wiz tenant, across every cloud account the tenant has
connected: the cloud resources of the configured Wiz Security Graph entity types
(AI-SPM), and the AI frameworks and SDKs Wiz detected on VMs, container images and
serverless functions (the workload inventory), which is where self-hosted agents show up.

Unlike the sources that read machines, Wiz sends each framework or MCP technology it finds on
a workload as an `arthur.discovery.agent` event, not an `arthur.discovery.agent_framework` or
`arthur.discovery.mcp_server` one, and its outcome's `reports` is `["agent"]`. An alert on new
agents therefore fires for LangChain in a container image that Wiz found, and not for
LangChain in a virtualenv that Jamf found.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `api_endpoint_url` | no | yes | The tenant's GraphQL endpoint from Wiz's User Settings > Tenant: `https://api.<data center>.app.wiz.io/graphql`, or `.app.wiz.us/graphql` for FedRAMP. Any other host is refused |
| `auth_environment` | no | no | `commercial` (default, `auth.app.wiz.io`), `gov` (`auth.gov.wiz.io`) or `fedramp` (`auth.app.wiz.us`): which token endpoint issues the token |
| `client_id` | no | yes | A Wiz service account's client ID |
| `client_secret` | yes | yes | That service account's client secret |
| `entity_types` | no | no | Comma-separated Wiz Security Graph entity types to list instead of the default `AI_AGENT,AI_SERVICE`, for example `AI_AGENT,AI_SERVICE,MCP_SERVER` |

Use `query: ""` and `query_language: none`. The scan sends nothing but the token request
and two read-only queries, `cloudResourcesV2` and `hostedTechnologies`, each paged 500
at a time. Scopes for the service account:

- AI-SPM inventory (`cloudResourcesV2`): `read:resources`. **Confirmed**: a live run
  read it with a credential holding `read:resources` and neither `read:inventory` nor
  `read:all` (ArcavenAE/stave `1cfb526`, `_kos/findings/finding-010-*.md:39-43`, with
  the credential's scopes in `finding-009-*.md:31-34`).
- Workload inventory (`hostedTechnologies`): `read:resources` and `read:inventory`, or
  `read:all`. **Unconfirmed**: `read:inventory` is a real scope
  (AxtonGrams/terraform-provider-wiz `4fee5a8`, `internal/common.go:87`), but no public
  source ties it to this query.

The unit tests validate both queries and their variables against a pinned public copy of
Wiz's GraphQL schema (ArcavenAE/stave `b893774`, `spec/wiz-schema.graphql`, printed
from live introspection). That checks shape, not live data.

When Wiz refuses a query for a missing scope, its denial lists the scopes that would do
("access denied, at least one of the following is required: [...]", **confirmed** in
ArcavenAE/stave `6728a95`, `finding-009-*.md:29-34`). The engine quotes that list
verbatim, scope names only, in the Test Connection error and the job log, so they say
which scope to add. A tenant that restricts API access to an IP allowlist must allow
the engine's egress address, or every query fails with `FORBIDDEN_IP`.

**Entity types.** `AI_AGENT` and `AI_SERVICE` are Wiz's own `GraphEntityType` names, as
are the other AI types `entity_types` can list: `AI_AGENT_REGISTRY`, `AI_DATASET`,
`AI_DEPLOYMENT`, `AI_EXTENSION`, `AI_GATEWAY`, `AI_GUARDRAIL`, `AI_MODEL`,
`AI_PIPELINE`, `AI_SECURITY_FINDING`, `AI_SKILL`, `AI_SKILL_TEMPLATE`, `AI_TOOL` and
`MCP_SERVER`. Only the two are the default because the others are not agents, and a
record per model, deployment or tool would mint a task for each. If the tenant does not
know a name, Wiz rejects the query and the scan fails as `not_configured` saying to set
`entity_types`.

Each resource is one record, keyed on the cloud provider's own id and never on an id
Wiz assigns itself:

| Wiz has | `external_id` (and the address's `resource_id`) | Example |
|---|---|---|
| `providerUniqueId` | that, verbatim | `arn:aws:bedrock:us-east-1:123456789012:agent/AB12` |
| only `externalId` | `<cloudPlatform>:<account>:<externalId>`, the platform lower-cased | `aws:123456789012:i-0abc123def4567890` |
| neither, or `externalId` with no `cloudPlatform` | skipped, with a job-log warning naming the entity type | |

Why both: `providerUniqueId` is nullable, and a live run had it on 9 of 20
`cloudResourcesV2` records (**confirmed**, ArcavenAE/stave `1cfb526`,
`finding-010-*.md:43`; the schema, `b893774` `spec/wiz-schema.graphql:15772,15797`, has
`externalId: String!` beside `providerUniqueId: String`). Both are the provider's ids
(**strong inference**: demisto/content `f92da85` looks a resource up by an ARN in
`providerUniqueId`, `Packs/Wiz/Integrations/Wiz/Wiz.py:2832` and `README.md:461`, and
maps `externalId` to the "Unique (provider) cloud resource ID",
`Classifiers/classifier-WizDefend_Mapper.json:65-67`). `externalId` can be unique only
inside its account (an instance's short id), hence the qualified form, which keeps
`external_id` unique across every cloud the tenant scans. A resource that later gains a
`providerUniqueId` changes identity once. The `providerUniqueId` form matches what a
native cloud source reports for the same agent. The address's instance is the cloud
account (`cloudAccount.externalId`, lower-cased for Azure, also in the qualified form),
its scope the resource's `region`, else its `regionLocation` (`global` when it has
neither), and `last_seen` is Wiz's `lastSeen`, else the resource's `updatedAt`,
`firstSeen` or `createdAt`; a resource with none, or with no account, is skipped with a
warning. No service names are claimed.

**Workload inventory.** The scan also asks `hostedTechnologies` for the technologies
Wiz files under the `MACHINE_LEARNING_AND_AI` stack layer on `VIRTUAL_MACHINE`,
`CONTAINER_IMAGE` and `SERVERLESS` resources (the same filter as
lindsp77/wiz-health-assessment-skill `e4afe70`, `scripts/generate_deck.py:743-751`).
Running containers are left out: their ids change on every restart, and the image
carries the same technologies. Which technologies count as agent frameworks is decided
by the engine, on `technology.name` only: the hosted technology's own `name` is
`<technology> (<resource name>)` (**confirmed**, `NGINX (docker.io/nginx@dec7a90b)` in
port-labs/ocean `67254a9`, `integrations/wiz/.port/examples/hosted-technology/a.json:3`),
so a resource named `mcp-gateway` never makes NGINX an agent. The rules, in order:

1. A technology Wiz marks `isCloudService` (Azure OpenAI, say) is dropped: managed AI
   services are the AI-SPM inventory's (**confirmed** field,
   `spec/wiz-schema.graphql:88185`; `false` on every technology in Port's examples).
2. Kept when the name, lower-cased with spaces and punctuation removed, contains one of
   `langchain`, `langgraph`, `llamaindex`, `crewai`, `autogen`, `semantickernel`,
   `haystack`, `openaiagents`, `claudeagent`, `agentdevelopmentkit`, `googleadk`,
   `modelcontextprotocol` or `fastmcp`.
3. Kept when `mcp` is one of its words (`MCP Server`, `mcp`; not `mcpx`).
4. Kept when it names a model vendor beside a word that makes it the vendor's library:
   `openai` with `sdk`, `agent(s)`, `python`, `node`, `nodejs` or `library` (`OpenAI
   Python SDK`, `openai-node`); `anthropic` or `claude` with `sdk` or `agent(s)`
   (`Anthropic SDK`, `Claude Agent SDK`). A vendor's name alone (`OpenAI`, `openai`,
   `Anthropic`) is not kept: it names the service (**strong inference**: the same
   health-assessment repo lists `OpenAI` beside `Azure OpenAI` as services a scanner
   covers, `scripts/csv_metrics_processor.py:255-257`).

Everything else in that layer is dropped, PyTorch and TensorFlow included (**strong
inference** that the layer holds them: `csv_metrics_processor.py:38`, "AI libraries &
frameworks (PyTorch, TensorFlow, etc.)"). **Wiz's exact spellings of agent frameworks
are not published**, so each scan logs, once, the ML and AI technology names it saw and
did not keep, each with Wiz's technology id (a numeric string such as `2599`, Port's
example line 5), at most 50 and never a resource name, which shows what the rules miss.
The technology id is not stored on the record: `AgentObservations` has no field for it.

Each (technology, workload) is one record, addressed as a VM's software is on Compute
Engine and EC2: the address's instance is the workload's native id (its `graphEntity`'s
`providerUniqueId`, else `<cloudPlatform>:<account>:<externalId>` from the resource, as
above), its scope `<account>/<region>` (`<account>/global` without a region), its
`resource_kind` `technology` and its `resource_id` the technology name as Wiz spells
it. `external_id` is `<workload native id>:<technology key>`, the key being the name
lower-cased with each run of other characters made one `-`:

| Workload id from | Example `external_id` |
|---|---|
| `graphEntity.providerUniqueId` | `arn:aws:ec2:us-east-1:123456789012:instance/i-0abc:langchain` |
| `resource.externalId` | `aws:123456789012:i-0abc:langchain` |

Nothing Wiz assigns is part of it: a workload with neither id, or no account or
timestamp, is skipped with a job-log warning naming its entity type. `last_seen` is the
hosted technology's `updatedAt`, else its `firstSeen`; the record carries the detected
version and no model or service name.

If Wiz refuses the workload query (`UNAUTHORIZED`) or rejects its shape
(`BAD_USER_INPUT`), the scan still publishes the AI-SPM records, says so in the job log
(quoting the scopes Wiz asked for) and reports the denied scope `workload-inventory`. Any other failure fails the scan as
before, after publishing what was found.

The lookback window is not applied: both queries read an inventory, so every scan
reports every matching resource and technology whatever `lookback_window_seconds` says.
Each inventory is read for at most 100 pages, and the job log says so when one stops
there.

##### Testing against a fake Wiz

`ml-engine/tests/fakes/wiz` is a fake Wiz tenant for development: the token endpoint
and the GraphQL API, with every query executed against the pruned copy of Wiz's schema
the unit tests use, over synthetic data (`tenant.json`: 6 AI-SPM resources and 4
agent frameworks on workloads that become records, plus the cases the connector skips
or drops). It is not in the engine image. CI runs the connector against it in
`tests/unit/discovery/test_wiz_fake_e2e.py`.

1. Start it from `ml-engine/` (`uv sync --group dev` first). `--page-size 3` makes a
   scan page through both inventories:

   ```bash
   uv run python -m tests.fakes.wiz --port 8099 --page-size 3
   ```

2. Point the engine at it. On the engine, and only there, set
   `ARTHUR_ENGINE_WIZ_API_BASE_URL_OVERRIDE=http://127.0.0.1:8099`. Both the token
   request and the queries then go to the fake, and every scan's job log warns that
   the override is set. Only `http(s)://` on `localhost`, `127.0.0.1` or `[::1]` with
   no path is accepted; anything else fails the scan. Unset, nothing changes.
   - An engine run from a checkout reaches the fake on `127.0.0.1` as it is.
   - An engine in Docker (the local stack's data-plane container) does not: set the
     variable on that container (a compose override's `environment:`), recreate it,
     then run the fake inside its network namespace:

     ```bash
     docker run --rm -d --name fake-wiz --network container:<data-plane container> \
       -v "$PWD/ml-engine/tests:/w/tests:ro" -w /w python:3.13-slim \
       sh -c 'pip install -q graphql-core==3.3.0 && python -m tests.fakes.wiz --port 8099 --page-size 3'
     ```

     Recreating the data-plane container again drops that namespace, so restart
     `fake-wiz` after it.

3. In the Platform UI, Governance > Discovery > Sources, add a Wiz source:

   | Field | Value |
   |---|---|
   | `api_endpoint_url` | `https://api.us1.app.wiz.io/graphql` (validated as for Wiz, never contacted while the override is set) |
   | `auth_environment` | `commercial` |
   | `client_id` | `fake-wiz-client-id` |
   | `client_secret` | `fake-wiz-client-secret` |
   | `entity_types` | blank |

   Add a config on the local engine with `query` empty, `query_language: none` and any
   lookback.

4. **Test Connection** succeeds with preview rows. **Scan now**: the Scans tab shows 10
   records, and the Agents tab lists them with the Wiz mark, for example
   `support-triage-agent` and `LangChain on agent-host-1`. The job log lists the
   skipped resource and workload and the unmatched technologies (Anthropic, PyTorch,
   TensorFlow).

5. Flip a fault on the running fake and test again
   (`curl -X POST 'localhost:8099/_control/fault?mode=<mode>'`, `mode=none` to stop):

   | Mode | Expected |
   |---|---|
   | `bad-credentials` | Test Connection fails as Authentication, vendor status 401; a scan fails `authentication_failed` |
   | `missing-scope` | Test Connection succeeds with AI-SPM rows only; the scan publishes 6 records, reports the denied scope `workload-inventory`, and the job log quotes `[read:inventory read:all]` |
   | `forbidden-ip` | Fails as Authorization, status 403, naming the IP allowlist |
   | `rate-limit-once` | One HTTP 429 with `Retry-After`, retried, then success |
   | `rate-limit-in-200` | `RATE_LIMIT_EXCEEDED` inside an HTTP 200, retried, then success |
   | `repeated-cursor` | The AI-SPM listing stops at the repeated cursor with a warning; 5 AI-SPM records |

   `GET /_control/state` lists the requests the fake answered. `--fault <mode>` or
   `FAKE_WIZ_FAULT` starts it with one set.

For a standalone engine, use a `webhook` destination at
`http://127.0.0.1:8099/_sink` with `allow_insecure_http: true`; `GET /_sink` returns
what it was sent. Standalone configs refuse `vendor: wiz` until the engine's
arthur-client includes the `wiz` vendor.

#### `jamf_pro` — Jamf Pro (managed Macs)

Reads the agent inventory Arthur's endpoint collector writes to each Mac. Deploying the
collector is [the Jamf Pro runbook](../../integrations/endpoint-ai-discovery/docs/mdm/jamf-pro.md),
and [its section 09](../../integrations/endpoint-ai-discovery/docs/mdm/jamf-pro.md#09--access-for-the-arthur-collector--jamf-pro)
creates the API client for these fields.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `base_url` | no | yes | Must be `https://` |
| `client_id` | yes | yes | Jamf API client |
| `client_secret` | yes | yes | Jamf API client |
| `include_groups` | no | no | Comma-separated computer group names to limit the scan to |
| `exclude_groups` | no | no | Comma-separated computer group names to leave out |

The lookback is applied to each Mac's last inventory submission (`general.reportDate`): a
Mac that has not submitted inside it is neither read nor counted, and a window of `0` reads
every Mac.

`query` is the catalog of agents, agent frameworks and MCP servers; leave it `""` to use
the one the engine ships with, or [a newer one it pulled](#a-newer-catalog-without-an-upgrade).
A catalog of your own is an
[ai-detection-spec](https://github.com/arthur-ai/ai-detection-spec) catalog document
(`format: ai-detection-spec/0.6`), such as the `catalog.json` a release attaches. It is
validated against the spec's schema, and the scan refuses one that fails.

**A catalog of your own pins the engine's version.** The engine reads one `format` and
refuses any other, so when an upgrade moves the format, every scan with a catalog from the
previous release fails as `not_configured` until the catalog is replaced. Replace it with
the `catalog.json` attached to the release the engine vendors (named in
`src/ml_engine/discovery/_vendor/VERSION`), or set `query` to `""`, which every version
reads. Use `query_language: none`. Jamf scans stop early on shutdown and report as cancelled.

#### `local` — one machine's scan, from a folder

Reads the scan Arthur's endpoint collector wrote into a folder, and reports each agent,
agent framework and MCP server on that machine. It exists so someone can try discovery on their own laptop without an MDM
or a cloud: run the collector on the machine, mount its folder into the engine, and the
engine matches and sends what it found. **Standalone only**: the Platform has no such
vendor, and a Platform-dispatched engine never runs it.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `inventory_dir` | no | yes | The folder, as an absolute path inside the engine, e.g. where it is mounted into the container |

```yaml
sources:
  - name: this-machine
    vendor: local
    fields:
      - {key: inventory_dir, value: /etc/deckard/local-scan}
    configs:
      - name: inventory
        query: ""
        query_language: none
        lookback_window_seconds: 604800   # publish a scan up to 7 days old
```

`query` is the catalog, as for Jamf; `""` uses the one the engine ships with.

**What fills the folder.** Two files, both readable by the engine's user (UID `65532` in
the image):

| File | Written by | Holds |
|---|---|---|
| `inventory.json` | the collector, run with `ARTHUR_OUT_DIR` set to the folder: [`dist/collect.sh`](../../integrations/endpoint-ai-discovery/dist/collect.sh) on macOS, [`dist/collect-linux.sh`](../../integrations/endpoint-ai-discovery/dist/collect-linux.sh) on Linux, [`dist/collect-windows.ps1`](../../integrations/endpoint-ai-discovery/dist/collect-windows.ps1) on Windows. It needs [osquery](https://osquery.io/downloads) on the machine (5.17.0 or later on Windows), and not root: run as a user, it sees what that user can read | the scan's rows |
| `machine.json` | whatever ran the collector | who the machine is, below |

The collector also writes `status.txt` there, and `inventory.ea` on macOS and Linux; neither
is read.

On Windows, a collector run with administrator rights refuses a folder that any account
other than SYSTEM, the Administrators group and its own can write in. A clone outside your
user folder is usually one. Run without administrator rights, it is not asked.

`machine.json` names the machine, because an engine in a container cannot see the host's
own id or hostname:

```json
{"device_id": "8915B3AB-AFBD-55AA-B7B4-2442BEC733A9", "hostname": "my-laptop", "platform": "darwin"}
```

| Key | Required | |
|---|---|---|
| `device_id` | yes | The left half of every `external_id`, so it must not change while the machine does: the platform UUID on macOS (`ioreg -rd1 -c IOPlatformExpertDevice`, `IOPlatformUUID`), `/etc/machine-id` on Linux, `MachineGuid` under `HKLM\SOFTWARE\Microsoft\Cryptography` on Windows. Never the hostname |
| `hostname` | no | Reported as each record's `host_name` |
| `platform` | no | `darwin`, `linux` or `windows` |
| `os_version` | no | Reported as each record's `os_version` |

**Freshness.** The engine re-reads the folder every interval; it changes only when the
collector runs again. A collector run that fails leaves the previous scan in place, so
the folder never says whether the latest run worked -- check the collector's exit status
for that. Records are dated by when the machine was scanned, never by when the folder was
read. With a lookback, a scan older than it is not published: the scan fails saying how
old it is, and its outcome counts the machine as `not-reported-in-window`. A lookback of
`0` publishes the folder's scan however old it is.

An empty folder, a missing or incomplete `machine.json`, or an `inventory.json` that does
not decode fails the scan with the reason, rather than reporting a machine without agents.

#### `gcp_compute_engine` — Compute Engine VMs

Reads the agent inventory Arthur's endpoint collector writes to each VM's guest
attributes. Deploying the collector is
[the Compute Engine runbook](../../integrations/endpoint-ai-discovery/docs/mdm/gce.md).

| Field | Secret | Required | Notes |
|---|---|---|---|
| `project_ids` | no | one of three | Comma-separated project **IDs**, not numbers |
| `organization_id` | no | one of three | The organization's number: every active project under it, folders walked |
| `folder_ids` | no | one of three | Comma-separated folder numbers: every active project under each |
| `exclude_project_ids` | no | no | Comma-separated project IDs (not numbers) to leave out, named or listed; exclude wins |
| `exclude_folder_ids` | no | no | Comma-separated folder numbers to leave out, with everything under them, named subfolders included. A project the source names is still read |
| `include_labels` | no | no | Comma-separated `key=value` labels to limit the scan to |
| `exclude_labels` | no | no | Comma-separated `key=value` labels to leave out; exclude wins |
| `service_account_key` | yes | no | A service account JSON key. Without one, the engine uses Application Default Credentials only if `ARTHUR_ENGINE_GCP_COMPUTE_ENGINE_ALLOW_ADC=true` is set |

The service account needs `compute.instances.list`, `compute.instances.getGuestAttributes`
and `compute.projects.get`, all in `roles/compute.viewer`. Under an organization or a
folder it also needs `resourcemanager.projects.list` and `resourcemanager.folders.list`
there (`roles/browser`), with `roles/compute.viewer` granted there rather than per project.
A project it is refused is a denied scope in the scan's outcome and the scan reads the rest;
refused every project, the scan fails. `query` and `query_language` are as for Jamf, and so
is stopping on shutdown.

Compute Engine records no time a guest attribute was written, so every scan lists every
VM in the projects. The lookback is applied to the time on the collector's status line: a
VM with no report inside it is counted, not published, and a window of `0` publishes
every VM's last report. A VM's own metadata wins over its project's, key by key. A VM
whose `enable-guest-attributes` is off, on the VM, or on its project when the VM does not
set it, is counted as `guest-attributes-disabled` and not read. A VM nothing was ever
written for whose `enable-osconfig` is off in the same way is counted as
`osconfig-disabled`: the OS policy that installs the collector can never reach it. Without
`compute.projects.get`, a VM that does not set `enable-osconfig` itself is counted as
`never-reported` instead.

#### `aws_ec2` — EC2 instances

Reads the agent inventory Arthur's endpoint collector writes to each instance's SSM custom
inventory. Deploying the collector is
[the EC2 runbook](../../integrations/endpoint-ai-discovery/docs/mdm/ec2.md).

| Field | Secret | Required | Notes |
|---|---|---|---|
| `regions` | no | yes | Comma-separated regions, such as `us-east-1,eu-west-1`, or `all` for every region each account has enabled. The named regions choose the partition, and must share one; `all` is the `aws` partition's, so another partition names its regions |
| `access_key_id` | yes | no | An access key, with `secret_access_key`. Without one, the engine uses its own AWS credentials only if `ARTHUR_ENGINE_AWS_EC2_ALLOW_DEFAULT_CREDENTIALS=true` is set |
| `secret_access_key` | yes | no | Set with `access_key_id`, or neither |
| `role_arn` | no | no | A role those credentials assume, as session `arthur-ai-discovery` |
| `external_id` | no | no | The external ID the role's trust policy requires; with `role_arn`, or with `accounts`, where it is sent when assuming the member role in each account and needs no `role_arn` |
| `accounts` | no | no | `all` for every active account in the organization, or comma-separated 12-digit account IDs. Each is read through its member role; unset, the credential's own account is read directly |
| `member_role_name` | no | no | The role assumed in each account, by name; defaults to `arthur-ai-discovery` |
| `include_tags` | no | no | Comma-separated `key=value` tags to limit the scan to |
| `exclude_tags` | no | no | Comma-separated `key=value` tags to leave out; exclude wins |

The credential needs `ec2:DescribeInstances`, `ssm:DescribeInstanceInformation` and
`ssm:ListInventoryEntries`, plus `ec2:DescribeRegions` with `regions: all`, and nothing
more: AWS's read-only managed policies cover them but also read Parameter Store and
instance user data. With `accounts` set it needs
`organizations:ListAccounts` (for `all`) and `sts:AssumeRole` on the member role instead,
and the member role in each account holds the three actions plus `ec2:DescribeRegions`.
An account whose role cannot be assumed, a named region the account has not enabled, or a
region it is refused, is a denied scope in the scan's outcome and the scan reads the rest;
refused everywhere, the scan fails.
`query` is the catalog, as for Jamf; `query_language: none`. Stopping on shutdown is as
for Jamf too.

EC2 has no per-instance report date to filter on, so every scan lists every instance in
the regions. The lookback is applied to the time on the collector's status line: an
instance with no report inside it is counted, not published, and a window of `0`
publishes every instance's last report. A running instance SSM does not manage is
counted as `not-ssm-managed`, and a Windows instance as `unsupported-platform`.

#### `aws_bedrock` — AWS Bedrock

Lists the account's Bedrock agents and AgentCore agent runtimes, and reads CloudTrail
for the IAM roles that call Bedrock's models. Also lists AgentCore's gateways, as MCP
servers.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `regions` | no | yes | Comma-separated regions, such as `us-east-1,us-west-2` |
| `list_agents` | no | no | `true` (default) or `false`: list agents, agent runtimes and gateways |
| `read_cloudtrail` | no | no | `true` (default) or `false`: read model callers from CloudTrail |
| `access_key_id` | yes | no | As for `aws_ec2`; without one, the engine uses its own AWS credentials only if `ARTHUR_ENGINE_AWS_BEDROCK_ALLOW_DEFAULT_CREDENTIALS=true` is set |
| `secret_access_key` | yes | no | Set with `access_key_id`, or neither |
| `role_arn` | no | no | A role those credentials assume, as session `arthur-ai-discovery` |
| `external_id` | no | no | The external ID the role's trust policy requires; only with `role_arn` |

The credential needs `bedrock:ListAgents`, `bedrock-agentcore:ListAgentRuntimes`,
`bedrock-agentcore:ListGateways`, `bedrock-agentcore:ListGatewayTargets` and
`cloudtrail:LookupEvents`. The connector never calls `GetAgentRuntime`, which returns a
runtime's environment variables, `GetAgent`, which returns its prompt, or `GetGateway`
and `GetGatewayTarget`, which return how each authorizes its callers and reaches what is
behind it. Use `query_language: none` and leave `query` empty.

Agents and runtimes are an inventory: the lookback is not applied to them. CloudTrail is
read over the lookback, or the last seven days when it is `0`, for `Converse`,
`ConverseStream`, `InvokeModel` and `InvokeModelWithResponseStream`. Each IAM role (or
IAM user) that called one becomes a record per region, named for the models it called,
with external id `{account}/{region}/iam_role/{role ARN}`. IAM Identity Center (SSO)
roles and the root user are people: their calls are counted in the job log, not
reported. So is a call IAM refused (CloudTrail logs it with an `AccessDenied` `errorCode` and
no model): a role whose every call was refused has called no model and gets no record. A
call that was allowed and then failed in the model is still counted as that role's call. A
part AWS refuses in a region, or a region AgentCore does not run in, is a
warning and the rest of the scan goes on; a refused credential, or every part refused,
fails the scan.

Each AgentCore gateway is reported as an [MCP server](#what-the-destination-receives),
not an agent, with `detection: registered` and its ARN as `external_id`. So is each of a
gateway's targets whose type is `MCP_SERVER`, a server the gateway fronts, with
`external_id` `{gateway ARN}/target/{target id}`. Targets of other types (a Lambda, an
OpenAPI schema) are the gateway's own tools and are counted in the job log. A target
AWS lists with no type is skipped with a job-log warning. The lists do not say who
calls a gateway or which tools it serves, so these events carry no `used_by` and no
`tools`. Like agents, gateways are an inventory: the lookback is not applied.

#### `aws_containers` — ECS and EKS workloads

Lists every ECS service, every ECS task no service owns, and every EKS workload in the
regions of one account, and reports a workload when one of its images is an agent's in
the catalog (`images:`), when it runs as an IAM role CloudTrail shows calling a Bedrock
model, or every workload when `report_all_workloads` is true. Each record names the role
the workload runs as.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `regions` | no | yes | Comma-separated regions, such as `us-east-1,us-west-2`. Both ECS and EKS are listed in each, and CloudTrail is read in each when `read_cloudtrail` is on |
| `read_cloudtrail` | no | no | `true` (default) or `false`: read the roles that call Bedrock models, so a workload running as one is reported |
| `report_all_workloads` | no | no | `true` to report every workload, not only catalog matches and AI-calling roles. Defaults to `false` |
| `access_key_id` | yes | no | As for `aws_ec2`; without one, the engine uses its own AWS credentials only if `ARTHUR_ENGINE_AWS_CONTAINERS_ALLOW_DEFAULT_CREDENTIALS=true` is set |
| `secret_access_key` | yes | no | Set with `access_key_id`, or neither |
| `role_arn` | no | no | A role those credentials assume, as session `arthur-ai-discovery` |
| `external_id` | no | no | The external ID the role's trust policy requires; only with `role_arn` |

The credential needs, all read-only:

- ECS: `ecs:ListClusters`, `ecs:ListServices`, `ecs:DescribeServices`, `ecs:ListTasks`,
  `ecs:DescribeTasks`, `ecs:DescribeTaskDefinition`; for tasks on EC2 with no task role,
  `ecs:DescribeContainerInstances`, `ec2:DescribeInstances` and `iam:GetInstanceProfile`.
- EKS: `eks:ListClusters`, `eks:DescribeCluster`, `eks:ListNodegroups`,
  `eks:DescribeNodegroup`, `eks:ListPodIdentityAssociations`,
  `eks:DescribePodIdentityAssociation`, `eks:ListFargateProfiles`,
  `eks:DescribeFargateProfile`, and on each cluster an access entry for the
  credential's IAM principal with the `AmazonEKSViewPolicy` access policy at cluster
  scope (`aws eks create-access-entry`, then `aws eks associate-access-policy ...
  --access-scope type=cluster`). A cluster still on `CONFIG_MAP` authentication needs the
  principal mapped in `aws-auth` to a group bound to the `view` ClusterRole instead.
- CloudTrail: `cloudtrail:LookupEvents`, when `read_cloudtrail` is on.

`DescribeTaskDefinition` and the Kubernetes listings return containers' environment
variables; the connector reads only images, roles, names and timestamps off them. `query`
is the catalog, as for Jamf; `query_language: none`.

A workload is an ECS service (its tasks are folded in by their `service:` group), the
tasks no service owns that share a `group` (`family:<task definition family>` unless
whoever ran them set one), or an EKS controller -- Deployment, StatefulSet, DaemonSet,
CronJob, even one an operator's custom resource owns -- or a Job or Pod nothing owns; `kube-system`, `kube-public`, `kube-node-lease`,
`aws-observability` and the `amazon-` namespaces are left out. ECS lists a stopped task
for about an hour, so a task group is seen only while one of its tasks runs or has just
run.

The role is the task role on ECS, never the execution role. On EKS it is the IRSA
annotation (`eks.amazonaws.com/role-arn`) on the pod's service account, else the role an
EKS Pod Identity association binds to it, else the managed node groups' node roles. An
EC2 task with no task role runs as its container instance's role. A node's or instance's
role is shared by everything on it, and the name says so, as it says how many of the
scan's workloads share a role. CloudTrail is read over the lookback, or the last seven
days when it is `0`; a call IAM refused is not a call, as in `aws_bedrock`, so a role
whose every call was refused selects nothing. A pod a Fargate profile selects has no
node role; nodes outside managed node groups (self-managed, Karpenter, Auto Mode) are
not listed by EKS, so their roles are not reported.

An account-region whose ECS or EKS listing is refused, and a cluster whose Kubernetes API
answers 401 or 403 or cannot be reached (a private endpoint the engine is outside of), is
a denied scope on the run, and the rest of the scan goes on. EKS answers 401 to an IAM
principal with no access entry on that cluster, so that is the cluster's refusal, not the
credential's. A refused AWS credential ends the scan, and so does a scan refused every
ECS and EKS listing, even when CloudTrail could be read: a source that listed no
container reads as denied, not as an account without workloads.

#### `azure_ai_foundry` — Azure AI Foundry agents

Lists the Foundry Agent Service agents (prompt, hosted and workflow) in one Foundry
project. Classic Assistants API agents are a different resource and are not listed.
External agents, which Foundry only registers and which run elsewhere, are skipped.
Only public Azure is supported.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `project_endpoint` | no | yes | The project endpoint from the project's overview page, `https://<resource>.services.ai.azure.com/api/projects/<project>`. Any other host is refused, since the scan sends it a token |
| `tenant_id` | no | no | The service principal's Microsoft Entra tenant |
| `client_id` | no | no | The service principal's application (client) ID |
| `client_secret` | yes | no | The service principal's secret. Set all three of `tenant_id`, `client_id` and `client_secret`, or none; with none, the engine uses its `DefaultAzureCredential` (managed or workload identity, `az login`) only if `ARTHUR_ENGINE_AZURE_AI_FOUNDRY_ALLOW_DEFAULT_CREDENTIAL=true` is set |

The principal needs a role on the project that can read its agents, such as `Azure AI
User`. Use `query: ""`
and `query_language: none`.

Each agent is one record: `external_id` is `{project_endpoint}/agents/{agent name}`
(lower-case host, no trailing slash), the address is the Foundry resource (`instance`),
the project (`scope`) and the agent name (`resource_id`). `last_seen` is when the
agent's latest version was created; the model deployment a prompt agent names and its
tools are reported. A prompt agent's instructions and a hosted agent's environment
variables arrive in the same listing and are never copied into the record or logged.

The lookback window is not applied: the list is an inventory, so every scan reports
every agent in the project. If Foundry's paging repeats an agent or a page token, the scan fails
rather than report a partial inventory.

#### `azure_api_management` — Azure API Management MCP servers

Lists the MCP servers that the API Management services in one Azure subscription expose.
It reports [MCP servers](#what-the-destination-receives) and no agents, so it exists
only in standalone mode. Only public Azure is supported.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `subscription_id` | no | yes | The subscription whose API Management services are read |
| `tenant_id` | no | no | The service principal's Microsoft Entra tenant |
| `client_id` | no | no | The service principal's application (client) ID |
| `client_secret` | yes | no | The service principal's secret. Set all three of `tenant_id`, `client_id` and `client_secret`, or none; with none, the engine uses its `DefaultAzureCredential` only if `ARTHUR_ENGINE_AZURE_API_MANAGEMENT_ALLOW_DEFAULT_CREDENTIAL=true` is set |

The principal needs the `API Management Service Reader Role` on the subscription. Use
`query: ""` and `query_language: none`.

The scan lists the subscription's API Management services, then each service's APIs,
through Azure Resource Manager at API version `2025-09-01-preview`, the first that says
which APIs are MCP servers. Each API of type `mcp` is one event with
`detection: registered`. `external_id` is the API's Resource Manager id in lower case,
and `last_seen` is when the API was last modified. `tools` lists the tools of a server
that API Management built from a REST API; a server it passes through to keeps its
tools upstream and has none in the event. The address of what is behind a server and its
policies are never read. Nothing in API Management says who calls a server, so there is
no `used_by`. An API's non-current revisions are skipped, and an MCP server Azure gives
no modification time for is skipped with a job-log warning.

The lookback window is not applied: the list is an inventory. A service the principal
cannot read is a warning and the rest of the scan goes on; a refused credential, or
every service refused, fails the scan. Azure API Center, which can also register MCP
servers, is not read.

#### `splunk_enterprise` — Splunk Enterprise

Runs the config's SPL as a search job over the lookback window.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `base_url` | no | yes | The management port, e.g. `https://splunk.example.com:8089`; must be `https://` |
| `auth_token` | yes | yes | A Splunk authentication token |
| `ca_certificate` | no | no | PEM; trusted in addition to the system CAs |
| `tls_verification` | no | no | `full` (default), `ca_only` (issuer only, against `ca_certificate` — for Splunk's default certificate), or `off` |

Use `query_language: spl`. The query names its output columns itself (`table` /
`rename`): every row needs `external_id`, `name` and `last_seen`, and may carry the other
columns of the discovery output contract; a column the contract does not describe fails
the scan as `not_configured`.

#### `elastic_security` — Elastic Security

Runs the config's ES|QL over the lookback window. Query DSL is refused.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `elasticsearch_url` | no | yes | Must be `https://` |
| `api_key` | yes | yes | The key's `encoded` value (base64 of `id:api_key`) |
| `ca_certificate` | no | no | As for Splunk |
| `tls_verification` | no | no | As for Splunk; `ca_only` suits Elasticsearch's auto-generated certificate |

Use `query_language: esql`, and name the output columns with `STATS ... BY`, `EVAL`,
`RENAME` and `KEEP`, to the same contract as Splunk. `_query` returns one capped answer;
a result that hits the cluster's row cap is reported in the log rather than published as
complete.

`llm_models`, `tools` and `sub_agents` may be a string or a multivalue of strings (what
`VALUES()` returns), `data_sources` likewise for URLs; each value becomes one entry.

##### Sample: Kong Gateway logs

Self-hosted Kong Gateway has no usage API. When its `http-log` plugin ships to
Elasticsearch and the `ai-proxy` plugin logs statistics (`logging.log_statistics: true`),
this query lists one agent per Kong consumer and the models it was served:

```esql
FROM kong-ai-logs
| WHERE consumer.id.keyword IS NOT NULL AND ai.proxy.meta.plugin_id.keyword IS NOT NULL
| EVAL model = CASE(
    response.status < 400 AND ai.proxy.meta.response_model.keyword IS NOT NULL,
    CONCAT(ai.proxy.meta.provider_name.keyword, "/", ai.proxy.meta.response_model.keyword),
    NULL)
| STATS last_seen = MAX(@timestamp),
        name = MAX(consumer.username.keyword),
        llm_models = VALUES(model)
    BY consumer_id = consumer.id.keyword
| EVAL external_id = CONCAT("kong:kong:8000:", consumer_id),
       name = COALESCE(name, consumer_id),
       llm_models = MV_SORT(llm_models)
| KEEP external_id, name, last_seen, llm_models
| SORT external_id
| LIMIT 10000
```

- Replace `kong-ai-logs` with your index, and `kong:8000` with your Kong proxy's host
  (port omitted when 443). It namespaces the consumer id, so two gateways never share an
  agent. Never change it once scanned: the `external_id` is the agent's permanent key.
- Rows without a consumer (a refused or missing key) are not agents and are dropped, as is
  traffic on routes without `ai-proxy`. An `ai-proxy` request answered 400 or above
  counts toward `last_seen` but adds no model.
- `LIMIT 10000` is Elasticsearch's default maximum for one query; without it the cluster
  stops at 1,000 rows. More consumers than that need a narrower query.
- The key needs `read` on that index only. The query reads no request headers or bodies.

#### `aws_network` — AWS network logs (read from Amazon CloudWatch Logs)

Reads network logs from CloudWatch Logs log groups and reports each internal source seen
calling a host known to serve model inference (OpenAI, Anthropic, Amazon Bedrock, Azure
OpenAI and AI Foundry, Gemini and Vertex AI, Mistral, Cohere, Groq, OpenRouter, Together,
DeepSeek, xAI, Perplexity, Fireworks), or one of the source's own hosts or ranges. One
record per EC2 instance; else per network interface (default VPC flow logs name one);
else per address in its VPC. A line naming only an address and no VPC is counted in the
log and skipped, since the same address in two VPCs is two hosts.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `region` | no | yes | Region of the log groups, e.g. `us-east-1` |
| `log_group_names` | no | yes | Comma-separated log groups, up to 20; a log group shared into a monitoring account by its ARN |
| `log_format` | no | yes | How lines are read: `route53_resolver_query_log` (Route 53 Resolver query logs, JSON), `vpc_flow_log_v2` (VPC Flow Logs, default version 2 format), or `custom` to use `extraction_regex` |
| `extraction_regex` | no | no | Required for `log_format: custom` and read only then. A regex with named groups: `src` and `dest` (a hostname or IP) required; `instance_id`, `interface_id`, `vpc_id`, `account_id`, `timestamp` (ISO 8601 or epoch) optional. `(?P<name>…)` or `(?<name>…)`; at most 2048 characters |
| `access_key_id` | no | no | IAM access key ID; set with `secret_access_key`, or leave both empty to use the engine's own AWS credentials, which needs `ARTHUR_ENGINE_AWS_NETWORK_ALLOW_DEFAULT_CREDENTIALS=true` on the engine |
| `secret_access_key` | yes | no | The key's secret |
| `role_arn` | no | no | An IAM role to assume with that credential before reading |
| `external_id` | no | no | Sent when assuming `role_arn` |
| `extra_inference_hosts` | no | no | Comma-separated, up to 100: hosts (`*` stands for part of one label; a host also matches its subdomains) or IP addresses and CIDRs, such as an internal LLM gateway |

The credential (or `role_arn`) needs only `logs:FilterLogEvents` on the log groups;
assuming `role_arn` also needs `sts:AssumeRole` on it.

Use `query: ""` and `query_language: none`: the extractor is a field of the source, and a
config's query is ignored. The lookback window is the time range read; `0` reads
everything the log groups retain. A scan reads at most 1,000,000 events; one at that cap
is reported in the log rather than published as complete. Lines are matched in the
engine, each with a 50 ms limit and a 16 KiB length cap, so a regex that backtracks
badly skips lines (counted in the job log) instead of holding the scan.

VPC Flow Logs carry only addresses, and the large providers serve from shared CDN
addresses, so with `vpc_flow_log_v2` only `extra_inference_hosts` ranges match. A source
identified by address is weaker evidence than an instance: Lambda functions, containers
and pods share and reuse VPC addresses.

#### `gcp_network` — GCP network logs (read from Cloud Logging)

Reads one project's Cloud DNS query logs and VPC flow logs from Cloud Logging and reports
each workload seen calling a host known to serve model inference (the same built-in list
as `aws_network`), or one of the source's own hosts or ranges:

- a Compute Engine VM, named by its own DNS lookups: one record per VM, scope
  `<project>/<zone>`;
- a Cloud Run service or job, named by the VPC flow records of its egress
  (`src_serverless_details`): one record per service or job (`run/services/<service>`,
  `run/jobs/<job>`), scope `<project>/<region>`. A job execution is folded into its job
  when the region's jobs can be listed.

A flow record names only an address, so it is labelled by the DNS answers in the same
window: an address a lookup got for a known inference host is that host. An address that
also answered for another host (Google's shared front ends answer for every
`googleapis.com` host) cannot say which was called, and its flows are counted in the log,
not reported. Only lookups that got an answer (`NOERROR`) are read.

A GKE pod cannot be named: its lookups are made by the node and its egress is masqueraded
to the node's address, so neither log names the pod. A GKE node appears as the VM it is.

Both logs must be on, and neither is by default: Cloud DNS logging is a DNS server policy
on the VPC network, and flow logs a setting on each subnet. Under Shared VPC both are
written to the host project, so that is the project a source names.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `project_id` | no | yes | The project **ID** whose logs are read; the host project under Shared VPC |
| `service_account_key` | yes | no | A service account JSON key. Without one, the engine uses Application Default Credentials only if `ARTHUR_ENGINE_GCP_NETWORK_ALLOW_ADC=true` is set |
| `extra_inference_hosts` | no | no | As for `aws_network` |

The service account needs `roles/logging.viewer` on the project, which reads both logs
(`entries.list`). `roles/run.viewer` is optional: it lets the scan list Cloud Run jobs so
an execution is folded into its job. Without it the listing is refused, the scan logs a
warning, and the record is named by the execution.

Use `query: ""` and `query_language: none`; a config's query is ignored. The lookback
window is the time range read; `0` reads the last day, not everything the logs retain. A
scan reads at most 200,000 entries from each log and warns when it stops there. Cloud
Logging allows 60 `entries.list` requests a minute per project, shared with every other
reader, so a 429 or a server error is retried with backoff; any other refusal or failure
of a log read fails the scan with Google's status. A scan that sees no DNS lookups at all
warns that Cloud DNS logging may be off.

#### `litellm` — LiteLLM proxy

Reads the proxy's request log (`GET /spend/logs/v2`) over the lookback window and reports
one record per caller seen in it. A key that sent nothing in the window is not a record.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `base_url` | no | yes | The proxy, e.g. `https://litellm.example.com:4000`; must be `https://` |
| `api_key` | yes | yes | A key created for a user with the `proxy_admin_viewer` role. Not the master key |
| `ca_certificate` | no | no | As for Splunk |
| `tls_verification` | no | no | As for Splunk; `ca_only` needs `ca_certificate` |

Use `query: ""` and `query_language: none`; a config's query is ignored. The lookback
window is the time range of requests read; `0` reads everything the proxy retains. A
scan reads at most 250,000 request log rows and says so when it stops there.

Which caller a request is, strongest first:

- a key bound to an agent (`agent_id` on the key): that agent, a registered agent;
- an unbound key sending `X-LiteLLM-Agent-Id`: that agent id, a claimed agent. An id
  bound to a different key is counted on the sending key's own record instead;
- any other request: its key, by the proxy's hash of it, never the key or its alias.

A request rejected for an invalid key is skipped and counted. A refused request (a model
the key may not use) counts toward its key's `last_seen` but adds no model, and never
makes a record of its own. An MCP tool call adds its tool to its caller's record. A key
that only calls tools, such as a coding agent whose model requests go to the provider
directly, is a caller too: a tool call that succeeded makes the record when no model
request did, and that record has tools and no models. A failed tool call or a listing
of tools never makes one.

Each MCP server a tool call names is reported as an
[MCP server event](#what-the-destination-receives), with the tools called on it and the
callers that called it, as `detection: called`. A server is reported even when every
call to it failed and so its caller has no record. The scan reads the server's name from
the request log and never the call's arguments or result; a tool call that succeeded
and names no server is counted in a job-log warning.

A server registered on the proxy that nothing called in the window is reported too, as
`detection: registered`, from `GET /v1/mcp/server`. It has the `external_id` it would
have if called, so a server keeps one identity either way, and its `last_seen` is when
it was last changed on the proxy. The scan reads only each server's name and that time,
never its address or command. The list holds the servers the proxy shows the scan's
key, which may be fewer than it has. When the proxy refuses the list or does not serve
it, only called servers are reported and the job log says so.

The proxy gives no time for a server defined in its config file. Such a server is
reported with the scan's time as its `last_seen`, so that time moves on every scan and
says when the server was seen registered, not when it last changed. The job log counts
them.

The key needs `proxy_admin_viewer`: the scan first calls `GET /user/list`, which answers a
key without the role 403, then `GET /key/list` for the keys' agent bindings. It calls no
write route and reads no request or response bodies. The proxy writes its request log
20-60 s after each request, so a scan right after traffic may not see it yet.

#### `kong` — Kong Gateway MCP servers

Lists the MCP servers a self-hosted Kong Gateway serves or fronts, from its Admin API.
It reports [MCP servers](#what-the-destination-receives) and no agents, so it exists
only in standalone mode. Konnect is not read.

| Field | Secret | Required | Notes |
|---|---|---|---|
| `base_url` | no | yes | Kong's Admin API, `https://host:port`; not its proxy port or Kong Manager |
| `admin_token` | yes | yes | The RBAC token of a Kong admin with the `read-only` role in every workspace to scan. Sent as the `Kong-Admin-Token` header |
| `ca_certificate` | no | no | As for `litellm` |
| `tls_verification` | no | no | As for `litellm` |

Use `query: ""` and `query_language: none`.

The scan lists the workspaces, then every plugin in each, and reads the `ai-mcp-proxy`
plugins. One whose mode is `passthrough-listener`, `conversion-listener` or `listener`
is an MCP server and one event, with `detection: registered`. One whose mode is
`conversion-only` only defines tools for a `listener` to serve, and is counted in the
job log. So is a disabled plugin.

`external_id` is `kong:{host}:{workspace}:mcp_server:{plugin id}`. The server is named
by the plugin's instance name, else by its route's name, else by the plugin id.
`last_seen` is when the plugin was last updated. `tools` lists the tools a
`conversion-listener` defines, each by its `name` or else its `annotations.title`; a
`passthrough-listener`'s tools are upstream and a `listener`'s belong to other plugins,
so neither has any in its event, even where a `passthrough-listener` names some
upstream tools to set access for them. Kong's Admin API does not record who called a
server, so there is no `used_by`.

A plugin's `config` also holds session-store passwords and the headers its tools send
upstream. The scan reads the mode and the tools' names from it and nothing else.

The lookback window is not applied: the list is an inventory. A workspace the token
cannot read is a warning and the rest of the scan goes on; a rejected token, or every
workspace refused, fails the scan.

### Destination

Exactly one. Every HTTP destination (`splunk_hec`, `elasticsearch`, `webhook`) has:

| Key | Default | |
|---|---|---|
| `url` | | Must be `https://` unless `allow_insecure_http: true` |
| `tls_verification` | `full` | `full`, `ca_only` or `off`, as for a Splunk source; quote `"off"` or YAML reads it as false |
| `ca_certificate` | | PEM, inline or `{file: path}`; required by `ca_only` |
| `allow_insecure_http` | `false` | The destination's credentials travel with every request |
| `batch_size` | `100` | Events per request |
| `timeout_seconds` | `30` | Per request |

A request that fails with 429, a 5xx, or a connection error is retried up to three
times, honouring `Retry-After` up to 30 seconds. Any other answer that is not a 2xx
fails the batch at once, as does a certificate the engine does not trust.

Splunk's default HEC certificate (`SplunkServerDefaultCert`) names no host, so `full`
refuses it even with its CA. Use `tls_verification: ca_only` with `ca_certificate` set
to the CA that signed it (`$SPLUNK_HOME/etc/auth/cacert.pem` for the default one) rather
than turning verification off. `off` is logged as a warning at startup.

Redirects are not followed: following one would re-send the events and the
destination's headers to an address nobody configured. A 3xx fails the batch with its
status — point `url` at the address it redirects to.

#### `splunk_hec` — Splunk HTTP Event Collector

| Key | Default | |
|---|---|---|
| `token` | | HEC token (secret) |
| `index` | the token's default | |
| `source` | `arthur-ml-engine` | |
| `sourcetype` | `arthur:discovered_agent` | |

Point `url` at the `/services/collector/event` endpoint. Each event's HEC `time` is when
it was observed. Indexer acknowledgement is not used: a 200 means HEC accepted the batch.

#### `elasticsearch` — Elasticsearch and Elastic Security

| Key | Default | |
|---|---|---|
| `api_key` | | API key (secret): the `encoded` value from `POST /_security/api_key`, or `id:api_key` |
| `username`, `password` | | Basic auth instead of `api_key`; `password` is a secret. Set one or the other |
| `index` | `logs-arthur.discovery-default` | An index, alias or data stream |
| `pipeline` | | An ingest pipeline to run each document through |

Point `url` at the cluster (`https://host:9243`, with a path for one behind a gateway);
the engine sends to its `_bulk` endpoint. Each document is the event with `@timestamp`
set to when it was observed, written with `create`. The default index matches
Elasticsearch's built-in `logs-*-*` template, so the data stream is created on the first
write with no setup; it then shows up in Elastic Security wherever `logs-*` is searched.

The credentials need `create_doc` on the index, and `auto_configure` too if the engine's
first write is what creates the data stream:

```json
POST /_security/api_key
{
  "name": "arthur-discovery",
  "role_descriptors": {
    "arthur-discovery": {
      "indices": [{"names": ["logs-arthur.discovery-*"], "privileges": ["create_doc", "auto_configure"]}]
    }
  }
}
```

`_bulk` answers 200 even when it refuses documents, so the engine reads the answer for
each document:

- **Refused for what it holds** (a field the index's mapping cannot take, a `pipeline`
  that fails on it): the agent is reported in the scan outcome's `failed_records`, with
  Elasticsearch's error type as `reason` and its message as `detail`, and the rest of
  the scan carries on. It is not sent again; a re-send would be refused the same way.
- **Refused with 429 or 503** (the cluster shedding load): only those documents are sent
  again, within the same three attempts as a failed request. Still refused after the
  last, they fail the scan as an unreachable destination would.
- **Refused with 401, 403 or 404** (credentials that cannot write to `index`, or an
  index that does not exist and may not be created): the scan fails with
  `publication_failed`, since every document names the same index.

A `pipeline` that does not exist is refused per document as a plain 400, so it shows up
as every agent in `failed_records` with `reason: illegal_argument_exception`, rather
than as a failed scan.

An answer that is not a bulk response with one result per document sent, as from a proxy
answering for the cluster, fails the batch.

#### `webhook` — any HTTPS endpoint

| Key | Default | |
|---|---|---|
| `headers` | `{}` | Sent with every request; values are treated as secrets |

Each request is a `POST` of a JSON array of events.

#### `csv` — a CSV file on the engine's filesystem

| Key | Default | |
|---|---|---|
| `path` | | The file to append to; a relative path is resolved against the config file's directory, as a `{file: ...}` reference is |

Each discovered agent is appended to the file as one row (see
[What the destination receives](#a-csv-file)). The file and its directory are created if
missing, and the header is written only when the file is new or empty. A file that
already starts with a different header, or one the engine cannot open for writing, stops
the engine at startup rather than mixing two layouts in one file; move the old file aside
or point `path` at a new one. A write that fails (a full disk) fails that batch with
`publication_failed`.

Scan outcomes are not written to the file — they are a different shape from an agent —
so `emit_scan_outcomes` has no effect here. Every scan's outcome is still logged to
stdout as its `discovery_scan_outcome` line.

In a container, mount a directory the engine can write to and point `path` into it: the
image runs as UID `65532`, so on a Linux host the directory has to be writable by that
UID (`chown 65532:65532 output`). The
[Docker Compose example](../../deployment/docker-compose/ml-engine-standalone-discovery/README.md)
mounts `./output` at `/var/lib/arthur/discovery` for this.

## A newer catalog without an upgrade

The engine ships with a catalog, and an upgrade brings a newer one. Set
`ML_ENGINE_DISCOVERY_CATALOG_URL` and the engine also pulls the newest catalog
[ai-detection-spec publishes](https://github.com/arthur-ai/ai-detection-spec/blob/main/docs/catalog-channel.md)
between its releases, so an agent added there is found without waiting for an engine
release:

```
ML_ENGINE_DISCOVERY_CATALOG_URL=https://ai-detection-spec.arthur.ai
```

- **Unset, the engine makes no request** and matches with the catalog it ships with.
- **A pull sends nothing about the engine, its sources or what a scan found.** It is
  three GETs of public files, about once an hour, through `HTTPS_PROXY` when that is set.
- **The engine trusts a pulled catalog by its publisher's signature**, checked against a
  key the engine ships with, and uses it only when it is newer than the shipped one.
- **A source with a catalog of its own in `query` keeps that catalog.** The pulled one is
  for sources whose `query` is `""`.
- **A pull that fails never fails a scan.** The scan matches with the last catalog pulled,
  or the shipped one, and [its outcome](#the-catalog-a-scan-matched-with) says which and
  why.
- **A pulled catalog is held in memory.** After a restart the engine matches with the
  shipped catalog until its first pull works, and until then a scan does not find an
  agent only the newer catalog names.

A pulled catalog adds an agent, a framework or an MCP server, or a new identifier for a
known one, and matches it against the evidence the collector already sends. A new kind of
evidence still needs a newer collector and a newer engine.

## What the destination receives

Every event says what it is and where it came from. `schema_version` changes only when a
field changes meaning or goes away.

Each kind of thing a scan finds is an event type of its own, `arthur.discovery.<class>`,
holding the record under the class's name: an agent, an MCP server, an agent framework.
So a search or an alert on agents never counts the others, and a destination that meets a
type it does not know yet can store it without mistaking it for one it does. More classes
may be added; a new one comes with its own type and its own count on the outcome, and does
not change `schema_version`.

A discovered agent, one per agent per scan:

```json
{
  "event_type": "arthur.discovery.agent",
  "schema_version": 1,
  "observed_at": "2026-10-07T18:00:00.123456+00:00",
  "source": {
    "id": "6b0f…",
    "name": "vertex-prod",
    "vendor": "gcp_vertex",
    "config_name": "agent-engines"
  },
  "agent": {
    "external_id": "projects/123456789012/locations/us-central1/reasoningEngines/111…",
    "name": "personal-assistant",
    "last_seen": "2026-10-07T17:58:12+00:00",
    "...": "everything else the source reported; fields it cannot see are left out"
  }
}
```

A discovered MCP server, one per server per scan, from a source that can see them
(today `litellm`, `aws_bedrock`, `azure_api_management`, `gcp_agent_registry`, `kong`,
and the sources that read machines: `jamf_pro`, `gcp_compute_engine`, `aws_ec2` and
`local`). It is never sent as an agent, so a search or an alert on
`arthur.discovery.agent` does not count servers:

```json
{
  "event_type": "arthur.discovery.mcp_server",
  "schema_version": 1,
  "observed_at": "2026-10-07T18:00:00.123456+00:00",
  "source": {"id": "6b0f…", "name": "llm-gateway", "vendor": "litellm", "config_name": "requests"},
  "mcp_server": {
    "external_id": "litellm:litellm.example.com:4000:mcp_server:github",
    "name": "github",
    "last_seen": "2026-10-07T17:58:12+00:00",
    "detection": "called",
    "tools": [{"name": "github-get_issue", "arguments": []}],
    "used_by": ["litellm:litellm.example.com:4000:virtual_key:9f3b…"]
  }
}
```

| Field | Meaning |
|---|---|
| `external_id` | The server where this source saw it. The same server behind two gateways, or on two machines, is two events; dedupe on it with `source.id`, as for an agent |
| `detection` | How the source knows the server is there. From a gateway or a registry: `called`, tool calls to it passed through the gateway; `registered`, it is in a gateway's or a registry's own list of servers, called or not. From a machine, the strongest it showed: `running`, a process of it is running; `configured`, an MCP client's configuration names it; `installed`, its package is there and nothing runs or configures it. A value not listed here may be added; treat one you do not know as the server being there |
| `tools` | The tools the source saw on it, named as they are in an agent's `tools`. Left out when it saw none |
| `used_by` | The `agent.external_id` of each agent in the same scan seen using the server. Left out when the source cannot name one, which is not the same as nobody using it: a machine cannot tell which agent launched a server |
| `creation_source` | What the source observed, in the shape an agent's carries: from a machine, the device, where the server's package or process is (`install_path`, `occurrences`) and the machine's name and user. Left out by a gateway or a registry |

A server on a machine has `external_id` `{device}:{catalog id}`, as an agent there does,
and its identity is the catalog's, so the same server installed by `npx` and configured in
Claude Code is one event. The catalog lists the MCP servers it can recognise
([ai-detection-spec](https://github.com/arthur-ai/ai-detection-spec)); a server it does
not list is not reported from a machine.

The collector finds a server on a machine by its package or its running process. It does
not read MCP clients' configuration files, which is upstream's opt-in `--mcp` branch, so a
server known only by its remote endpoint, such as Linear's or Sentry's, is not seen from a
machine, and `configured` appears only in an inventory written with that branch.

A discovered agent framework, one per framework per machine per scan, from the sources
that read machines. A library an agent is built with, such as LangChain or the Vercel AI
SDK, found where it is installed: it says an agent may be built there, never that one
is, so it is never counted as an agent:

```json
{
  "event_type": "arthur.discovery.agent_framework",
  "schema_version": 1,
  "observed_at": "2026-12-16T18:00:00.123456+00:00",
  "source": {"id": "8c2e…", "name": "all-macs", "vendor": "jamf_pro", "config_name": "managed"},
  "agent_framework": {
    "external_id": "6F1A2B3C-0000-4000-8000-0123456789AB:langchain",
    "name": "LangChain",
    "last_seen": "2026-12-16T17:42:10+00:00",
    "runs_on": "endpoint",
    "platform": "darwin",
    "creation_source": {
      "vendor": "jamf_pro",
      "address": {"instance": "6F1A2B3C-…", "resource_kind": "pip", "resource_id": "langchain"},
      "observations": {
        "install_path": "~/proj/.venv/lib/python3.12/site-packages",
        "occurrences": [
          {"kind": "pip", "path": "~/proj/.venv/lib/python3.12/site-packages", "version": "1.4.7"},
          {"kind": "pip", "path": "~/other/.venv/lib/python3.12/site-packages", "version": "0.3.21"}
        ],
        "version": "1.4.7",
        "host_name": "nadia-mbp",
        "...": "the rest of what an agent's observations carry"
      },
      "type": "ENDPOINT"
    }
  }
}
```

`occurrences` lists each project or environment the framework is installed in, up to a
cap, and is empty when there is one, which `install_path` and `version` already name.

A scan's outcome, one per scan when `emit_scan_outcomes` is on, so a source that stops
working is visible where its agents are:

```json
{
  "event_type": "arthur.discovery.scan_outcome",
  "schema_version": 1,
  "observed_at": "2026-10-07T18:00:04.5+00:00",
  "source": {"id": "6b0f…", "name": "vertex-prod", "vendor": "gcp_vertex", "config_name": "agent-engines"},
  "outcome": {
    "succeeded": true,
    "records_published": 12,
    "mcp_servers_published": 3,
    "agent_frameworks_published": 0,
    "reports": ["agent", "mcp_server"],
    "batches_published": 1,
    "records_failed": 0,
    "failed_records": [],
    "error": null,
    "error_code": null,
    "started_at": "…",
    "finished_at": "…",
    "...": "the same payload the engine logs for the scan"
  }
}
```

`records_published` counts agents alone; every other class has its own count,
`<class>s_published`, present on every outcome with 0 included. `reports` lists the
classes the source can report at all, so a 0 there can be read: a source that reports
`mcp_server` and published none sent none, while one that does not report it could not
have seen any. Sent is not found: one the destination refused is in `failed_records`
below, and `reports` says what a source can see, not that it sees all of it (a machine
sees an MCP server only by its package or process). A source starts reporting a class when the engine it runs on learns to,
so the first outcome whose `reports` holds a class is when that class's events begin,
and the right time to start treating a newly seen one as new.

`failed_records` lists each agent, MCP server or framework the destination refused on its own, as
`{"external_id": "…", "reason": "document_parsing_exception", "detail": "…"}`, while
the rest of the scan's records were delivered. Only a destination that answers per event
(`elasticsearch`) refuses one this way.

`error_code` is one of `invalid_job`, `unsupported_vendor`, `not_configured`,
`credentials_unavailable`, `authentication_failed`, `permission_denied`,
`provider_error`, `publication_failed`, `cancelled` or `internal_error`. Errors never
carry the source's credentials or the destination's secrets.

`denied_scopes` lists the parts of an organization-wide scope the scan was refused and
read past, each as `{"scope": "projects/acme-dev-456", "reason": "permission_denied"}`:
a project under a Compute Engine source's organization or folder, an AWS account
(`123456789012`) whose member role could not be assumed, or an account and region
(`123456789012/eu-west-1`). `reason` is `permission_denied` or `unreachable`. A scan
succeeded with denied scopes is a scan that did not see all of its scope, which a
destination should alert on. The list is empty for a source whose scope is one thing,
which fails the scan instead.

<a id="the-catalog-a-scan-matched-with"></a>
A source that matches with the catalog (`jamf_pro`, `local`, `gcp_compute_engine`,
`aws_ec2`, `aws_containers`, `gcp_containers`) adds `catalog` to the outcome: the catalog
the scan matched with, and how the engine's latest attempt to
[pull a newer one](#a-newer-catalog-without-an-upgrade) ended. It is what tells a scan
that found nothing new from an engine that could not fetch the catalog naming it:

```json
"catalog": {
  "sha": "ec8b287afa5a",
  "origin": "channel",
  "format": "ai-detection-spec/0.6",
  "commit": "fe850a4fec4d2d44e3236946f22f98894d2d8a13",
  "sequence": "971",
  "channel": "ok",
  "channel_checked_at": "2026-12-21T22:06:32.864466+00:00",
  "channel_current": "0.6"
}
```

`origin` is `config` (the source's `query`), `channel` (pulled) or `shipped`. `sha` is
the first 12 hex digits of the catalog's SHA-256. `commit` is the ai-detection-spec commit
the catalog was exported from, and `sequence` that commit's place in its history: the
higher sequence is the newer catalog, and a catalog released before the channel existed
has none. `channel` is null when `origin` is `config`, and otherwise one of:

| `channel` | What happened | What to do |
|---|---|---|
| `off` | No URL is set, so nothing was asked | |
| `ok` | A catalog was pulled and checked, and the scan matched with it | |
| `not-newer` | A catalog was pulled and checked, and the shipped one is as new, so the shipped one ran. Usual after an upgrade | |
| `frozen` | A catalog was pulled and checked, and it is the last one this engine's format gets: ai-detection-spec now writes the format in `channel_current`. The scan matched with the pulled catalog or, where that one is as new, the shipped one | Upgrade to an engine that reads that format, once one is released |
| `no-key` | The engine was built from an ai-detection-spec release older than the channel, and has no key to check a pull with | Upgrade the engine |
| `timeout`, `unreachable`, `http:<status>` | The site did not answer, or answered with that status | Check the URL and the engine's route out |
| `sha256` | The catalog served is not the one the signed index names. Seen for a few minutes after ai-detection-spec deploys | Alert if it lasts |
| `signature`, `index`, `older-index`, `no-format`, `too-large`, `refused`, `older` | The site answered with files the engine does not trust or cannot use | Check that the URL is the channel's, and that nothing between the engine and the site rewrites them |
| `error` | The engine failed while pulling, in a way it has no other word for | Report it, with the engine's log line that names the failure |

Every value from `no-key` down leaves the scan on the last catalog pulled, or on the
shipped one, and `origin` says which. `channel_checked_at` is when that attempt ended.

A source that reads machines (`jamf_pro`, `gcp_compute_engine`, `aws_ec2`, `local`) adds
`device_coverage` to the outcome: how many machines it read, decoded and could not read,
the unreadable ones by reason, and **each unreadable machine by identity**, which is the
finding a destination should alert on, since a machine the scan cannot see is where
unmanaged AI sits:

```json
"device_coverage": {
  "devices_read": 412,
  "devices_decoded": 380,
  "devices_unreadable": 32,
  "unreadable_by_reason": {"never-reported": 30, "osconfig-disabled": 2},
  "unreadable_devices": [
    {
      "device_key": "4823710983451",
      "name": "build-1",
      "location": "acme-prod-123/us-central1-a",
      "reason": "osconfig-disabled",
      "last_reported": null
    }
  ],
  "unreadable_devices_truncated": 0,
  "...": "the scope counts"
}
```

| Field | Meaning |
|---|---|
| `device_key` | The carrier's own stable id: a Jamf management id, a Compute Engine instance id, an EC2 instance id |
| `name` | What the carrier shows for it: the computer name, the VM name, the `Name` tag |
| `location` | Where the carrier addresses it: `project/zone` on Compute Engine, `account/region` on EC2, absent for an MDM |
| `reason` | The reason it was counted under in `unreadable_by_reason` |
| `last_reported` | When the machine last reported, from its status line or the MDM's report date; absent when neither says |

The list holds at most 1,000 machines per scan; `unreadable_devices_truncated` is how
many more were counted and not listed. No attribute value, payload or
credential is ever in it.

The same agents arrive on every scan: each scan sends what the source reports now, and
the destination dedupes on `agent.external_id` and `source.id` if it needs to.

### A CSV file

A `csv` destination writes each discovered-agent event as one row, UTF-8, with these
columns in this order. MCP server events are not written to the file; use a JSON
destination to receive them.

| Column | From the event |
|---|---|
| `observed_at` | `observed_at` |
| `source_id`, `source_name`, `source_vendor`, `source_config_name` | `source.id`, `source.name`, `source.vendor`, `source.config_name` |
| `external_id`, `name`, `last_seen`, `runs_on`, `platform`, `task_id` | the same fields of `agent` |
| `creation_source_type`, `creation_source_vendor` | `agent.creation_source.type` (`CLOUD`, `SIEM`, `ENDPOINT`, `NETWORK`) and `.vendor` |
| `address_instance`, `address_scope`, `address_resource_kind`, `address_resource_id` | `agent.creation_source.address.*` |
| `host_name`, `host_group`, `os_version`, `assigned_user`, `install_path`, `version`, `classification` | `agent.creation_source.observations.*` |
| `llm_models`, `tools`, `sub_agents` | each item's `name` |
| `data_sources` | each item's `url` |
| `network_destinations` | each of `agent.creation_source.destinations`' `host` (network sources) |
| `identity_basis` | `agent.creation_source.identity_basis` (gateway callers) |
| `permissions`, `service_names` | `agent.creation_source.observations.*` |

A list is joined into one cell with `; `. **An empty cell means the source did not report
that field: read it as unknown, not as none.** A list the source reported as empty is an
empty cell too, so where that difference matters, use a JSON destination. What the row
leaves out (tool arguments, each destination's provider, `occurrences`, the address's
`query`) is in the JSON event the other destinations receive.

A cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return is written with a
leading `'`, so a spreadsheet shows an agent's name or path as text instead of running it
as a formula.

Rows are only ever appended, and every scan writes a row for every agent it sees, so the
same agent repeats once per scan. To get the current inventory, keep the row with the
latest `observed_at` for each `source_id` and `external_id`.

## Running it

With Docker Compose, see
[`deployment/docker-compose/ml-engine-standalone-discovery`](../../deployment/docker-compose/ml-engine-standalone-discovery/README.md).

With Docker directly, mount the config and its secrets and point the engine at them:

```bash
docker run --rm \
  -e ML_ENGINE_DISCOVERY_CONFIG=/etc/arthur/discovery.yaml \
  -e SPLUNK_HEC_TOKEN \
  -v "$PWD/discovery.yaml:/etc/arthur/discovery.yaml:ro" \
  -v "$PWD/secrets:/etc/arthur/secrets:ro" \
  --stop-timeout 30 \
  arthurplatform/ml-engine:latest
```

For a `csv` destination, also mount a directory the engine can write to, e.g.
`-v "$PWD/output:/var/lib/arthur/discovery"`.

From a checkout, after the developer setup in the [README](../README.md):

```bash
ML_ENGINE_DISCOVERY_CONFIG=./discovery.yaml uv run python src/ml_engine/job_agent.py
```

The health check on port `7492` (`GET /health`) works as it does in Platform mode.

## How scans are scheduled

- Every (source, config) pair runs at startup (or one `interval` in, without
  `run_on_start`), then again one `interval` after each run **started**.
- A run still going when its next one is due is not doubled up; the next starts as soon
  as it ends.
- At most `max_concurrent_scans` run at once; when more are due, the most overdue goes
  first.
- A run still going after `scan_timeout` is told to stop (Jamf, Splunk and Elastic stop
  at their next safe point and report `cancelled`) and stops counting against
  `max_concurrent_scans`, so a source that hangs cannot keep the others from running.
  A run that never reaches a safe point -- a vendor call that hangs -- cannot be killed;
  it is left running, logged, and its pair is not started again until it ends.
- A failed scan does not stop the engine. Its outcome is logged and, with
  `emit_scan_outcomes`, sent to the destination, and the pair runs again next interval.
- Records are sent as the connector produces them, so a scan that fails part-way keeps
  what it already sent.
- On `SIGTERM` or `SIGINT`, no new scans start, running ones are asked to stop (Jamf,
  Splunk and Elastic stop at their next safe point and report `cancelled`; Vertex
  finishes its listing), and the
  engine waits up to 15 seconds before exiting. A scan still running then is abandoned
  without an outcome. Give the container more than that to stop — Docker's default is
  10 seconds, so use `--stop-timeout 30` or `stop_grace_period: 30s`.

## Changing the config while it runs

The engine checks its config file every 5 seconds, and with it every file a
`{file: path}` reference reads, so a changed secret file counts too. A changed file is
loaded and validated whole, as at startup.

- **Sources apply at once.** A new (source, config) pair is scanned right away. A changed
  one is scanned again right away, or on its next run if it is running. A removed one
  that is running is told to stop.
- **`schedule`, `destination` and `emit_scan_outcomes` need a restart.** The engine
  logs that they changed and applies the file's sources anyway.
- **A file it can't use is ignored.** The engine logs why and keeps scanning with what
  it had, and tries again when the file next changes.
- **Edit the file in place.** A single file bind-mounted into a container stays the
  file the container started with if an editor saves by replacing it. Mount its folder
  instead, or use an editor that writes in place.
- **`.env` changes still need the container recreated.** A container's environment is
  fixed when it is created, so a new `${NAME}` value isn't seen until then. A secret
  in a `{file: path}` is seen at once.

## Asking for a scan now

Give the engine a token and it serves a small API for bringing a scan
forward, for a dashboard's "Scan now" button. Without it there is no such API.

| Variable | Default | |
|---|---|---|
| `ML_ENGINE_CONTROL_TOKEN` | unset: off | At least 32 characters; `openssl rand -hex 32` makes one |
| `ML_ENGINE_CONTROL_TOKEN_FILE` | unset | A file holding the token instead, such as a mounted secret |
| `ML_ENGINE_CONTROL_PORT` | `7494` | |
| `ML_ENGINE_CONTROL_HOST` | `0.0.0.0` | Every interface, so another container can reach it |

Every request needs `Authorization: Bearer <token>`.

- `GET /scans` lists every (source, config) pair: `source_id` (the `source.id` in its
  events), `source_name`, `vendor`, `config_name`, `status`, `last_started_at` and
  `next_due_at`. `status` is `running`, `waiting` (due, waiting for a free
  `max_concurrent_scans` slot), `scheduled`, or `stopping` (past `scan_timeout`, told to
  stop, not ended yet).
- `POST /scans/run` with `{"source_id": "...", "config_name": "..."}` makes the source's
  pairs -- or only the one named -- due now, and answers `202` with each one's status.
  `404` means no configured scan matches.

- `GET /config` gives the config file the engine runs: `path`, `loaded_at`, `error`
  (why the file as it is now couldn't be used, or `null`) and `restart_required` (the
  sections changed that wait for a restart).
- `POST /config/reload` applies the config file now if it has changed, rather than at
  the engine's next check (every 5 s), and starts every scan that is due and has a free
  slot. It answers with `config` (as `GET /config` gives it) and `scans` (as `GET /scans`
  does), so a dashboard that has just added a source sees it `running`, or `waiting` for
  a slot. A file the engine can't use is reported in `config.error`, as on a check.
- `GET /source-types` gives each vendor's form, from the Platform's discovery source
  types: its fields with their descriptions, which are secret and which are optional.
  `scripts/snapshot_discovery_source_types.py` refreshes the snapshot it serves.
- `POST /sources/test` with `{"source": {...}, "config_name": "...",
  "keep_secrets_from": "..."}` runs Test Connection: the same bounded, redacted preview
  the Platform's has, without publishing anything. `source` is a `sources` entry as the
  config file holds one, but its values are taken as they are: a `${NAME}` is text, and
  a `{file: path}` is refused. `keep_secrets_from` names a configured source of the same
  vendor whose secrets fill the ones `source` leaves blank, and whose values fill any
  field given as `null`, so a form that edits a source can test it without reading its
  secrets back. A kept secret goes only where the configured source sends it: if
  `source` changes a field that decides that (a URL, a CA certificate,
  `tls_verification`), the test is refused until the secret is given again. A source with
  none of its vendor's secrets would run as the engine's own identity where the engine
  allows that, so it is tested only when a configured source of that vendor has no
  secrets either and the same settings; otherwise save it and scan it.
  `"validate_only": true` checks `source` as the config file's loader would, without
  running a connector; the rule on kept secrets applies to it too.

An asked-for scan is an ordinary run. It waits for a free slot, a pair already running is
not started again (its status says `running`), and its next scheduled run is one
`interval` after it starts. The API changes no config. The token's holder can scan the
configured sources more often, and test a source with credentials it sends or with a
configured source's own, sent only where that source sends them. Treat the token like
those secrets, and publish the port only to what needs it: `ML_ENGINE_CONTROL_HOST=127.0.0.1`
where the caller shares the engine's network. A connection idle for 30 seconds is closed.

```bash
curl -s -H "Authorization: Bearer $ML_ENGINE_CONTROL_TOKEN" \
  -H 'Content-Type: application/json' -d '{"source_id": "..."}' \
  http://localhost:7494/scans/run
```
