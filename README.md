# IncidentIQ

IncidentIQ is an incident investigation service. It accepts operational alerts,
persists incident metadata, and is designed to support evidence gathering and
root-cause analysis. The current application provides configuration, health
checks, PostgreSQL incident persistence, and simulated log, metrics,
deployment, and dependency sources, exposed to the investigation worker as
read-only MCP tools (see below).

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env      # configure INCIDENTIQ_DATABASE_URL for PostgreSQL
```

Create a PostgreSQL database named `incidentiq`, then apply the schema:

```bash
alembic upgrade head
```

To roll back the incident schema:

```bash
alembic downgrade base
```

Run the API:

```bash
uvicorn app.main:app_factory --factory --reload
```

Run tests (with coverage; currently ~98%):

```bash
pytest --cov=app --cov-report=term-missing
```

## Create an incident

Submit an alert with an `Idempotency-Key` header:

```bash
curl -X POST http://localhost:8000/api/v1/incidents \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: alert-001' \
  -d '{
    "service": "payments",
    "title": "Elevated error rate",
    "description": "Payment requests are failing.",
    "severity": "severity 1",
    "environment": "production",
    "detected_at": "2026-11-17T12:00:00Z",
    "initial_symptoms": ["HTTP 500 responses", "Elevated latency"]
  }'
```

Successful requests return `201` with the HLD incident shape: `incident_id`,
`title`, `description`, `severity`, `affected_services`, `created_at`, and
`status`. `affected_services` contains the submitted service. Replaying the same
key and request returns the same incident; using that key for different incident
data returns `409 Conflict`. Severity must be one of `severity 1` through
`severity 5`. Invalid requests return `422`.

## Retrieve an incident

```bash
curl http://localhost:8000/api/v1/incidents/00000000-0000-0000-0000-000000000001
```

The `200` response contains `incident_id`, `service`, `title`, `description`,
`severity`, `environment`, `detected_at`, `initial_symptoms`, `status`, and
`created_at` from storage. An unknown UUID returns `404` with
`detail.code` set to `incident_not_found`; a malformed UUID returns `422`.
If incident storage is unavailable, the API returns `503` with
`detail.code` set to `incident_persistence_unavailable`.

## Query simulated logs

The read-only log source is independent of the database and other sources:

```bash
curl -G http://localhost:8000/api/v1/simulated/logs \
  --data-urlencode 'service=payments' \
  --data-urlencode 'start=2026-11-17T11:00:00Z' \
  --data-urlencode 'end=2026-11-17T13:00:00Z' \
  --data-urlencode 'severity=ERROR' \
  --data-urlencode 'error_pattern=invalid configuration' \
  --data-urlencode 'page_size=20'
```

`service`, `start`, and `end` are required. Times must include a timezone;
the range includes both endpoints. Optional filters can be combined:
`severity` (`INFO`, `WARNING`, or `ERROR`), `error_pattern` (case-insensitive
literal substring of the message), and `correlation_id` (exact match). Service
and correlation ID matches are case-sensitive. Results are ordered by timestamp
then ID. `page` is one-based; `page_size` defaults to 20 and is limited to 100.
The response contains `items`, `page`, `page_size`, and `has_more`. No matches
produce an empty `items` list; invalid queries return `422`, and source failure
returns `503` with `detail.code` set to `simulated_log_source_unavailable`.

The fixed fixtures on 2026-11-17 UTC cover a payments deployment regression
(11:55–12:01), a checkout/inventory downstream degradation (13:00–13:01),
and search resource saturation (14:00–14:01). Failure can be simulated by
injecting `SimulatedLogSource(unavailable=True)` via the `get_log_source`
dependency; no public query parameter enables failure.

## Query simulated metrics

The independent metrics source returns incident and baseline snapshots for a
service:

```bash
curl -G http://localhost:8000/api/v1/simulated/metrics \
  --data-urlencode 'service=payments' \
  --data-urlencode 'incident_start=2026-11-17T12:00:00Z' \
  --data-urlencode 'incident_end=2026-11-17T12:05:00Z' \
  --data-urlencode 'baseline_start=2026-11-17T11:45:00Z' \
  --data-urlencode 'baseline_end=2026-11-17T11:50:00Z'
```

The response includes request volume, P50/P95/P99 latency in milliseconds,
error rate, CPU, and memory. Windows are timezone-aware and inclusive; request
volume is summed and the other metrics are averaged across matching samples;
the latency values are averages of per-sample percentiles, not percentiles
calculated over all requests. Error rate, CPU, and memory are percentages.
A window without samples returns `sample_count: 0`, `data_available: false`,
and null metric values. The fixed fixtures include deployment regression,
downstream degradation, and resource saturation scenarios. Simulated source
failure returns `503` with `detail.code` set to
`simulated_metrics_source_unavailable`.

## Query simulated deployment history

The independent deployment-history source returns deployments for a service
within a lookback window ending at `as_of`:

```bash
curl -G http://localhost:8000/api/v1/simulated/deployments \
  --data-urlencode 'service=payments' \
  --data-urlencode 'as_of=2026-11-17T12:00:00Z' \
  --data-urlencode 'lookback_minutes=60'
```

`lookback_minutes` defaults to 1440 and may be 1–10080. The window is
inclusive and `as_of` must be timezone-aware. Each deployment has
`deployment_id`, `service`, `version`, `timestamp`, `status` (`succeeded`,
`failed`, or `rolled_back`), and `change_summary`, ordered oldest first. No
matches return `deployment_count: 0` and an empty `deployments` list. The
fixtures include a payments regression deployment (`dep-1002`, 11:55 UTC on
2026-11-17) shortly before the incident. Source failure returns `503` with
`detail.code` set to `simulated_deployment_source_unavailable`.

## Query simulated service dependencies

The independent dependency source returns the services related to a service:

```bash
curl -G http://localhost:8000/api/v1/simulated/dependencies \
  --data-urlencode 'service=checkout'
```

Each relationship has `service`, `direction` (`depends_on` when the requested
service relies on it, `depended_on_by` when it relies on the requested
service), `depth` (1 is direct, higher is transitive), and `path` (the call
path from caller to callee). Results are ordered by direction, depth, then
service and cover only the requested service's graph. A service with no known
dependencies returns `relationship_count: 0` and an empty `relationships`
list. The fixtures include the checkout → inventory → inventory-db
downstream-degradation path, plus unrelated services such as search. Source
failure returns `503` with `detail.code` set to
`simulated_dependency_source_unavailable`.

To look up the dependencies of an incident's affected service, call
`GET /api/v1/incidents/{incident_id}/dependencies`. It returns the same fields
plus `incident_id`; an unknown incident returns `404`.

## Roadmap: MCP integration for investigation tools

Issue #5 (Task 3/9) is split into independently testable subtasks, each with
its own acceptance criteria. Update this table as subtasks land.

| Subtask | Issue | Status |
| --- | --- | --- |
| MCP adapter interface, tool schemas, result envelope | #31 | Done |
| Simulated-source adapters exposed via MCP server | #32 | Done |
| Service/environment authorization and read-only enforcement | #33 | Done |
| Configurable timeouts and distinct source-error handling | #34 | Done |
| Sensitive-data redaction and credential isolation | #35 | Done |
| Worker MCP client integration and end-to-end tests | #36 | Done |

### Adapter interface and result envelope

`app/investigation_tools` defines the read-only tool layer, independent of any
MCP server or worker. `ToolAdapter` (`adapters.py`) has one implementation per
tool: `LogsAdapter`, `MetricsAdapter`, `DeploymentsAdapter`, and
`DependenciesAdapter`. Each exposes `input_schema()` (JSON Schema) and
`execute(arguments)`, which validates the arguments, calls `fetch(params)` on its
source (the simulated sources by default; inject fakes for tests), and returns a
`ResultEnvelope`. Subclasses only implement `fetch`.

Parameters (`schemas.py`): every tool requires `service` and `environment`;
logs, metrics, and deployments also require timezone-aware `start` and `end`.
Logs additionally accept `severity`, `error_pattern`, and `correlation_id`.
Metrics compare the window with the equal-length window before `start`.
Invalid input raises `pydantic.ValidationError`: missing fields, naive
datetimes, `end` before `start`, a range longer than
`ToolLimits.max_time_range` (default 24h), or a `limit` above
`ToolLimits.max_limit` (default 200). `limit` defaults to
`ToolLimits.default_limit` (50); results never exceed it.

Every result uses one envelope:

| Field | Meaning |
| --- | --- |
| `status` | Always `ok` on success; error results use `status: "error"` |
| `source` | Name of the backing source |
| `tool` | `logs`, `metrics`, `deployments`, or `dependencies` |
| `service`, `environment` | Echo of the request |
| `query` | Validated parameters, including the resolved `limit` |
| `items` | Result records, at most `limit` |
| `truncated` | `true` when more matching records existed than `limit` |
| `retrieved_at` | UTC timestamp of retrieval |

`ToolRegistry` (`mcp.py`) is the MCP-facing layer, without depending on an MCP
SDK. `list_tools()` returns `tools/list`-shaped descriptors (`name`,
`description`, `inputSchema`, `readOnlyHint`). `call_tool(name, arguments)`
returns a `tools/call`-shaped result: `structuredContent` holds the envelope on
success; unknown tools and validation failures return `isError: true` with
per-field `validation_errors`.

### MCP server

`app/investigation_tools/server.py` serves the registry over MCP (stdio). Start
it locally with:

```bash
python -m app.investigation_tools.server
```

It registers exactly four read-only tools; no mutating tool exists. All take
`service` and `environment` (required); the time-ranged tools also take
`start` and `end` (ISO 8601 with timezone) and optional `limit`.

| Tool | Parameters | `source` |
| --- | --- | --- |
| `logs` | `service`, `environment`, `start`, `end`, `severity`, `error_pattern`, `correlation_id`, `limit` | `simulated-logs` |
| `metrics` | `service`, `environment`, `start`, `end`, `limit` | `simulated-metrics` |
| `deployments` | `service`, `environment`, `start`, `end`, `limit` | `simulated-deployments` |
| `dependencies` | `service`, `environment`, `limit` | `simulated-dependencies` |

A valid query with no matches returns a successful result with `items: []`.
Tests use an in-process client: `async with Client(create_server()) as c`.

### Access policy

Every `call_tool` is authorized before any source is queried, using allow-lists
from settings (comma-separated, case- and whitespace-insensitive):

| Variable | Default |
| --- | --- |
| `INCIDENTIQ_TOOL_ALLOWED_SERVICES` | `checkout,fraud-check,inventory,inventory-db,payments,search,search-index` |
| `INCIDENTIQ_TOOL_ALLOWED_ENVIRONMENTS` | `production,staging` |

An empty list allows nothing. A `service` or `environment` that is not allowed
(or not a string) returns `isError: true` with
`structuredContent: {"error": "access_denied", "field": "service"}`. Variants
such as `" PAYMENTS "` are normalized (NFKC, trim, casefold) and replaced with the
configured spelling before the adapter runs. Denials are logged with the tool and
field only, never the submitted values. Adapters expose only `execute`,
`fetch`, and `input_schema`; a test asserts no mutating method or tool exists.

### Timeouts and error results

Each tool call is bounded by `INCIDENTIQ_TOOL_TIMEOUT_SECONDS` (default `10`;
must be greater than zero, otherwise startup validation fails). Failures return
`isError: true` with a `structuredContent` that has `status: "error"`, an
`error` code, and the `source` name; successes (including empty ones) have
`status: "ok"` and `items`. No stack traces are returned; details are logged.

| `error` | Meaning |
| --- | --- |
| `timeout` | The source did not answer within the timeout; the call stopped waiting and its late result is discarded. |
| `source_error` | The source failed or is unavailable. |
| `access_denied` | `service` or `environment` is not allowed (includes `field`). |

Invalid parameters return `validation_errors`. A failing tool does not affect
other tool calls.

### Redaction and credential isolation

Every `call_tool` result, success or error, passes through a redaction step
(`redaction.py`) before it is returned, in both `content` and
`structuredContent`. It walks nested dicts and lists and masks:

- values of fields whose names look sensitive (`password`, `secret`, `token`,
  `api_key`, `authorization`, `cookie`, `connection_string`, `private_key`, ...);
- secrets in free text such as log and error messages: `key=value` and JSON
  pairs, `Authorization`/`Cookie` headers, `Bearer`/`Basic` tokens, credentials
  in URLs and connection strings (`Password=...`), JWTs, private-key blocks, and
  common provider tokens (AWS, GitHub, Slack, `sk-`);
- any value listed in `INCIDENTIQ_TOOL_REDACT_VALUES` (comma-separated), wherever
  it appears, including field names.

Redacted values are replaced with the fixed marker `[REDACTED]`. Successful
envelopes always include `redacted` (boolean) and `redaction_count`; error
results include them when redaction occurred. Redaction is heuristic, so list
known source credentials in `INCIDENTIQ_TOOL_REDACT_VALUES`.

Source credentials live only in server configuration (environment/`.env`). No
tool schema, argument, result, or error message carries them: tools accept only
the documented parameters, and failures return generic messages with details
logged server-side.

### Worker MCP client and end-to-end flow

`app/worker` is the MCP client the investigation worker uses.
`InvestigationToolClient` connects to the MCP server (by default it launches
`python -m app.investigation_tools.server` as a stdio subprocess; tests pass
an in-process `create_server(registry)`):

```python
async with InvestigationToolClient() as client:
    result = await client.investigate("payments", "production", start, end)
    result.envelopes["deployments"].items   # ResultEnvelope per tool, with `source`
    result.errors                           # per-tool ToolCallError
```

Flow: the client calls `logs`, `metrics`, `deployments`, and `dependencies`
(also available individually) -> the server authorizes the service and
environment, validates and bounds the query, queries the source under the
timeout, and redacts the result -> the client returns a parsed `ResultEnvelope`
(`source`, `tool`, `items`, `truncated`, `redacted`, ...) ready for evidence
normalization. Error results raise `ToolCallError` with `error` set to
`timeout`, `source_error`, `access_denied`, `validation_error`, or `tool_error`
(plus `source`, `field`, and `validation_errors` when present); an empty success
is a normal envelope with `items: []`. `investigate` runs all four tools
concurrently and collects failures in `errors`, so one failing tool does not hide
the others.

Try the payments deployment-regression scenario from the command line (exit
code is non-zero if any tool failed):

```bash
python -m app.worker --service payments --environment production \
  --start 2026-11-17T11:00:00Z --end 2026-11-17T13:00:00Z
```

End-to-end tests (`tests/test_worker_client.py`) run this scenario against all
four tools in-process and over a real stdio subprocess, and check authorization,
timeout, source-error, and redaction behaviour through the client.

### Resilient tool execution

The queue worker runs each tool through `app/worker/executor.py`
(`execute_tool` with a `ToolExecutionPolicy`):

- **Retries with backoff:** `timeout`, `source_error`, and `tool_error` are
  transient and retried with exponential backoff (1s, 2s, ... capped at 30s) up
  to `max_attempts` (default 3). Other errors (`access_denied`,
  `validation_error`) fail immediately.
- **Per-tool timeout:** each attempt is bounded (default 15s, above the server's
  10s so the server's own `timeout` result normally arrives first; override per
  tool with `timeouts={"logs": 5}`). An exceeded timeout counts as `timeout`.
- **Isolation:** a tool that keeps failing is recorded `FAILED` and the
  remaining tools still run; the investigation then moves to `PARTIAL_FAILURE`.
  Transport and MCP connection failures are retried as `tool_error`, while
  malformed responses and non-transient protocol errors fail without retries.
- **Persistence and retention:** every attempt is stored as a `tool_executions`
  row (attempt number, status, result or error). Successful evidence is kept and
  skipped when a `PARTIAL_FAILURE` or `RETRYING` investigation is resumed, so
  only failed tools are re-run for partial reports or RCA retries.

### Reports and resumption

The worker runs as its own process (`python -m app.worker --queue`) and drives
each investigation through planning, evidence retrieval, correlation, RCA
generation and `REPORT_READY`. State, usage, and tool results are persisted, so
an investigation whose lease expires (e.g. after a worker restart) is reclaimed
and resumed without repeating successful tools. When tools keep failing, a
partial report (`partial: true`, with `sources_succeeded` / `sources_failed`) is
saved and the investigation moves to `PARTIAL_FAILURE`; `GET
/api/v1/investigations/{id}` returns the `report`. Apply migration `0005` to add
the `investigations.report` column.

### RCA report schema

`app.rca` defines the structured RCA report (`RCAReport`) and
`validate_rca_report(payload)`. Required: `summary`, `affected_services`,
`hypotheses` (unique contiguous `rank`, qualitative `confidence` of
`LOW`/`MEDIUM`/`HIGH`, `supporting_evidence_ids`), `contradicting_evidence`,
`missing_evidence`, `next_steps`, and `partial_investigation`
(with `unavailable_sources`, which requires it to be true). `observations` are
kept separate from `hypotheses`, and a hypothesis can only have status
`CONFIRMED_ROOT_CAUSE` when it carries `verification_evidence_ids`. Malformed
payloads raise `RCAValidationError` listing each problem as `field: message`.

## Run with Docker

Build and start the API and PostgreSQL database:

```bash
docker compose up --build
```

The API is available at <http://localhost:8000>. The database schema is applied
automatically before the API starts. Stop the containers with `Ctrl+C`; remove
the containers while retaining database data with `docker compose down`. To
also delete the persisted database data, run `docker compose down --volumes`.
The separate worker service continuously claims queued investigations and
persists tool evidence and execution status.

The Dockerfile has a `runtime` stage (the default) and a `test` stage that adds
dev dependencies and the tests. Run the test suite with coverage in a container:

```bash
docker build --target test -t incidentiq-test .
docker run --rm incidentiq-test
```

With Docker Compose, optional one-shot services are enabled by profile:

```bash
docker compose --profile test run --rm test                      # tests + coverage
docker compose --profile investigate run --rm --no-deps investigate  # payments scenario via MCP
```

The `investigate` profile runs the standalone MCP query example. The production
`worker` service instead runs `python -m app.worker --queue` against the shared
database and starts the MCP server as a subprocess for each queued investigation.

## Configuration

Settings live in `app/config.py` (`Settings`) and are read from `INCIDENTIQ_*`
environment variables or `.env`. `INCIDENTIQ_DATABASE_URL` is required; startup
fails with a validation error if it is missing or any value is invalid.
In tests, pass explicit settings: `create_app(Settings(database_url=..., environment="test"))`.

Incident persistence is exposed by `IncidentRepository` in `app/incidents/repository.py`.
It supports typed creation, lookup by incident UUID, and lookup by idempotency key.
The idempotency key is unique in the database; a duplicate create raises a database
integrity error for the calling service to handle.
