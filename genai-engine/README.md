# GenAI Engine

The GenAI Engine (formerly known as Arthur Shield) is **a tool for evaluating and benchmarking large language models (LLMs) and generative AI workflows**. It allows users to measure and monitor response relevance, hallucination rates, token counts, latency, and more. The engine also provides a simple way to **add guardrails to your LLM applications and generative AI workflows**. It has configurable metrics for real-time detection of PII or Sensitive Data leakage, Hallucination, Prompt Injection attempts, Toxic language, and other quality metrics. Arthur Engine can prevent these risks from causing bad user experience in production and negatively impacting your organization's reputation.

## Table of Contents

- [GenAI Engine](#genai-engine)
  - [Table of Contents](#table-of-contents)
  - [Getting Started](#getting-started)
    - [Quickstart](#quickstart)
    - [Usage Examples](#usage-examples)
  - [Documentation](#documentation)
  - [Multi-tenancy](#multi-tenancy)
  - [⚠️ Important Note for Intel Users](#️-important-note-for-intel-users)
  - [Developer Setup (for Mac)](#developer-setup-for-mac)
    - [Install the Python dependencies with uv](#install-the-python-dependencies-with-uv)
    - [Run Postgres](#run-postgres)
    - [Building the Docker image (`dockerfile`)](#building-the-docker-image-dockerfile)
    - [Alembic](#alembic)
      - [Set up variables for Alembic](#set-up-variables-for-alembic)
      - [Populate the Database Schema with Alembic](#populate-the-database-schema-with-alembic)
      - [Autogenerate script with changes](#autogenerate-script-with-changes)
    - [Run the app with an IDE (Visual Studio Code / Cursor example)](#run-the-app-with-an-ide-visual-studio-code--cursor-example)
    - [Run the app via the terminal](#run-the-app-via-the-terminal)
  - [Making your first commit](#making-your-first-commit)
    - [The git pre-commit hooks](#the-git-pre-commit-hooks)
    - [Pytest](#pytest)
    - [Security check for endpoints](#security-check-for-endpoints)
  - [Unit Tests](#unit-tests)
  - [Integration Tests](#integration-tests)
  - [Performance Tests](#performance-tests)
  - [Generate Changelog](#generate-changelog)
  - [Running the engine with the guardrail feature disabled](#running-the-engine-with-the-guardrail-feature-disabled)
  - [LLM prices and running the engine air-gapped](#llm-prices-and-running-the-engine-air-gapped)

## Getting Started

There are a several ways to run the GenAI Engine:

- [Docker Compose](docker-compose/README.md)
- [Cloudformation](cloudformation/README.md) for AWS deployment with Elastic Container Service (ECS)
- [Helm Chart](helm/README.md) for Kubernetes

Note: The GenAI Engine is currently limited to providing you with the guardrail features. The rest of the features are coming soon!

### Quickstart

1. Follow the [Docker Compose](../deployment/docker-compose/README.md) instructions to deploy the engine on your local machine
2. Once your `genai-engine` is up and running, navigate to its interactive API documentation at `/docs` via a browser
3. Create an API key by referring to [the API Authentication Guide](https://shield.docs.arthur.ai/docs/api-authentication-guide). Your admin key is the `GENAI_ENGINE_ADMIN_KEY` in the [docker-compose.yml](../deployment/docker-compose/genai-engine/docker-compose.yml) file. In the Docker Compose deployment, the admin key is also enabled to interact with all the API endpoints to quickly get started with exploring the capability.
4. Provide `/docs` the access to use the API endpoints by entering your new API key, via the "Authorize" button, located at the top right of the page
5. Create a new task (use case/LLM application) by expanding the `POST /api/v2/task` endpoint on the `/docs` page. Click on "Try it out", provide a task name, and click "Execute".
6. Configure evaluation rules in the newly created task with the `POST /api/v2/tasks/{task_id}/rules` endpoint
7. Run LLM prompt and generated response evaluations by using the task endpoints under the "Validation" section (`POST /api/v2/tasks/{task_id}/validate_prompt` and `POST /api/v2/tasks/{task_id}/validate_response/{inference_id}`). For the response validation endpoint, "context" must be provided for the hallucination rule if it's enabled. Hallucinations are generated responses characterized as incorrect or unfaithful responses given a user input and source knowledge (context). The context is often the Retrieval-Augmented Generation(RAG) data from your LLM application.

![Arthur GenAI Engine API](../docs/images/arthur-genai-api.png)

For more information, refer to the [User Guide](https://shield.docs.arthur.ai).

### Usage Examples

- [GenAI Engine client example notebooks](https://github.com/arthur-ai/example-shield-notebooks)
- [An example of protecting an Agentic Application with GenAI Engine](https://github.com/arthur-ai/shield-autogen-agent-demo)

## Documentation

- [User Guide](https://shield.docs.arthur.ai)
- API Documentation - (`/docs` on your GenAI Engine instance)
- [PostgreSQL connection settings](docs/postgres-connection.md) - the `POSTGRES_*` variables, and how to write a user or password with special characters
- [RDS IAM database authentication](docs/rds-iam-auth.md) - sign in to RDS or Aurora PostgreSQL without a database password

## Multi-tenancy

The engine supports multi-tenant organizations: tasks belong to exactly one org, and tenant API keys are scoped to a single org and reach all tasks within it. Admin API keys keep cross-org access. Existing single-tenant deployments are unaffected — all pre-existing tasks migrate into a `default` org automatically and existing admin keys continue to see everything.

Tenant provisioning is opt-in via the `GENAI_ENGINE_DEMO_MODE` environment variable (default off). When enabled, the public signup endpoint `POST /api/v2/tenant/signup` returns a fresh `(org, task, api_key)` bundle on each call; when disabled, it returns 404. **Customer production deployments should leave this flag off.**

See [`docs/MULTI_TENANCY_DESIGN.md`](docs/MULTI_TENANCY_DESIGN.md) for the full spec, schema changes, and the four enforcement patterns used across the endpoint surface.

## ⚠️ Important Note for Intel Users

**If you're using an Intel-based Mac or Windows/Linux system, please do NOT attempt to run the GenAI Engine locally.** The current setup is optimized for Apple Silicon (M1/M2/M3) Macs and may not work properly on Intel systems.

**Instead, please use the Vagrant development environment:**

1. See the [VAGRANT_README.md](../VAGRANT_README.md) in the root directory for detailed setup instructions
2. The Vagrant environment provides a Linux VM with all necessary dependencies
3. All services will be accessible from your local browser via port forwarding

This ensures a consistent development experience across all platforms.

## Developer Setup (for Mac)

### Install the Python dependencies with uv

1. Git clone the repo.
2. Install uv: uv is a Python dependency management tool. `pyproject.toml` is the descriptor.
   ```bash
   pip install uv
   ```
3. Load Python env and install dependencies/packages
   ```bash
   uv sync
   ```
   To add (or upgrade) a dependency, use the following command:
   ```bash
   uv add <package_name>==<package_version>
   ```
   To add (or upgrade) a dev dependency, use the following command:
   ```bash
   uv add --group dev <package_name>==<package_version>
   ```

### Run Postgres

A Postgres database is required to run the GenAI Engine. The easiest way to get started is to run Postgres using Docker.

1. Install and run Docker for Mac
2. `cd` to the `genai-engine` folder
3. Run `docker compose up`
4. Login with `postgres/changeme_pg_password`

### Building the Docker image (`dockerfile`)

The [dockerfile](dockerfile) builds the API, installs Python dependencies from `uv.lock`, and compiles the React UI into static assets. The UI depends on **private npm packages** under the `@arthur` scope; Yarn reads `GITLAB_UNIFY_FRONTEND_TOKEN` from the environment (see [ui/.yarnrc.yml](ui/.yarnrc.yml)). If that token is missing or invalid, `yarn install` fails with **HTTP 404** from GitLab’s npm registry. Use a GitLab **deploy token** or **personal access token** with **`read_package_registry`** (and access to the registry project referenced in `.yarnrc.yml`).

From the `genai-engine` directory:

```bash
# Required: pass a token (or export GITLAB_UNIFY_FRONTEND_TOKEN first)
docker build -f dockerfile \
  --build-arg GITLAB_UNIFY_FRONTEND_TOKEN="$GITLAB_UNIFY_FRONTEND_TOKEN" \
  -t genai-engine:local \
  .
```

```bash
# GPU image (PyTorch CUDA stack from requirements-gpu.txt)
docker build -f dockerfile \
  --build-arg TORCH_DEVICE=gpu \
  --build-arg GITLAB_UNIFY_FRONTEND_TOKEN="$GITLAB_UNIFY_FRONTEND_TOKEN" \
  -t genai-engine:local-gpu \
  .
```

Optional build arguments:

- `TORCH_DEVICE` — `cpu` (default) or `gpu`
- `ENABLE_TELEMETRY` — `true` or `false` (default `false`); appended to the copied `.env` in the image
- `METICULOUS_RECORDING_TOKEN`, `METICULOUS_API_TOKEN` — only if the UI build needs them

**Docker Compose:** [docker-compose.yml](docker-compose.yml) forwards `GITLAB_UNIFY_FRONTEND_TOKEN` from your shell or `.env` into `docker compose build`, so you do not need to repeat `--build-arg` if that variable is already set.

### Alembic
#### Set up variables for Alembic

Make sure the uv sync is complete and you have a running Postgres instance first. After that setup the variables
(example contains default valuse)

Example:
```bash
export POSTGRES_USER=postgres
export POSTGRES_PASSWORD=changeme_pg_password
export POSTGRES_URL=localhost
export POSTGRES_PORT=5432
export POSTGRES_DB=arthur_genai_engine
export POSTGRES_USE_SSL=false
export PYTHONPATH="src:$PYTHONPATH"
export GENAI_ENGINE_SECRET_STORE_KEY=changeme_secret_store_key
```

#### Populate the Database Schema with Alembic
After setting up variables you could run a migration scripts. To do it go to `genai-engine` directory and execute following command:

```bash
uv run alembic upgrade head
```

This command will apply newest migration scripts

#### Autogenerate script with changes

If you made some changes to DB models you should create migration script. You could use alembic to generate such script. If you create
a new file that contains DB changes import this file to [DB Models init file](src/db_models/__init__.py).

After that run following command:
```bash
uv run alembic revision --autogenerate -m "<commit message>"
```

**Keep the message short, avoid special characters.**

### Run the app with an IDE (Visual Studio Code / Cursor example)

1. Install the IDE
2. Install the recommended extensions
   - Python
   - Docker
   - CloudFormation
   - Kubernetes
   - Markdown All in One
3. Open a new window and select the `genai-engine` folder
4. Find the path to the interpreter used by the uv environment
   ```bash
   uv python find
   ```
5. Open a Python file (e.g. `src/server.py`) and make sure you have the Python interpreter looked up in the previous step selected
6. Create a new launch configuration: `Run` -> `Add Configurations` -> `Python Debugger` -> `Python File `. Add the below configuration and adjust the values according to your environment. Please reference the `.env` file.

   ```json
   {
     "name": "GenAI Engine",
     "type": "python",
     "request": "launch",
     "module": "uvicorn",
     "args": [
       "src.server:get_app",
       "--host",
       "0.0.0.0",
       "--port",
       "3030",
       "--reload"
     ],
     "jinja": true,
     "justMyCode": false,
     "env": {
       "PYTHONPATH": "src",
       "PYTHONUNBUFFERED": "1",
       "PYTHONWARNINGS": "default",

       "POSTGRES_USER": "postgres",
       "POSTGRES_PASSWORD": "changeme_pg_password",
       "POSTGRES_URL": "localhost",
       "POSTGRES_PORT": "5435",
       "POSTGRES_DB": "arthur_genai_engine",
       "POSTGRES_USE_SSL": "false",
       "GENAI_ENGINE_ENABLE_PERSISTENCE": "enabled",

       "GENAI_ENGINE_ENVIRONMENT": "local",
       "GENAI_ENGINE_ADMIN_KEY": "changeme123",
       "GENAI_ENGINE_INGRESS_URI": "http://localhost:3030",

       "GENAI_ENGINE_OPENAI_PROVIDER": "Azure",
       "GENAI_ENGINE_OPENAI_GPT_NAMES_ENDPOINTS_KEYS": "model_name::https://my_service.openai.azure.com/::my_api_key",
       "GENAI_ENGINE_SECRET_STORE_KEY": "changeme_secret_store_key"
     }
   }
   ```

7. `Run` -> `Run Without Debugging` / `Start Debugging`
8. Open `http://localhost:3030/docs` in your web browser and start building!

### Run the app via the terminal

1. Load a dedicated Python environment with a compatible Python version (i.e. `3.12`)
2. [Install the Python dependencies with uv](#install-the-python-dependencies-with-uv)
3. Set the following environment variables:

   ```
   export POSTGRES_USER=postgres
   export POSTGRES_PASSWORD=changeme_pg_password
   export POSTGRES_URL=localhost
   export POSTGRES_PORT=5432
   export POSTGRES_DB=arthur_genai_engine
   export POSTGRES_USE_SSL=false
   export GENAI_ENGINE_ENABLE_PERSISTENCE=enabled

   export GENAI_ENGINE_ENVIRONMENT=local
   export GENAI_ENGINE_ADMIN_KEY=changeme123
   export GENAI_ENGINE_INGRESS_URI=http://localhost:3030

   export GENAI_ENGINE_OPENAI_PROVIDER=Azure
   export OPENAI_API_VERSION=2023-07-01-preview
   export GENAI_ENGINE_OPENAI_GPT_NAMES_ENDPOINTS_KEYS=model_name::https://my_service.openai.azure.com/::my_api_key
   export GENAI_ENGINE_SECRET_STORE_KEY="changeme_secret_store_key"
   ```

4. Run the server
   ```bash
   export PYTHONPATH="src:$PYTHONPATH"
   uv run serve
   ```

## Making your first commit

### The git pre-commit hooks

Review the [CONTRIBUTE.MD](../CONTRIBUTING.md) document carefully.
Make sure the git pre-commit hooks are installed properly.

### Pytest

As part of the pre-commit hook, Pytest unit tests are executed.
You can disable it with following command when making a commit that's not ready for testing:

```bash
SKIP=genai-engine-pytest-check git commit -m "<your message>"
```

### Security check for endpoints

The pre-commit hook also runs a check to make sure that all endpoints have been evaluated for access control
using the below script.

```bash
uv run python routes_security_check.py
```

Script accepts the following arguments:

- `--log-level`: Set the logging level. The default is `INFO`.
- `--short`: Print only the summary
- `--files-summary`: Print the summary of each file

## Unit Tests

Setup variables:
```bash
export GENAI_ENGINE_SECRET_STORE_KEY="changeme_secret_store_key"
```

Run the unit tests with the following command:

```bash
uv run pytest -m "unit_tests"
```

Run the unit tests with coverage:

```bash
uv run pytest -m "unit_tests" --cov=src --cov-fail-under=79
```

## Integration Tests

1. Make sure you have a running instance of genai-engine on your local machine
2. Set the below envars
   ```bash
   export REMOTE_TEST_URL=http://localhost:3030
   export REMOTE_TEST_KEY=changeme123
   ```
**NOTE**: The `REMOTE_TEST_KEY` needs to match the `GENAI_ENGINE_ADMIN_KEY` configured in your running genai-engine instance.
Depending on how you ran your engine, it may be different than the one above.
3. Run the below shell script from the `genai-engine` directory
   ```bash
   ./tests/test_remote.sh
   ```

## Performance Tests

For running performance tests, we use [Locust](https://locust.io/).

Follow the steps below to run performance tests:

1. Install Locust
   ```bash
   uv sync --group performance
   ```
2. Run performance tests by referring to the [Locust README](locust/README.md)

## Generate Changelog

Prerequisites in terminal:
```bash
brew install oasdiff
export PYTHONPATH="src:$PYTHONPATH"
```

`uv run generate_changelog` from the genai-engine directory when making changes to routes and request/response schemas.

If you can't install torch on your computer and want to generate the changelog from a container, run
`docker compose up -d changelog-generator` from the genai-engine directory instead.

## Running the engine with the guardrail feature disabled
The guardrail feature requires the engine application to load large model binaries. This can significantly increase server startup time while the models are being loaded.

If you are not using the guardrail feature, you can skip the model loading process by setting the environment variable:
```
GENAI_ENGINE_SKIP_MODEL_LOADING=true
```

## LLM prices and running the engine air-gapped
The engine prices LLM token usage (trace cost, eval and experiment spend) with LiteLLM's model price list. It downloads the latest list from `raw.githubusercontent.com` at startup and again every 8 hours, so new models and price changes are picked up without a restart. A download that fails or returns an invalid list is logged as a warning and the prices already loaded stay in use.

An air-gapped engine cannot reach that URL. It still works, using the price list bundled in the image, but it attempts the download at startup and on every refresh. Set either of these environment variables to use the bundled list without any download attempt:
```
LITELLM_LOCAL_MODEL_COST_MAP=true
LITELLM_OFFLINE_MODE=true
```
`LITELLM_LOCAL_MODEL_COST_MAP` covers the price list only; `LITELLM_OFFLINE_MODE` also stops LiteLLM's other downloads, such as the Cohere and Llama tokenizers from Hugging Face, so token counts the engine has to estimate for those models use tiktoken. Prices and the list of known models are then those of the engine version you run, and change when you upgrade. The Helm chart sets both with `genaiEngineLiteLLMOfflineMode: true`, and the CloudFormation templates set both when `GenaiEngineUseInternalModelRepository` (airgapped mode) is `true`.
