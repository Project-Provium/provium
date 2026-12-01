"""Opt-in end-to-end assertions executed by the private AWS Batch test driver."""

import json
import os
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import uvicorn
from provium.session import session
from provium_text_pipeline_example.artifact.word_count import WordCountV1Artifact

from provium_cloud import CloudClient
from provium_cloud.deployment import CloudDeployment
from provium_cloud.server import create_app
from provium_cloud.state.models import RunInfo

GRAPH = {
    "inputs": {"document": "provium_text_pipeline_example.DocumentV1"},
    "nodes": {
        "tokens": {
            "procedure": "provium_text_pipeline_example.TokenizeV1",
            "inputs": {"source": "$inputs.document"},
        },
        "count": {
            "procedure": "provium_text_pipeline_example.CountWordsV1",
            "inputs": {"tokens": "$nodes.tokens.destination"},
        },
    },
    "targets": {"count": "$nodes.count.word_count"},
}


@contextmanager
def running_controller(
    deployment: CloudDeployment, *, interval: float = 2
) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(deployment, interval=interval),
                log_level="warning",
                ws="none",
            )
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("test controller failed to start")
                time.sleep(0.01)
            yield url
        finally:
            server.should_exit = True
            thread.join()


def complete(client: CloudClient, *runs: RunInfo) -> list[RunInfo]:
    results = [client.wait(run.id, timeout=600, interval=0.5) for run in runs]
    for result in results:
        result.raise_for_failure()
    return results


def test_pipeline_procedure_deduplication_force_and_management(tmp_path: Path):
    deployment = CloudDeployment.model_validate(
        {
            "provider": "aws",
            "region": os.environ["AWS_DEFAULT_REGION"],
            "state": {
                "backend": "postgres",
                "options": {"connection_env": "PROVIUM_CLOUD_DATABASE_URL"},
            },
            "artifacts": {
                "backend": "s3",
                "options": {"location": f"s3://{os.environ['TEST_BUCKET']}/artifacts"},
            },
            "defaults": {
                "job_queue": os.environ["TEST_QUEUE"],
                "job_definition": os.environ["TEST_WORKER"],
                "timeout": 300,
            },
        }
    )
    text, document = tmp_path / "document.txt", tmp_path / "document.pa"
    text.write_text("one two two", encoding="utf-8")
    subprocess.run(
        [
            "provium",
            "artifact",
            "load",
            "provium_text_pipeline_example.DocumentV1",
            str(text),
            str(document),
        ],
        check=True,
    )
    with running_controller(deployment) as url, CloudClient(url) as client:
        first = client.enqueue_pipeline(
            GRAPH, {"document": str(document)}, request_id="first"
        )
        assert (
            client.enqueue_pipeline(
                GRAPH, {"document": str(document)}, request_id="first"
            ).id
            == first.id
        )
        second = client.enqueue_procedure(
            "provium_text_pipeline_example.TokenizeV1", {"source": str(document)}
        )
        # A different graph shape must reuse the shared tokenize computation.
        shared = client.enqueue_pipeline(
            {
                "inputs": GRAPH["inputs"],
                "nodes": {"other": GRAPH["nodes"]["tokens"]},
                "targets": {"tokens": "$nodes.other.destination"},
            },
            {"document": str(document)},
        )
        first, second, shared = complete(client, first, second, shared)
        assert first.progress["completed"] == first.progress["total"] == 2
        assert (
            first.tasks["tokens"].computation
            == second.tasks["procedure"].computation
            == shared.tasks["other"].computation
        )
        for node in first.tasks:
            computation = client.attempts(first.id, node)
            assert computation is not None
            assert len(computation.generations) == 1
            assert len(computation.generations[0].job_ids) == 1
        output = tmp_path / "count.pa"
        client.fetch(first.id, "count", str(output))
        with session():
            assert WordCountV1Artifact.open(output).read() == 3
        cached = complete(
            client, client.enqueue_pipeline(GRAPH, {"document": str(document)})
        )[0]
        assert cached.progress["reused"] == 2
        forced = client.enqueue_pipeline(GRAPH, {"document": str(document)}, force=True)
        duplicate = client.enqueue_pipeline(
            GRAPH, {"document": str(document)}, force=True
        )
        forced, duplicate = complete(client, forced, duplicate)
        for node in forced.tasks:
            computation = client.attempts(forced.id, node)
            assert computation is not None
            assert len(computation.generations) == 2
            assert len(computation.generations[-1].job_ids) == 1
            assert (
                forced.tasks[node].generation == duplicate.tasks[node].generation == 2
            )
        # A separate CLI process submits to the same controller.
        args = ["provium", "cloud"]
        response = subprocess.run(
            [
                *args,
                "enqueue",
                "--controller-url",
                url,
                "--procedure",
                "provium_text_pipeline_example.TokenizeV1",
                "--input",
                f"source={document}",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        identity = json.loads(response.stdout)["id"]
        # Cached work can finish between submission and cancellation.
        canceled = client.cancel(identity)
        if canceled.status == "canceled":
            complete(client, client.retry(identity))
        else:
            canceled.raise_for_failure()
        status = subprocess.run(
            [*args, "status", "--controller-url", url, identity],
            check=True,
            capture_output=True,
            text=True,
        )
        assert json.loads(status.stdout)["status"] == "succeeded"
        listed = client.list_runs(input_set_id=first.input_set_id)
        assert first.id in {item.id for item in listed.items}
