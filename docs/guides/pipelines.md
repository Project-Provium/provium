# Pipelines

`provium-pipeline` executes a typed procedure graph for explicit inputs and publishes requested artifacts. It provides caching, batch requests, worker scheduling, and extension protocols. It does not require a database or compute profile.

Use [Dispatch](dispatch.md) for registered pipelines, durable queues, compute profiles, and persistent input-set names.

## Install

```bash
pip install provium-pipeline
```

For the examples below, from a repository checkout:

```bash
python -m pip install -e packages/provium -e packages/provium-pipeline -e examples/provium-text-pipeline
```

Add `provium[s3]` for S3 storage. Procedure and artifact implementations must be installed wherever workers execute.

## Define a graph

Save this as `pipeline.yaml`, or use `examples/provium-text-pipeline/pipeline.yaml`:

```yaml
kind: PipelineConfiguration
name: text-processing
inputs:
  document: provium_text_pipeline_example.DocumentV1
nodes:
  tokenize:
    procedure: provium_text_pipeline_example.TokenizeV1
    inputs:
      source: $inputs.document
  count_words:
    procedure: provium_text_pipeline_example.CountWordsV1
    inputs:
      tokens: $nodes.tokenize.destination
targets:
  tokens: $nodes.tokenize.destination
  word_count: $nodes.count_words.word_count
```

Each node names a catalog-discovered procedure. Its `inputs` and `setup_inputs` bind procedure ports to `$inputs.NAME` or `$nodes.NODE.PORT`. Each input field accepts a single artifact or typed value reference; optional bindings can be omitted or null. Multi-value fields (including legacy repeated fields) are supported only by direct core execution and are rejected during pipeline planning. Node `configuration` contains procedure settings, and `tags` provides selector labels.

For import procedures, declare value inputs explicitly:

```yaml
inputs:
  source: {value_type: file-path}
  skip_rows: {value_type: int}
  scale: {value_type: float}
```

Bind them to procedure fields with the same `$inputs.NAME` syntax. CLI
`--input skip_rows=3` and CSV input cells are decoded using the declared codec.
Python requests can supply typed values directly. Integers reject fractional
values and booleans; floats must be finite. Custom codecs must be registered
when the procedure contract is imported, and their stable names are used in YAML.

Local execution, cache lookup, and dispatch queues preserve the codec name and
JSON-encoded value. Values affect cache identity and execution provenance, while
artifact inputs retain their existing verification and lineage. Dispatch stores
value snapshots in PostgreSQL JSONB and decodes them in the worker.
For pipeline-independent input-set registration, declare text values with `provium dispatch input-set register NAME --input count=3 --input-type count=int`. The `--input-type NAME=CODEC` option also applies to `find` and `unregister`; undeclared inputs remain artifact paths.

A `FilePath` identifies a location; its contents are not pinned or hashed.
Use immutable/versioned source locations or force recomputation when external
contents change. Outputs remain artifacts, and multi-value fields remain core-only.

`targets` gives public names to graph outputs. The older YAML key `outputs` remains accepted. Python models and lookup selectors still use the term `outputs`. Graph validation checks types, ports, cardinality, references, cycles, and whether nodes contribute to declared targets.

## Execute and publish

Create a raw text file, convert it to a Provium artifact, then execute:

```bash
printf 'one two two\n' > document.txt
provium artifact load provium_text_pipeline_example.DocumentV1 document.txt document.pa
provium pipeline run -f pipeline.yaml \
  --input document=document.pa \
  --output tokens=tokens.pa \
  --output word_count=word-count.pa -v
provium artifact dump tokens.pa tokens.txt
```

A direct CLI run requires at least one output destination, supplied with `--output` or in a CSV. The runtime executes the requested outputs and their dependencies. Requesting only `tokens` does not execute `count_words`. You can also request an intermediate output directly:

```bash
provium pipeline run -f pipeline.yaml --input document=document.pa \
  --output nodes.tokenize.destination=intermediate.pa
```

Output destinations receive serialized Provium artifacts, regardless of filename extension. Use `provium artifact dump` to convert them to a procedure's supported external format.

Choose unique destinations outside the managed cache. The default publisher protects request inputs and all supplied override files from being overwritten, even with `--force`. It can reuse an equivalent artifact already at the destination.

Computed outputs are first committed to the cache, then copied to destinations. A requested target supplied by an override can be published directly. Published files are independent of cache retention. Existing destinations are checked for compatibility; incompatible files fail unless the applicable computation is forced. Publication is not an all-or-nothing transaction: if one destination fails, earlier successful copies remain and the request fails.

## Evaluate with ground-truth artifacts

Use a finalized artifact of the declared type to replace a stage's output for one run.
For the text pipeline above, ground-truth tokens let you evaluate word counting directly.

```bash
printf 'one\ntwo\ntwo' > ground-truth-tokens.txt
provium artifact load provium_text_pipeline_example.TokensV1 \
  ground-truth-tokens.txt ground-truth-tokens.pa

provium pipeline run -f pipeline.yaml \
  --override tokens=ground-truth-tokens.pa --output word_count=evaluation.pa

provium pipeline lookup text-processing.outputs.word_count -f pipeline.yaml \
  --override tokens=ground-truth-tokens.pa
```

The run skips tokenization because only the tokenizer needs the original document.
The counter reads the three supplied tokens and produces a word count of 3. In a
graph with a multi-output procedure, requesting a sibling output can still require
the producer. Its cache entry contains its own outputs, and consumers of the
overridden port receive the supplied artifact.

In Python, pass the same bindings to the execution context. An `Artifact` from a
previous outcome or lookup can be passed directly in place of the path.

```python
from provium_pipeline import ArtifactStore, ExecutionContext, InputSet, load_documents

if __name__ == "__main__":
    graph, = load_documents(["pipeline.yaml"])
    with ArtifactStore("./.provium/artifacts") as store:
        with ExecutionContext(
            graph, store, targets=["word_count"],
            overrides={"nodes.tokenize.destination": "ground-truth-tokens.pa"},
        ) as run:
            run.start([InputSet({})])
        print(run.outcomes[0].outputs["word_count"].location)
```

Repeat `--override` to supply several artifacts. Use a public target name,
`nodes.NODE.PORT`, or `inputs.NAME` for a declared artifact input. A bare output
port also works when unique and public target names take precedence. The same
bindings apply to every request in a CSV run. Run and status JSON include the
effective overrides for each request, with source locations and fingerprints.

File sources are inspected once per binding. Keep the finalized files available
and stable during the run. To use an indexed result by reference, supply
`--override tokens=cache:COMPUTATION_KEY/PORT`, using the producing computation's
64-character key and output port in the selected store. Cached references are
verified when materialized, or eagerly with `--verify-artifacts`.

## CSV batches

```csv
inputs.document,tokens,word_count,nodes.tokenize.destination
first.pa,first-tokens.pa,first-count.pa,
second.pa,,second-count.pa,second-intermediate.pa
```

```bash
provium pipeline run -f pipeline.yaml --csv requests.csv --strategy stage
```

Input headers are `inputs.NAME`. Output headers are a target name or `nodes.NODE.PORT`; the cell is the destination path. An empty output cell means “do not publish this output for this row.” Every row must request at least one destination. Headers must be nonempty and unique, and row widths must match the header.

Paths are relative to the process working directory, not the CSV's directory. Use either CSV requests or individual CLI bindings. Requests are validated before execution; this is not a streaming, constant-memory CSV reader. Other request formats can implement the [RequestSource protocol](../reference/provium-pipeline.md#requests-and-publication).

## Scheduling and selection

| Option | Behavior |
| --- | --- |
| `--strategy stage` | Default. Process a stage across inputs before advancing, reducing repeated procedure/model loading. |
| `--strategy item` | Advance one input through its requested graph before moving to another. |
| `--workers nodes.tokenize=2` | Override the worker count for a node. |
| `--override REF=SOURCE` | Supply an artifact for this run. Only dependencies still needed for the requested outputs are scheduled. |
| `--only nodes.tokenize` | Restrict procedures allowed to execute. |
| `--force nodes.tokenize` | Recompute selected work instead of reusing its result. |
| `--verify-artifacts` | Read and verify cached artifacts during reuse. |
| `--verbose` / `-v` | Report skipped procedures whose cached outputs were reused. |

Selectors also support tags, for example `tags.cpu`; selection options are repeatable. Targets select what to produce, while `--only` restricts what may execute. If a required dependency cannot be reused and its procedure is excluded, the input fails. It is not silently counted as successful.

Worker processes execute procedures; the parent manages scheduling and outcomes. Stage scheduling is useful for expensive setup such as loading models. Compute profiles belong to dispatch; basic Python execution uses `ExecutionSettings`.

## Cache and identity

The default store is `./.provium/artifacts`. Local direct execution writes:

```text
.provium/artifacts/
  artifacts/<computation>/<generation>/<artifact-digest>.pa
  results/<computation>.json
```

| Identifier | What it indexes | How overrides affect it |
| --- | --- | --- |
| Input-set hash | A set of named inputs. Each name is paired with an artifact fingerprint or an encoded typed value. | Overrides are separate run bindings. The same named inputs retain the same hash across evaluations. |
| Computation key | One procedure's result manifest. The key includes the procedure, configuration, and effective inputs and setup inputs. | Each consumer uses the supplied artifact's fingerprint, which includes type, content digest, and provenance. A matching key can reuse a previous result. |

For example, correcting a token changes the word counter's key. Repeating the
evaluation with the same tokens can reuse the count. Procedures that receive the
same inputs keep their keys. Copying a finalized artifact to another location
preserves its fingerprint.

Cached output metadata supplies the fingerprints needed for downstream keys. The graph alone cannot predict arbitrary output contents. By default, a cached rerun does not fetch and read every intermediate artifact body. Original inputs are inspected, and cached artifacts are materialized and verified when consumed or published. Use `--verify-artifacts` for eager verification. Metadata-only lookup can return a location whose file has subsequently disappeared.

`--force` replaces accepted results for selected computations. A missing or invalid dependency may be recomputed when its producer is permitted; otherwise the input fails. Treat cache contents as managed data.

## Inspect and locate outputs

```bash
provium pipeline validate -f pipeline.yaml
provium pipeline inspect -f pipeline.yaml
provium pipeline status -f pipeline.yaml --input document=document.pa --outputs
provium pipeline lookup text-processing.outputs.word_count \
  -f pipeline.yaml --input document=document.pa
provium pipeline lookup text-processing.nodes.tokenize.destination \
  -f pipeline.yaml --input document=document.pa --json
```

Lookup reads result metadata and prints the artifact URI, or metadata with `--json`. It does not run missing procedures or copy the artifact. Named input sets are available through [dispatch lookup](dispatch.md#name-input-sets-and-look-up-artifacts).

For an evaluation, pass the same `--override` bindings to `pipeline lookup`.
Its JSON `input_set_hash` covers only the ordinary inputs needed for that lookup.
In the ground-truth tokens example, the override supplies the counter's only
input, so `input_set_hash` is `null` and lookup still returns the cached count.

## Logs, errors, and results

Logs go to stderr by default. Human-readable results go to stdout; `run --json` emits machine-readable results there. Known input errors are concise, while unexpected worker failures can retain diagnostic tracebacks. Failed outcomes include an error message. Verbose reuse messages belong to diagnostics, not the JSON stream.

A failed input or publication makes the command fail. Invalid configuration or executor-level errors also return a nonzero exit status. Inspect individual outcome states in automation; partial or cancelled work is not equivalent to completed output publication. Python callers can supply `log_path` to write logs to a file explicitly.

## Storage and cleanup

Set `[pipeline].store` in project configuration or pass `--store`. Local paths and S3 stores are supported; `--scratch-directory` selects temporary download storage. See [Configuration](configuration.md) and [Local and S3 files](storage.md).

```bash
provium pipeline cache clear
provium pipeline cache clear --older-than 86400
provium pipeline cache clear --max-bytes 1073741824
# Replace HASH with a full computation key; --key is repeatable.
provium pipeline cache clear --key HASH
```

Without filters, clear removes eligible computation entries. Age is measured from modification time, not last access. A byte target removes oldest eligible entries until the target is met or candidates are exhausted; filters can leave more bytes than requested. This is explicit maintenance, not an automatic disk quota.

Add `--discard-cache` to a run to remove its touched computation entries after the whole run succeeds, including entries reused during that run. Failed runs retain cache. Publication copies survive cleanup. Cleanup currently supports local file stores, not S3 or database blobs.

Direct execution and cleanup use a store lock. The `.writer.lock` file can remain after release; its existence does not mean a worker still holds the lock. Do not delete lock files to bypass coordination. A dispatch-managed store requires [dispatch cleanup](dispatch.md#cache-maintenance-and-space).

When storage is exhausted, execution fails with an out-of-space error. Retained local cache may produce a cleanup hint; no setting can guarantee space when live work occupies the available storage.

## Python execution

Keep multiprocessing entry points behind a main guard:

```python
from provium_pipeline.preparation import prepare_pipeline
from provium_pipeline.requests import ExecutionRequest
from provium_pipeline.runtime import ExecutionContext
from provium_pipeline.store import ArtifactStore


def main():
    prepared = prepare_pipeline(files=["pipeline.yaml"])
    with ArtifactStore("./.provium/artifacts") as store:
        with ExecutionContext(
            prepared.plan.configuration,
            store,
            definition=prepared.definition,
            strategy="stage",
        ) as execution:
            execution.start([
                ExecutionRequest(
                    inputs={"document": "document.pa"},
                    destinations={"word_count": "word-count.pa"},
                )
            ])
        for outcome in execution.outcomes:
            print(outcome.state, outcome.error)


if __name__ == "__main__":
    main()
```

`start()` returns immediately; context exit joins the execution. Handle both failed outcomes and exceptions at shutdown. The Python APIs take explicit settings and do not automatically load CLI configuration.

See the [pipeline API reference](../reference/provium-pipeline.md) for contracts and extension points, and [Dispatch](dispatch.md) for durable execution.
