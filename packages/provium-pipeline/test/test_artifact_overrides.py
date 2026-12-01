import pytest
from pipeline_fixtures import COPY, JOIN
from provium_text_pipeline_example.artifact import DOCUMENT
from test_store import make_artifact
from test_target_planning import graph

from provium_pipeline.models import PipelineConfiguration
from provium_pipeline.planning import build_plan, select_targets
from provium_pipeline.store import ArtifactStore


def joined_graph():
    return PipelineConfiguration(
        name="evaluation",
        inputs={"frames": DOCUMENT.identifier},
        nodes={
            "detect": {
                "procedure": JOIN.identifier,
                "inputs": {"left": "$inputs.frames", "right": "$inputs.frames"},
                "setup_inputs": {"weights": "$inputs.frames"},
            },
            "track": {
                "procedure": COPY.identifier,
                "inputs": {"source": "$nodes.detect.result"},
            },
        },
        targets={
            "detections": "$nodes.detect.result",
            "embeddings": "$nodes.detect.mirror",
            "tracks": "$nodes.track.result",
        },
    )


PROCEDURES = {p.identifier: p for p in (COPY, JOIN)}


def test_projection_cuts_only_the_supplied_output(tmp_path):
    from provium_pipeline.overrides import bind_overrides

    plan = build_plan(joined_graph(), procedures=PROCEDURES)
    truth = make_artifact(tmp_path / "truth.pa")
    with ArtifactStore(str(tmp_path / "store")) as store:
        bound = bind_overrides(plan, store, {"detections": truth})
        tracks = select_targets(bound, ["tracks"])
        assert tracks.order == ["track"]
        assert not tracks.input_types
        assert set(tracks.overrides) == {"$nodes.detect.result"}
        both = select_targets(bound, ["embeddings", "tracks"])
        assert both.order == ["detect", "track"]
        assert set(both.input_types) == {"frames"}
        assert not select_targets(bound, ["embeddings"]).overrides
        assert not select_targets(bound, ["detections"]).order
        assert not plan.overrides


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["nodes.nope.result"], "unknown"),
        (["result"], "ambiguous"),
        (["left", "nodes.left.result"], "duplicate"),
    ],
)
def test_override_reference_validation(tmp_path, names, message):
    from provium_pipeline.overrides import bind_overrides

    plan = build_plan(graph(), procedures=PROCEDURES)
    truth = make_artifact(tmp_path / "truth.pa")
    with ArtifactStore(str(tmp_path / "store")) as store:
        with pytest.raises(ValueError, match=message):
            bind_overrides(plan, store, dict.fromkeys(names, truth))


@pytest.mark.parametrize("strategy", ["stage", "item"])
def test_cache_isolation_and_multi_output_producer(tmp_path, strategy):
    from provium_pipeline import ExecutionContext, InputSet

    source = make_artifact(tmp_path / "frames.pa", "frames")
    truth = make_artifact(tmp_path / "truth.pa", "annotations")
    changed = make_artifact(tmp_path / "changed.pa", "corrected annotations")
    pipeline = joined_graph()
    with ArtifactStore(str(tmp_path / "store")) as store:

        def execute(overrides, targets, inputs):
            steps = []
            with ExecutionContext(
                pipeline,
                store,
                procedures=PROCEDURES,
                strategy=strategy,
                overrides=overrides,
                targets=targets,
            ) as ctx:
                ctx.start([InputSet(inputs)], on_step_finished=steps.append)
            outcome = ctx.outcomes[0]
            assert outcome.state == "completed", outcome.error
            return outcome, {step.node: step.reused for step in steps}

        frames = {"frames": str(source)}
        ordinary, steps = execute({}, None, frames)
        assert steps == {"detect": False, "track": False}
        injected, steps = execute({"detections": truth}, ["tracks"], {})
        assert steps == {"track": False}
        assert (
            ordinary.outputs["tracks"].fingerprint
            != injected.outputs["tracks"].fingerprint
        )
        assert (
            injected.overrides["$nodes.detect.result"].fingerprint
            == store.inspect(str(truth)).fingerprint
        )
        multi, steps = execute({"detections": truth}, None, frames)
        assert steps == {"detect": True, "track": True}
        assert (
            multi.outputs["embeddings"].fingerprint
            == ordinary.outputs["embeddings"].fingerprint
        )
        assert (
            multi.outputs["detections"].fingerprint
            == store.inspect(str(truth)).fingerprint
        )
        assert multi.outputs["tracks"].location == injected.outputs["tracks"].location
        again, steps = execute({}, None, frames)
        assert steps == {"detect": True, "track": True}
        assert (
            again.outputs["detections"].location
            == ordinary.outputs["detections"].location
        )
        corrected, steps = execute({"detections": changed}, ["tracks"], frames)
        assert steps == {"track": False}
        assert (
            corrected.outputs["tracks"].fingerprint
            != injected.outputs["tracks"].fingerprint
        )


def test_cached_reference_override_needs_no_body_on_cache_hit(tmp_path, monkeypatch):
    from provium_pipeline import ExecutionContext, InputSet

    with ArtifactStore(str(tmp_path / "store")) as store:
        truth = store.inspect(str(make_artifact(tmp_path / "truth.pa")))
        for attempt in range(2):
            if attempt:
                monkeypatch.setattr(
                    store, "inspect", lambda *_: pytest.fail("body read")
                )
            with ExecutionContext(
                joined_graph(),
                store,
                procedures=PROCEDURES,
                overrides={"detections": truth},
                targets=["tracks"],
            ) as ctx:
                ctx.start([InputSet({})])
            assert ctx.outcomes[0].state == "completed"
            assert ctx.worker_starts == 1 - attempt


def test_direct_injection_and_publication_protects_source(tmp_path):
    from provium_pipeline import ExecutionContext, ExecutionRequest

    path = make_artifact(tmp_path / "source.pa")
    with ArtifactStore(str(tmp_path / "store")) as store:

        def publish(destination):
            with ExecutionContext(
                joined_graph(),
                store,
                procedures=PROCEDURES,
                overrides={"detections": path},
                force=["all"],
            ) as ctx:
                ctx.start(
                    [ExecutionRequest({}, {"nodes.detect.result": str(destination)})]
                )
            return ctx

        destination = tmp_path / "published.pa"
        assert publish(destination).worker_starts == 0
        assert destination.read_bytes() == path.read_bytes()
        with pytest.raises(RuntimeError) as error:
            publish(path)
        assert "overwrites an input" in str(error.value.__cause__)


def test_lookup_uses_the_effective_inputs_including_setup(tmp_path):
    from provium_pipeline import ExecutionContext, InputSet
    from provium_pipeline.lookup import lookup_artifact

    truth = make_artifact(tmp_path / "truth.pa")
    graph = joined_graph()
    with ArtifactStore(str(tmp_path / "store")) as store:
        with ExecutionContext(
            graph, store, procedures=PROCEDURES, overrides={"inputs.frames": truth}
        ) as ctx:
            ctx.start([InputSet({})])
        assert ctx.outcomes[0].state == "completed"
        plan = build_plan(graph, procedures=PROCEDURES)
        assert (
            lookup_artifact(
                plan,
                store,
                {},
                "evaluation.outputs.tracks",
                overrides={"inputs.frames": truth},
            ).location
            == ctx.outcomes[0].outputs["tracks"].location
        )
        assert (
            lookup_artifact(
                plan,
                store,
                {},
                "evaluation.nodes.detect.result",
                overrides={"detections": truth},
            ).fingerprint
            == store.inspect(str(truth)).fingerprint
        )


def test_cli_override_run_status_and_lookup(tmp_path, capsys):
    import json
    from pathlib import Path

    from provium.cli import run

    pipeline = (
        Path(__file__).resolve().parents[3]
        / "examples/provium-text-pipeline/pipeline.yaml"
    )
    common = ["-f", str(pipeline), "--store", str(tmp_path / "cache"), "--json"]
    source = make_artifact(tmp_path / "doc.pa", "three little words")
    tokens = tmp_path / "tokens.pa"
    assert (
        run(
            [
                "pipeline",
                "run",
                *common,
                "--input",
                f"document={source}",
                "--output",
                f"tokens={tokens}",
            ]
        )
        == 0
    )
    capsys.readouterr()
    flags = ["--override", f"tokens={tokens}"]
    args = [
        "pipeline",
        "run",
        *common,
        *flags,
        "--output",
        f"word_count={tmp_path / 'count.pa'}",
    ]
    assert run([*args, "-v"]) == 0
    report = json.loads(capsys.readouterr().out)[0]
    assert (
        report["overrides"]["$nodes.tokenize.destination"]["location"]
        == tokens.as_uri()
    )
    assert run([*args, "-v"]) == 0
    assert "Skipped count_words" in capsys.readouterr().err
    assert run(["pipeline", "status", *common, *flags]) == 0
    result = json.loads(capsys.readouterr().out)[0]
    assert result["state"] == "completed"
    assert set(result["nodes"]) == {"count_words"}
    assert (
        run(
            [
                "pipeline",
                "lookup",
                "text-processing.outputs.word_count",
                *common,
                *flags,
                "--input",
                "document=pruned-missing.pa",
            ]
        )
        == 0
    )
    cached = json.loads(capsys.readouterr().out)["artifact"]
    assert cached["provenance"] == report["outputs"]["word_count"]["provenance"]


def test_cli_injects_committed_reference_by_manifest(tmp_path, capsys, monkeypatch):
    import json

    from provium.cli import run
    from test_commands import config

    common = ["-f", config(tmp_path), "--store", str(tmp_path / "cache"), "--json"]
    source = make_artifact(tmp_path / "doc.pa")
    assert (
        run(
            [
                "pipeline",
                "run",
                *common,
                "--input",
                f"document={source}",
                "--output",
                f"tokens={tmp_path / 'tokens.pa'}",
            ]
        )
        == 0
    )
    capsys.readouterr()
    key = next((tmp_path / "cache/results").glob("*.json")).stem
    monkeypatch.setattr(ArtifactStore, "inspect", lambda *_: pytest.fail("body read"))
    args = ["pipeline", "lookup", "tokenize.outputs.tokens", *common, "--override"]
    assert run([*args, f"tokens=cache:{key}/destination"]) == 0
    assert key in json.loads(capsys.readouterr().out)["artifact"]["location"]
    assert run([*args, f"tokens=cache:{key}/missing"]) == 2
    assert "cached output" in capsys.readouterr().err
    assert run([*args, "tokens=cache:invalid"]) == 2
    assert "cache:" in capsys.readouterr().err
    assert (
        run([*args, f"tokens=cache:{key}/destination", "--input", "typo=unused"]) == 2
    )
    assert "input names do not match" in capsys.readouterr().err


def test_one_materialization_for_override_shared_across_requests(tmp_path, monkeypatch):
    from provium_pipeline import ExecutionContext, InputSet

    pipeline = joined_graph()
    pipeline.nodes["detect"].inputs["right"] = "$inputs.weights"
    pipeline.inputs["weights"] = DOCUMENT.identifier
    with ArtifactStore(str(tmp_path / "cache")) as store:
        truth = store.inspect(str(make_artifact(tmp_path / "weights.pa", "weights")))
        requests = [
            InputSet({"frames": str(make_artifact(tmp_path / f"{i}.pa", str(i)))})
            for i in range(2)
        ]
        inspect = store.inspect
        reads = []

        def counted(location):
            if location == truth.location:
                reads.append(location)
            return inspect(location)

        monkeypatch.setattr(store, "inspect", counted)
        with ExecutionContext(
            pipeline,
            store,
            procedures=PROCEDURES,
            targets=["embeddings"],
            overrides={"inputs.weights": truth},
        ) as ctx:
            ctx.start(requests)
        assert [outcome.state for outcome in ctx.outcomes] == ["completed"] * 2
        assert reads == [truth.location]


def test_incompatible_override_type_rejected_before_workers(tmp_path):
    from test_runtime import configuration

    from provium_pipeline import ExecutionContext

    truth = make_artifact(tmp_path / "doc.pa")
    with ArtifactStore(str(tmp_path / "store")) as store:
        with pytest.raises(ValueError, match="incompatible override"):
            ExecutionContext(configuration(), store, overrides={"tokens": truth})


def test_repeated_destinations_share_the_override_plan(tmp_path, monkeypatch):
    from provium_pipeline import ExecutionContext, ExecutionRequest, runtime

    truth = make_artifact(tmp_path / "truth.pa")
    requests = [
        ExecutionRequest({}, {"detections": str(tmp_path / f"{i}.pa")})
        for i in range(3)
    ]
    projections = []
    select = runtime.select_targets

    def project(plan, targets):
        projections.append(targets)
        return select(plan, targets)

    with ArtifactStore(str(tmp_path / "cache")) as store:
        with ExecutionContext(
            joined_graph(),
            store,
            procedures=PROCEDURES,
            overrides={"detections": truth},
        ) as ctx:
            monkeypatch.setattr(runtime, "select_targets", project)
            ctx.start(requests)
        assert [o.state for o in ctx.outcomes] == ["completed"] * 3
        assert projections == [["detections"]]
