# Cloud execution

`provium-cloud` runs procedures and pipelines in local processes or AWS Batch jobs. It uses
`provium-pipeline` to plan dependencies, a state backend to coordinate work, and an
artifact backend to store verified inputs and outputs. It has no dependency on
`provium-dispatch`.

Pipeline graphs and deployment configurations have no registered name. Supply the
graph or procedure when you enqueue a run. The controller owns the deployment configuration.

For a disposable environment that builds an image, runs real AWS tests, and cleans
up afterward, use [Testing on AWS](cloud-testing.md). That tooling is separate from
the runtime, which expects infrastructure to exist already.

## Install

Python 3.12 or newer is required. From the repository root:

```bash
python -m pip install -e ./packages/provium \
  -e ./packages/provium-pipeline \
  -e './packages/provium-cloud[aws,postgres]' \
  -e ./examples/provium-text-pipeline
```

For a published release, install `provium-cloud[aws,postgres]` and your own procedure
packages. Install the same procedure and artifact packages on the controller and in the Batch worker image. Workers verify that their contract and
configuration match the admitted plan.

The package exports `CloudClient`, deployment models, `load_deployment`, and
`__version__`. See the [API reference](../reference/provium-cloud.md).

## Execution model

```mermaid
flowchart LR
    client["CLI / Python client"] -->|HTTP| controller["Persistent controller"]
    controller <--> state["State backend"]
    controller <--> artifacts["Artifact backend"]
    controller --> executor["Local process or AWS Batch executor"]
    executor --> worker["Worker process"]
    worker <--> state
    worker <--> artifacts
```

Enqueueing uploads artifact inputs and records a durable run. A controller must
remain running to admit ready nodes, submit jobs, reconcile their state, and
advance downstream work. Each worker claims a computation, renews its lease,
executes the procedure, stages outputs, and commits their references while it
still owns the lease.

The state backend records accepted results and run history. The executor reports
job status so the controller can reconcile submissions after a restart.
Artifact bytes and execution state are separate backend concerns.

## Run locally

For debugging and tests on a single Linux or macOS host, install `provium-cloud`
and your procedure packages in the controller’s Python environment. Save this
as `local.yaml`:

```yaml
provider: local
state:
  backend: sqlite
  options: {path: .provium/state.sqlite}
artifacts:
  backend: file
  options: {location: .provium/artifacts}
```

Start the controller, then use the standard CLI or Python client from a second
terminal. The example paths are relative to the controller’s working directory.

```bash
provium cloud controller -d local.yaml
```

```bash
provium cloud enqueue -f pipeline.yaml --input document=document.pa
provium cloud inspect RUN_ID --node NODE
provium cloud logs JOB_ID
```

Each job runs in a separate process using the controller’s Python interpreter.
This configuration works offline. One job runs at a time by default. Set
`PROVIUM_CLOUD_LOCAL_WORKERS` to a positive integer to run independent jobs
concurrently. The worker inherits the controller’s environment and working directory.

The controller stores job logs and bookkeeping under
`~/.local/state/provium-cloud/jobs`, grouped by artifact namespace. Use
`PROVIUM_CLOUD_LOCAL_DIR` to choose another directory on a local filesystem.
Keep the same directory and stores when restarting. Running jobs retain their
slots, queued jobs resume, and `cloud logs` can still read stdout and stderr by
job ID. The controller retains these files for debugging.

## Configure an AWS deployment

Save this as `deployment.yaml`, replacing the bucket, queue, and job definition:

```yaml
kind: CloudDeployment
provider: aws
region: us-east-1
state:
  backend: postgres
  options:
    connection_env: PROVIUM_CLOUD_DATABASE_URL
artifacts:
  backend: s3
  options:
    location: s3://YOUR_BUCKET/provium-cloud
defaults:
  job_queue: YOUR_JOB_QUEUE
  job_definition: YOUR_JOB_DEFINITION:1
  timeout: 5m
routes:
  - match: tags.counting
    timeout: 10m
```

Set `PROVIUM_CLOUD_DATABASE_URL` in each controller and worker environment
that opens PostgreSQL state. The configured database must already exist; the
backend creates its tables on first use and applies pending migrations when the
upgraded controller or worker opens the database. Existing unversioned databases
keep their run history. Put the environment variable's
**name**, rather than its secret value, in YAML: the deployment configuration is
stored in state and passed to Batch workers.

The controller and workers must reach the same database and artifact namespace. For local
execution tests, `state.backend: sqlite` accepts `options.path`; `artifacts.backend:
file` accepts `options.location`. A SQLite file or local artifact directory on your
laptop is not automatically accessible to Batch containers. Use PostgreSQL and S3
for the distributed setup described here.

Scheduling starts with `defaults`, applies matching `routes` in file order, and
then applies invocation overrides. Supported exact selectors are `nodes.NAME`,
`procedures.ID`, and `tags.TAG`; these are not glob patterns. Later matching rules
win. Every selected AWS task needs a resolved `job_queue` and `job_definition`.
Timeouts are integer seconds of at least 60, or durations such as `5m` and `1h`.

Queues select the AWS compute environments; the deployment does not create or
configure compute environments. Set CPU, memory, architecture, networking, IAM
roles, and the image in existing Batch job definitions and queues.

### Worker and controller requirements

The worker image needs the `provium` executable and the installed cloud, procedure,
and artifact packages. Its entrypoint must permit Batch's command override:
`provium cloud worker --computation ... --generation ... --attempt ...`.
The adapter supplies serialized configuration in `PROVIUM_CLOUD_DEPLOYMENT`;
Batch supplies `AWS_BATCH_JOB_ID`. The worker also needs its database connection
variable and artifact permissions. Configure credentials through the task/job
role and database secrets through your deployment's secret delivery mechanism.

The controller needs Batch submission, listing, description, tagging, cancellation,
and termination permissions, plus access to the state and artifact backends.
Workers need state and artifact access. Image-pull and log-write permissions belong
to the Batch execution role. The optional `logs` command additionally needs
CloudWatch read access.

The runtime does not provision these resources, inject database passwords, or
install a controller service. The [test harness](cloud-testing.md) supplies those
pieces specifically for its temporary environment.

### Upgrading an existing deployment

Update the worker image before starting the new controller. Its Batch job command
is now `provium cloud worker`. Point the controller at the existing state and
artifact stores to retain run history and computation reuse. In submission
scripts, replace `provium cloud aws ACTION -d deployment.yaml` with
`provium cloud ACTION` and configure the controller URL. Python applications
replace `CloudClient.from_file(...)` with `CloudClient()` or `CloudClient(url)`.

## Enqueue a pipeline

Save this unnamed graph as `pipeline.yaml`:

```yaml
inputs:
  document: provium_text_pipeline_example.DocumentV1
nodes:
  tokens:
    procedure: provium_text_pipeline_example.TokenizeV1
    inputs:
      source: $inputs.document
  count:
    procedure: provium_text_pipeline_example.CountWordsV1
    tags: [counting]
    inputs:
      tokens: $nodes.tokens.destination
targets:
  count: $nodes.count.word_count
```

Start the controller in its own process or under a service manager. The default listener is `http://127.0.0.1:8765`. The process serves HTTP and reconciles queued work every two seconds. Change the interval with `--interval`. Restarting against the same state and artifact stores resumes admitted work.

```bash
provium cloud validate -d deployment.yaml
provium cloud controller -d deployment.yaml
```

On the submitting machine, the CLI and Python client use the default listener or the URL in `~/.config/provium/cloud.toml` (or a project's `.provium/*.toml`):

```toml
[cloud]
controller_url = "https://controller.example.org"
```

`PROVIUM_CLOUD_URL` overrides the file setting. A command can select an endpoint with `--controller-url`. A remote listener requires `PROVIUM_CLOUD_TOKEN` on the controller and its clients. Use a TLS reverse proxy or an SSH tunnel for remote access. Bearer-token holders can manage all jobs in the deployment. Clients need network access to the controller. The controller and workers hold the storage and provider credentials.

In a second terminal, create a typed artifact and inspect the plan:

```bash
printf 'one two two\n' > document.txt
provium artifact load provium_text_pipeline_example.DocumentV1 document.txt document.pa
provium cloud plan -f pipeline.yaml
```

`plan` resolves installed procedure contracts and scheduling without opening the
state or artifact backends or submitting jobs. `enqueue` records the run and its inputs:

```bash
provium cloud enqueue -f pipeline.yaml \
  --input document=document.pa --request-id document-001
```

The command prints a JSON run record. Save its `id` to inspect progress from any client connected to the same controller.

Select a subset of targets with repeatable `--target` flags. Each selection can be
a target alias or `nodes.NODE.OUTPUT`. Standalone procedure submissions use the
procedure's outputs directly:

```bash
provium cloud enqueue \
  --procedure provium_text_pipeline_example.TokenizeV1 \
  --input source=document.pa
```

Use repeatable `--parameter KEY.PATH=VALUE` and `--tag TAG` for standalone procedure
configuration and routing. Standalone setup inputs use the prefix `setup_`, for
example `--input setup_scale=2`. Pipeline nodes express configuration, tags, and
setup bindings in the graph. Inputs use their declared artifact or value types;
artifact inputs are typed artifact files, not arbitrary text files.

### Supply a ground-truth artifact

Use a finalized artifact to replace a graph output for one pipeline run. For the
graph above, these commands evaluate the counter on three ground-truth tokens.

```bash
printf 'one\ntwo\nthree' > truth.txt
provium artifact load provium_text_pipeline_example.TokensV1 truth.txt truth.pa
provium cloud plan -f pipeline.yaml \
  --override nodes.tokens.destination=truth.pa
provium cloud enqueue -f pipeline.yaml \
  --override nodes.tokens.destination=truth.pa --request-id count-evaluation-001
```

The plan contains only the counter. Enqueue checks the artifact type and retains a
durable copy in the deployment's artifact backend. After enqueue returns, the
worker can run even if the submitter removes the local file.

```python
from provium_cloud import CloudClient

with CloudClient() as client:
    run = client.enqueue_pipeline(
        "pipeline.yaml", {},
        artifact_bindings={"nodes.tokens.destination": "truth.pa"},
    )
    print(run.id, run.artifact_bindings)
```

Repeat `--override` to bind several ports. Keys can be a target alias,
`nodes.NODE.PORT`, a unique output port name, or `inputs.NAME` for an artifact
input. Target aliases take precedence over bare port names. Only bindings and
inputs needed by the selected targets are resolved. For a multi-output producer,
a requested sibling can still require the producer to run. Consumers of the
bound port receive the supplied artifact in either case.

To reuse a cloud result, use `cache:COMPUTATION_KEY/PORT` as the source. Use the
producer task's `computation` field from a previous run in the same artifact and
state namespace. Enqueue verifies the requested output of the latest successful
generation and pins its location, identity and fingerprint. Python also accepts
a pipeline `Artifact` or the artifact reference returned in `run.outputs`.

The run's `input_set_id` covers its remaining ordinary inputs. Its
`artifact_bindings` field records the effective bindings separately. Each task
keys reuse on the fingerprints it actually consumes, including setup inputs.
The same ground truth can reuse a previous evaluation. Reusing a request ID with
a different effective binding fingerprint raises an error. Upgrade controllers
sharing the namespace before submitting bound runs so they can read the new records.

### Override scheduling

```bash
provium cloud enqueue -f pipeline.yaml \
  --input document=document.pa \
  --job-queue priority --job-definition worker:2 --timeout 15m
```

The daemon accepts `--deployment-set KEY.PATH=VALUE` and `--region` at startup.
Per-invocation job settings apply after routing rules. A run retains the deployment and resolved task settings admitted with it;
editing a YAML file does not rewrite existing runs.

The runtime CLI does **not** load `.env` files automatically. The repository-root
[dotenv layering](cloud-testing.md#dotenv-precedence) belongs to the test harness.
Export variables or use your application's environment loader for ordinary runtime
commands and Python clients.

## Reuse, force, and retries

A computation is identified by the procedure record, including its contract and
configuration, and its input/setup identities. Graph names, node names, run IDs,
queues, and artifact filenames are not computation identity. Equivalent nodes
share work across different graphs and standalone invocations when they use the
same state backend and artifact namespace.

| Operation | Behavior |
| --- | --- |
| Normal enqueue | Reuse a verified completed result, or join equivalent active work. Otherwise schedule computation. |
| Same `request_id` and same request | Return the original run. Reusing the ID with different inputs, plan, or deployment is an error. |
| Enqueue without `request_id` | Create a new run record; computations can still be shared. |
| `--force` | Require another execution even when outputs exist. Equivalent pending/running forced work can be shared. |
| `--force-selector nodes.NAME` | Force only matching pipeline tasks; selectors also accept `procedures.ID` and `tags.TAG`. Repeat as needed. |
| `retry RUN_ID` | Reset unfinished tasks of a failed/canceled run, keeping completed tasks and the same run ID. |
| `cancel RUN_ID` | Cancel this run's demand; preserve work required by other active runs. |

A newer forced admission can replace queued settings and supersede submitted work
that has not claimed execution. Running ordinary work is allowed to finish before
its forced successor starts. The controller reconciles cancellation and supersession with the executor on
its next scheduling cycle. Completed forced work can be forced again by a later invocation.

Committed output references are accepted only from the current lease owner.
Missing or invalid cached bytes cause recomputation when detected during admission.
Workers with expired ownership cannot overwrite newer accepted results. A lease
expiry or job failure can fail the run; use `retry` after addressing the cause.

This is not a general exactly-once guarantee for arbitrary procedure side effects.
An ambiguous Batch submission response can leave duplicate container jobs; worker
claims prevent them from both executing the same admitted generation. Procedures
that call external systems still need idempotent operations, particularly across
retries after worker failure or lease loss. Use a new request ID for an intentional
new forced request; an old request ID still selects its original run.

## Inspect progress and retrieve results

Replace `RUN_ID`, `COMPUTATION_KEY`, and `JOB_ID` with returned identifiers:

```bash
provium cloud list --status running --limit 20
provium cloud status RUN_ID
provium cloud inspect RUN_ID --node count
provium cloud wait RUN_ID --timeout 600
provium cloud fetch RUN_ID count result.pa
provium cloud lookup COMPUTATION_KEY
provium cloud logs JOB_ID --limit 100
```

`inspect --node` returns shared computation generations, including provider job IDs,
or `null` if the task has not been admitted. `lookup` verifies and returns the
latest successful computation outputs under an `outputs` key, whose value is `null`
if none exist. `fetch` refuses to
overwrite an existing destination unless `--overwrite` is supplied. For a
standalone tokenize run, the output name is `destination` instead of `count`.

`wait` polls the HTTP run endpoint; it does not run a controller. Its `--timeout` limits the local
wait and does not cancel jobs. It returns nonzero for failed/canceled runs or a
wait timeout. Successful management commands emit JSON; no `--json` flag is needed.

Run records expose `id`, `input_set_id`, `inputs`, `tasks`, `targets`, `outputs`,
status, timestamps, and errors. CLI output also contains `progress`: `total`,
`waiting`, `queued`, `running`, `completed`, `failed`, `blocked`, `canceled`, and
`reused`. In Python, access `run.progress` explicitly; it is a property rather than
a field in `run.model_dump()`.

A UI can display each run's input list, status, and `completed / total`, and filter
with `list --input-set-id ID` or repeated `--status`. Pagination returns
`next_cursor`; pass it as `--cursor`. There is no pipeline-definition/name filter
or built-in graphical interface. Task statuses and AWS container statuses are
related but distinct: an unclaimed Batch job may still be a queued cloud task.

## Python interface

With a controller running separately:

```python
from provium_cloud import CloudClient, __version__

with CloudClient() as client:
    run = client.enqueue_pipeline(
        "pipeline.yaml",
        {"document": "document.pa"},
        request_id="document-001",
    )
    result = client.wait(run.id, timeout=600)
    result.raise_for_failure()
    client.fetch(result.id, "count", "result.pa")
    print(__version__, result.id, result.progress)
```

`enqueue_procedure(identifier, inputs, configuration=..., tags=..., force=...)`
provides the standalone equivalent. Pass an explicit URL and optional token to
`CloudClient(url, token=...)` to select a controller in code. For the REST
endpoints and wire format, see the [API reference](../reference/provium-cloud.md#rest-api).

## Current boundaries

The built-in executors support AWS Batch and single-host POSIX processes. State backends are PostgreSQL and
SQLite; artifact backends are S3 and local files. PostgreSQL artifact-blob storage,
infrastructure provisioning through the runtime CLI, pipeline registration, CSV
batch submission, automatic artifact garbage collection, and a GUI are not supplied.
Cloud execution currently supports single-value fields, not repeated/multi-value
procedure fields. The PostgreSQL backend serializes scheduling transactions per
artifact namespace; measure contention before scaling a controller fleet.
