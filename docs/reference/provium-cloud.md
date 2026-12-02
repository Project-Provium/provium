# Cloud API reference

See [Cloud execution](../guides/cloud.md) for an executable workflow and
[Testing on AWS](../guides/cloud-testing.md) for disposable infrastructure.
`provium-cloud` depends on core and pipeline, with no dispatch dependency.

## Public package exports

Import `CloudClient`, `CloudDeployment`, `BackendConfiguration`, `JobSettings`,
`SchedulingOptions`, `SchedulingRule`, `load_deployment`, and `__version__` from
`provium_cloud`. `__version__` comes from the installed package metadata.

## Client and runs

`CloudClient(url=None, *, token=None)` connects to a running controller. Use it
as a context manager to close pooled HTTP connections. The endpoint defaults to
`http://127.0.0.1:8765`. Configure `cloud.controller_url` in Provium TOML or set
`PROVIUM_CLOUD_URL`. Pass a token explicitly or set `PROVIUM_CLOUD_TOKEN`.

| Method | Purpose |
| --- | --- |
| `enqueue_pipeline(graph, inputs, *, request_id, targets, artifact_bindings, force, overrides)` | Admit an unnamed graph from a mapping, `PipelineGraph`, or file path. Optional arguments have defaults. |
| `enqueue_procedure(procedure, inputs, *, request_id, configuration, tags, force, overrides)` | Admit a standalone procedure; optional arguments have defaults. |
| `plan(invocation)` / `submit(invocation)` | Preview or submit an `Invocation` with server-side validation and routing. |
| `get_run(identity)` | Refresh and return durable run state. |
| `list_runs(*, statuses=None, input_set_id=None, cursor=None, limit=100)` | Return `RunHistory(items, next_cursor)`; limit must be 1–999. |
| `cancel(identity)` / `retry(identity)` | Cancel demand or retry unfinished tasks of a failed/canceled run. |
| `attempts(identity, node)` | Return the task's shared computation history, or `None` before admission. |
| `wait(identity, *, timeout=None, interval=2)` | Poll until terminal; raise `TimeoutError` on a wait deadline. Does not schedule work. |
| `lookup(computation)` | Verify and return latest successful output references, or `None`. |
| `fetch(identity, output, destination, *, overwrite=False)` | Publish an available run output to a destination. |

`wait` returns a terminal run even if it failed or was canceled. Call
`RunInfo.raise_for_failure()` to require success. Run status values are `queued`,
`running`, `succeeded`, `failed`, and `canceled`. Task status values are `waiting`,
`queued`, `running`, `completed`, `failed`, `blocked`, and `canceled`.

`RunInfo.progress` computes counts from tasks, including `total` and completed `reused`
tasks. It is added to native CLI run JSON, but is not a serialized model field.
`input_set_id` hashes the effective ordinary input bindings. `RunInfo.artifact_bindings`
maps canonical graph references to durable artifact records. Consumers and direct
targets use these records across controller restarts and retries.

::: provium_cloud.client.CloudClient

::: provium_cloud.state.models.RunInfo

::: provium_cloud.state.models.RunHistory

::: provium_cloud.state.models.Task

::: provium_cloud.state.models.Computation

::: provium_cloud.state.models.Generation

## Deployment and planning

Deployment models reject unknown fields. `CloudDeployment.resolve` applies
defaults, matching rules in order, then explicit scheduling overrides. A deployment
has no `name`; it is supplied directly and retained with admitted work.
`load_deployment` reads one local YAML/JSON document, rejects duplicate/non-string
mapping keys, and validates its schema without connecting to services.

`prepare_pipeline` resolves a graph and selected targets into a serializable
`InvocationPlan`. `prepare_procedure` produces a single task named `procedure`.
For a pipeline, `artifact_bindings` accepts finalized artifact paths (including S3),
pipeline `Artifact` objects, cloud artifact records, or `cache:COMPUTATION_KEY/PORT`
strings. The existing `overrides` parameter configures scheduling. Planning
validates graph references and records the expected types and sources. Enqueue
resolves the sources against the deployment backends and validates their
fingerprints. The controller rebuilds the plan at admission.
A task plan contains the procedure record/configuration, input/setup bindings,
expected output types, resolved job settings, and its force decision.

::: provium_cloud.deployment.config.CloudDeployment

::: provium_cloud.deployment.config.BackendConfiguration

::: provium_cloud.deployment.config.SchedulingOptions

::: provium_cloud.deployment.config.JobSettings

::: provium_cloud.deployment.config.SchedulingRule

::: provium_cloud.deployment.loader.load_deployment

::: provium_cloud.invocations.models.PipelineGraph

::: provium_cloud.invocations.models.InvocationPlan

::: provium_cloud.invocations.models.TaskPlan

::: provium_cloud.invocations.planning.prepare_pipeline

::: provium_cloud.invocations.planning.prepare_procedure

For a CLI and Python example, see the [cloud artifact binding guide](../guides/cloud.md#supply-a-ground-truth-artifact).

## Execution

`Controller.tick()` advances runnable DAG nodes, reuses verified outputs, and
reconciles submissions, leases, and cancellations. `serve(interval=2, stop=None)`
repeats this work and logs/retries transient exceptions. A positive interval is
required. The controller selects the executor from the admitted deployment or
uses the executor passed to its constructor.

The worker receives a computation key, generation number, and attempt token. It
claims ownership, checks the installed procedure record, materializes inputs,
executes in a child process, renews its lease, stages outputs, and commits only
while ownership is valid. Duplicate/stale claims return `False`; successful
execution returns `True`. Exceptions can record a failed generation and propagate.

`BatchExecutor` sets Batch retry attempts to one and reconciles ambiguous submissions
by attempt-derived job name. It accepts injected SDK clients for tests. There is
currently no provider entry-point registry. Inject an `Executor` into `Controller`
for a custom implementation. The interface covers submission, lookup by attempt,
job status, cancellation, and paginated logs. Returning `None` from `submit`
defers work until a later scheduling cycle. A terminal job reports `SUCCEEDED`
or `FAILED`. The worker commits the authoritative result to durable state.

With `provider: local`, the process executor uses an isolated POSIX process
group per job. File locks enforce the concurrency limit and identify live jobs
across controller restarts. A job ID is stable for a given attempt. Local
deployment settings support `timeout`. AWS additionally requires `region`
and resolves a Batch queue and job definition for each task. The
[local deployment guide](../guides/cloud.md#run-locally) includes configuration
and environment variables.

::: provium_cloud.execution.controller.Controller

::: provium_cloud.execution.worker.execute_job

::: provium_cloud.execution.interface.Executor

::: provium_cloud.execution.aws.batch.BatchExecutor

::: provium_cloud.execution.local.LocalExecutor

## State backends

Built-in configurations:

| Backend | Options |
| --- | --- |
| `sqlite` | `path`: SQLite database file. |
| `postgres` | `connection_env`: name of an environment variable containing the connection string. Requires the `postgres` extra. |

State holds runs, request-id mappings, computation generations, leases, and committed
output references. It is partitioned by the artifact backend's namespace. SQLite
uses serialized write transactions; PostgreSQL uses an advisory transaction lock
per namespace and database time for lease decisions.

Both built-in backends apply forward-only Python migrations when they open the
database. The first migration creates the original table and indexes if needed,
so existing unversioned databases enter the same version history as new ones.
The `provium_cloud_migrations` table records applied versions across all artifact
namespaces. The database serializes concurrent startup checks. All pending steps
and their version records commit in one transaction. If a step fails, startup
stops and the database rolls back. The next open retries the pending steps.

To add a migration, append a Python function to `MIGRATIONS` in
`provium_cloud.state.backends.migrations`. Its position is its permanent version.
The function receives the open database connection and the backend name
(`sqlite` or `postgres`). It can execute SQL and transform rows in Python.
Use `execute` for each SQL statement so the runner controls the transaction.
Keep external side effects out of migration functions. Custom backends manage their own migrations.

Custom state backends must implement serializable, atomic transactions, including
absent-key reads and request-id uniqueness. Roll back on exceptions. Keep artifact
and compute network I/O outside the state transaction. Preserve the ordered paging
and model semantics of `StateTransaction`, and use a coherent time source for leases.

Register a factory accepting `(options, *, namespace)` using an entry point:

```toml
[project.entry-points."provium.cloud.state_backends"]
custom = "your_package.state:create_backend"
```

Select `state.backend: custom` and supply its options in the deployment. Unknown or
ambiguous backend registrations are rejected.

::: provium_cloud.state.open_state

::: provium_cloud.state.interface.StateBackend

::: provium_cloud.state.interface.StateTransaction

## Artifact backends

The `file` and `s3` backends accept `location` and optional `scratch_directory`.
`file` requires a local path or `file://` location; `s3` requires `s3://`.
S3 requires the AWS SDK. These adapters reuse pipeline's artifact verifier and file
publisher, while cloud state remains the authority for committed results.

Artifact references are JSON-compatible dictionaries with `location`, `identity`,
and `fingerprint`. A backend must return stable namespace and fingerprint semantics,
materialize verified inputs, and stage immutable output objects matching the
expected provenance keys. `stage` does not publish authoritative completion;
the coordinator's fenced state commit does that. Rejected/uncommitted objects may
remain until a separate maintenance process removes them.

A custom artifact factory accepts `(options)`:

```toml
[project.entry-points."provium.cloud.artifact_backends"]
custom = "your_package.artifacts:create_backend"
```

Select it with `artifacts.backend: custom`. There is no built-in PostgreSQL
artifact-blob backend or cloud artifact garbage collector.

::: provium_cloud.artifacts.open_artifacts

::: provium_cloud.artifacts.interface.ArtifactBackend

## REST API

The running controller publishes its OpenAPI schema at `/openapi.json`. All
management endpoints use the `/v1` prefix. Send `Authorization: Bearer TOKEN`
when authentication is configured.

| Method and path | Result |
| --- | --- |
| `GET /v1/health` | Service status and configured provider |
| `POST /v1/plans` | Resolved task graph, scheduling settings and effective bindings |
| `POST /v1/runs` | Admit an invocation and return its run record (201) |
| `GET /v1/runs` | Run page filtered by repeated `status`, `input_set_id`, `cursor`, and `limit` |
| `GET /v1/runs/{id}` | Current run, tasks and results |
| `POST /v1/runs/{id}/cancel` or `/retry` | Updated run |
| `GET /v1/runs/{id}/tasks/{node}/attempts` | Shared computation generations |
| `GET /v1/computations/{key}/outputs` | Verified output references |
| `GET /v1/runs/{id}/outputs/{name}` | Verified artifact bytes |
| `GET /v1/jobs/{job_id}/logs` | Provider log page with optional `cursor` and `limit`. Local events contain a `message`, and the next cursor is a byte offset. |

Send a JSON object containing either `graph` or `procedure`. Admission accepts
`inputs`, `artifact_bindings`, and an optional `request_id` for safe retries.
For example, `{"procedure":"example.Process","inputs":{"source":"s3://bucket/source.pa"}}`
refers to an artifact readable by the controller. For local files, use
`multipart/form-data` with an `invocation` text field containing the same JSON.
Replace each local artifact path with a part name such as `upload:0`, and send
the file bytes in the part with that name. The CLI and Python client do this
automatically. Poll the run endpoint for progress. Completed runs and request
IDs survive a daemon restart against the same backends.

## CLI reference

Run management commands under `provium cloud`. Select a controller with
`--controller-url URL` or the configured default. Operators supply deployment
configuration to `controller` and `validate`. A worker reads its deployment
from `PROVIUM_CLOUD_DEPLOYMENT` or `-d FILE`.

| Command | Main arguments / result |
| --- | --- |
| `validate` | `-d FILE`; validates the deployment schema locally. |
| `plan` | `-f GRAPH` or `--procedure ID`. For a pipeline, repeat `--override REF=SOURCE` to preview the reduced plan. |
| `enqueue` | Same selection and artifact bindings as `plan`, with repeatable `--input NAME=VALUE` and optional `--request-id`. Returns the durable run record. |
| `controller` | `-d FILE`, `--host`, `--port`, `--interval`. Serves REST and reconciles work. |
| `worker` | `--computation`, `--generation`, `--attempt`; internal Batch execution entry point. |
| `list` | Repeatable `--status`, `--input-set-id`, `--cursor`, `--limit`; returns a run page. |
| `status` | `RUN_ID`; returns a refreshed run with progress. |
| `inspect` | `RUN_ID`, optional `--node NAME`; returns a run or computation history. |
| `cancel` / `retry` | `RUN_ID`; updates durable run state. |
| `wait` | `RUN_ID`, `--timeout`, `--interval`; nonzero on failure, cancellation, or wait timeout. |
| `lookup` | `COMPUTATION_KEY`; returns `{ "outputs": ... }`. |
| `fetch` | `RUN_ID OUTPUT DESTINATION`, optional `--overwrite`. |
| `logs` | `JOB_ID`, `--cursor`, `--limit` (1–10000); returns events and `next_cursor`. |

Planning/admission support direct `--job-queue`, `--job-definition`, and `--timeout`
overrides. `--force` applies to all selected tasks; repeatable `--force-selector`
applies to pipeline selectors. Pipeline `--target` is repeatable. Standalone
procedures accept `--parameter` and `--tag` instead of pipeline target/force selectors.
The controller and worker accept `--deployment-set` and `--region`. The
`validate` command only accepts its deployment file. Commands returning results emit
JSON with exit code 0; the controller logs its activity instead. Run failure through
`wait` returns 1; handled command errors
return the CLI's error code. Use cloud run IDs for run management and provider job IDs for logs.
