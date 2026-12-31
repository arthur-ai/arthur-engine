# ML Engine

Job-based evaluation engine (Python 3.13). Polls the Arthur Platform for jobs, loads data through source connectors (S3, GCS, BigQuery, Snowflake, ODBC databases), and computes metrics. Flow: `job_agent.py` (polling) → `job_runner.py` (thread/process runners) → `job_executor.py` → `job_executors/*`.

Second mode: with `ML_ENGINE_DISCOVERY_CONFIG` set, `job_agent.main` runs standalone agent discovery instead — no Platform, no GenAI Engine. Flow: `standalone/discovery_config.py` (file) → `standalone/agent.py` (interval scheduler) → `standalone/scan.py` → the shared `run_source_scan` → `standalone/sinks/*` (Splunk HEC, Elasticsearch, webhook, CSV file). See [docs/standalone-discovery.md](docs/standalone-discovery.md).

## Commands

```bash
# The GenAI Engine client is generated, not committed — required before uv sync
cd scripts && ./openapi_client_utils.sh generate python && ./openapi_client_utils.sh install python && cd ..
./scripts/install_db_dependencies.sh     # ODBC / Oracle drivers

uv sync --group dev --group linters
uv run python src/ml_engine/job_agent.py
uv run pytest tests/unit
uv run mypy src/ml_engine
./scripts/lint.sh
```

Needs `ARTHUR_API_HOST`, `ARTHUR_CLIENT_ID`, `ARTHUR_CLIENT_SECRET` to talk to the platform.

## Gotchas

- Regenerate the GenAI Engine client whenever the GenAI Engine API changes.
- Job executors should be stateless and idempotent where possible.
- Health check endpoints must respond quickly — slow responses cause container restarts.
- Discovery connectors are listed in `discovery.source_connectors()` and must declare `SENSITIVE_FIELDS`, or standalone mode refuses them, and `REPORTS`, the `RecordClass`es they can produce; sink targets are listed in `standalone.sinks.Destination`, one module each.
- Anything a scan finds that is not an agent (an MCP server, an agent framework) is a `NonAgentRecord` subclass with its own `RecordClass`. The Platform sink and Test Connection drop every one, and standalone sends each class as its own event type. `tests/unit/job_executors/test_discovery_record_classes.py` lists what a new class must touch. Wiz is the exception: its workload inventory still reports frameworks and MCP technologies as agents, which are Platform tasks today, until the Platform decides what happens to those tasks.
- A connector with no Platform vendor goes in `discovery.standalone_connectors()` instead, so Platform executors never see it. `local` is one: it reads the endpoint collector's `inventory.json` from a mounted folder, for Deckard's quickstart, and depends on the collector still publishing that file under that name.
- `discovery/catalog_channel.py` pulls a newer catalog when `ML_ENGINE_DISCOVERY_CATALOG_URL` is set. A connector gets its matcher from `MatchesWithCatalog.load_matcher`, never `Matcher.from_source`, so the scan's outcome names the catalog it used. Every way a pull ends is a state in that file's closed list, and a new state needs a row in `docs/standalone-discovery.md`'s table.
- `discovery/_vendor/` is ai-detection-spec, vendored verbatim; never edit or format it. To move it, run `integrations/endpoint-ai-discovery/tools/vendor-queries.sh <tag>`, then `uv run python scripts/vendor_ai_detection_spec.py` here, which reads the tag from the endpoint's VERSION stamp.
