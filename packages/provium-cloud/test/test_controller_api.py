import pytest
from cloud_fixtures import graph
from test_client import deployment


def test_controller_owns_admission_and_history(tmp_path):
    from fastapi.testclient import TestClient

    from provium_cloud.server import create_app

    with TestClient(create_app(deployment(tmp_path), token="secret")) as http:
        assert http.get("/v1/runs").status_code == 401
        http.headers["Authorization"] = "Bearer secret"
        body = {"graph": graph(), "artifact_bindings": {"count": "truth.pa"}}
        response = http.post("/v1/plans", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["tasks"] == {}
        assert http.get("/v1/runs").json()["items"] == []
        assert http.post("/v1/runs", json=body).status_code == 422
        assert http.get("/v1/runs/missing").status_code == 404


def test_invalid_controller_interval(tmp_path):
    from provium_cloud.server import create_app

    with pytest.raises(ValueError, match="interval"):
        create_app(deployment(tmp_path), interval=0)


def test_http_client_transfers_local_inputs_and_outputs(
    tmp_path, document, monkeypatch
):
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from provium_cloud import CloudClient
    from provium_cloud.server import create_app

    uid = uuid4()
    spec = graph()
    spec["targets"]["original"] = "$inputs.document"
    with TestClient(
        create_app(deployment(tmp_path)), base_url="http://localhost"
    ) as http:
        with CloudClient("http://localhost") as client:
            monkeypatch.setattr(client, "_http", http)
            job = client.enqueue_pipeline(
                spec,
                {},
                run_id=uid,
                targets=["original"],
                artifact_bindings={"original": document},
            )
            assert job.id == str(uid)
            assert (
                client.enqueue_pipeline(
                    spec,
                    {},
                    run_id=uid,
                    targets=["original"],
                    artifact_bindings={"original": document},
                ).id
                == job.id
            )
            assert (
                http.post(
                    "/v1/runs", json={"graph": spec, "run_id": "invalid"}
                ).status_code
                == 422
            )
            with pytest.raises(ValueError, match="controller returned 409"):
                client.enqueue_pipeline(spec, {"document": document}, run_id=uid)
            document.unlink()
            result = client.wait(job.id, timeout=2)
            assert result.status == "succeeded" and result.progress["total"] == 0
            assert "deployment" not in http.get(f"/v1/runs/{job.id}").json()
            dest = tmp_path / "download.pa"
            client.fetch(job.id, "original", str(dest))
            assert dest.stat().st_size > 0
            assert client.list_runs().items[0].id == job.id


def test_cli_uses_configured_controller_and_reports_connection_failure(
    monkeypatch, capsys
):
    from provium.cli import run

    monkeypatch.setenv("PROVIUM_CLOUD_URL", "http://127.0.0.1:0")
    assert run(["cloud", "list"]) == 2
    assert (
        "cannot connect to controller at http://127.0.0.1:0" in capsys.readouterr().err
    )


def test_controller_requires_token_for_nonlocal_listener(tmp_path, monkeypatch, capsys):
    from provium.cli import run

    path = tmp_path / "deployment.json"
    path.write_text(deployment(tmp_path).model_dump_json())
    monkeypatch.delenv("PROVIUM_CLOUD_TOKEN", raising=False)
    assert run(["cloud", "controller", "-d", str(path), "--host", "0.0.0.0"]) == 2
    assert "PROVIUM_CLOUD_TOKEN" in capsys.readouterr().err


def test_fetch_overwrite_conflicts_and_pinned_remote_reuse(
    tmp_path, document, monkeypatch
):
    from fastapi.testclient import TestClient

    from provium_cloud import CloudClient
    from provium_cloud.server import create_app

    spec = graph()
    spec["targets"]["original"] = "$inputs.document"
    with (
        TestClient(
            create_app(deployment(tmp_path)), base_url="http://localhost"
        ) as http,
        CloudClient("http://localhost") as client,
    ):
        monkeypatch.setattr(client, "_http", http)
        run = client.enqueue_pipeline(
            spec, {}, targets=["original"], artifact_bindings={"original": document}
        )
        ref = client.get_run(run.id).outputs["original"]
        # A pinned reference in the controller namespace can be reused by a remote
        # client, even when that client cannot open the controller's local path.
        import provium_pipeline.store as store

        local_path = store.local_path
        with monkeypatch.context() as patch:
            patch.setattr("provium_cloud.client.Path.is_file", lambda self: False)
            reused = client.enqueue_pipeline(
                spec, {}, targets=["original"], artifact_bindings={"original": ref}
            )
        assert reused.artifact_bindings["$inputs.document"] == ref
        destination = tmp_path / "result.pa"
        destination.write_text("existing")
        with pytest.raises(FileExistsError):
            client.fetch(run.id, "original", str(destination))
        assert destination.read_text() == "existing"
        client.fetch(run.id, "original", str(destination), overwrite=True)
        client.fetch(run.id, "original", str(destination))
        assert destination.read_bytes() == document.read_bytes()
        assert local_path(ref["location"]).exists()


def test_api_reuses_state_backend_for_polling(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from provium_cloud import runtime
    from provium_cloud.server import create_app

    with TestClient(
        create_app(deployment(tmp_path)), base_url="http://localhost"
    ) as http:
        monkeypatch.setattr(
            runtime,
            "open_state",
            lambda *a, **kw: pytest.fail("polling reopened state"),
        )
        assert http.get("/v1/runs").json()["items"] == []


def test_restart_resumes_queued_work_and_preserves_request_id(
    tmp_path, document, monkeypatch
):
    from cloud_fixtures import LocalBatch
    from fastapi.testclient import TestClient

    from provium_cloud import CloudClient
    from provium_cloud.execution.controller import Controller
    from provium_cloud.server import create_app

    config = deployment(tmp_path)
    with monkeypatch.context() as pause:
        pause.setattr(Controller, "serve", lambda self, *, interval, stop: stop.wait())
        with (
            TestClient(create_app(config), base_url="http://localhost") as http,
            CloudClient() as client,
        ):
            pause.setattr(client, "_http", http)
            first = client.enqueue_pipeline(
                graph(), {"document": document}, request_id="restart"
            )
            assert first.status == "queued"

    executor = LocalBatch()
    tick = Controller.tick

    def advance(controller):
        tick(controller)
        executor.drain()

    monkeypatch.setattr(Controller, "tick", advance)
    monkeypatch.setattr(Controller, "provider", lambda self, deployment: executor)
    with (
        TestClient(
            create_app(config, interval=0.01), base_url="http://localhost"
        ) as http,
        CloudClient() as client,
    ):
        monkeypatch.setattr(client, "_http", http)
        assert (
            client.enqueue_pipeline(
                graph(), {"document": document}, request_id="restart"
            ).id
            == first.id
        )
        result = client.wait(first.id, timeout=10, interval=0.05)
        assert result.status == "succeeded" and executor.submissions == 2
        assert (
            client.attempts(result.id, "count").generations[0].payload.get("deployment")
            is None
        )
        source = f"cache:{result.tasks['count'].computation}/word_count"
        bound = client.enqueue_pipeline(
            graph(), {}, artifact_bindings={"count": source}
        )
        assert client.wait(bound.id).outputs == result.outputs


def test_http_errors_health_and_admission_contract(tmp_path, test_catalog, monkeypatch):
    from fastapi.testclient import TestClient

    from provium_cloud import CloudClient
    from provium_cloud.execution.controller import Controller
    from provium_cloud.server import create_app

    monkeypatch.setattr(
        Controller, "serve", lambda self, *, interval, stop: stop.wait()
    )
    with (
        TestClient(
            create_app(deployment(tmp_path)), base_url="http://localhost"
        ) as http,
        CloudClient() as client,
    ):
        monkeypatch.setattr(client, "_http", http)
        assert http.get("/v1/health").json()["status"] == "ok"
        assert (
            http.get(
                "/v1/runs", headers={"Origin": "https://somewhere.example"}
            ).status_code
            == 403
        )
        denied = http.get("/v1/runs", headers={"Host": "other.example"})
        with pytest.raises(ValueError, match="400"):
            client._check(denied)
        assert http.post("/v1/plans", json={}).status_code == 422
        assert http.post("/v1/runs", files={"wrong": ("x.pa", b"")}).status_code == 422
        assert (
            http.post(
                "/v1/runs", json={"graph": graph(), "inputs": {"document": {}}}
            ).status_code
            == 422
        )
        with pytest.raises(LookupError, match="unknown run"):
            client.get_run("missing")
        with pytest.raises(ValueError, match="unknown invocation inputs"):
            client.enqueue_pipeline(graph(), {"unknown": 4})
        optional = client.enqueue_procedure("cloud.tests.Optional", {})
        assert optional.inputs == {"source": None}
        assert client.attempts(optional.id, "procedure") is None
        with pytest.raises(LookupError, match="unavailable"):
            client.fetch(optional.id, "unknown", str(tmp_path / "no-output.pa"))
        with pytest.raises(ValueError, match="interval"):
            client.wait(optional.id, interval=0)
        values = client.enqueue_procedure(
            "cloud.tests.Values", {"count": "4", "setup_scale": 2}
        )
        assert values.inputs["count"]["value_input"]["value"] == 4
        body = {
            "graph": graph(),
            "artifact_bindings": {
                "count": {
                    "location": (tmp_path / "outside.pa").as_uri(),
                    "identity": "x",
                    "fingerprint": {},
                }
            },
        }
        assert http.post("/v1/runs", json=body).status_code == 422
        schema = http.get("/openapi.json").json()["paths"]["/v1/runs"]["post"]
        assert set(schema["requestBody"]["content"]) == {
            "application/json",
            "multipart/form-data",
        }


def test_local_configuration_and_daemon_overrides(tmp_path, monkeypatch):
    import argparse

    from provium_cloud.cli.arguments import deployment as resolve
    from provium_cloud.client import controller_url

    with pytest.raises(TypeError, match="table"):
        controller_url({"cloud": "unused"})
    config = tmp_path / "deployment.json"
    config.write_text(deployment(tmp_path).model_dump_json())
    override = resolve(
        argparse.Namespace(
            deployment=config,
            deployment_set=["defaults.job_queue=other"],
            region="us-west-2",
        )
    )
    assert override.region == "us-west-2" and override.defaults.job_queue == "other"


def test_shared_file_uploaded_once_and_empty_filter_matches_no_runs(
    tmp_path, document, monkeypatch
):
    from fastapi.testclient import TestClient

    from provium_cloud import CloudClient, server
    from provium_cloud.runtime import CloudRuntime

    config = deployment(tmp_path)
    with CloudRuntime(config) as runtime:
        pinned = runtime.artifacts.inspect(str(document))
    sizes = []
    admit = server._admit

    def capture(runtime, submission, files):
        sizes.append(len(files))
        return admit(runtime, submission, files)

    monkeypatch.setattr(server, "_admit", capture)
    spec = graph()
    spec["inputs"]["another"] = spec["inputs"]["document"]
    spec["targets"].update({"a": "$inputs.document", "b": "$inputs.another"})
    with (
        TestClient(server.create_app(config), base_url="http://localhost") as http,
        CloudClient() as client,
    ):
        monkeypatch.setattr(client, "_http", http)
        run = client.enqueue_pipeline(
            spec, {}, targets=["a", "b"], artifact_bindings={"a": pinned, "b": pinned}
        )
        assert (
            run.artifact_bindings["$inputs.document"]["fingerprint"]
            == pinned["fingerprint"]
        )
        assert sizes == [1]
        assert client.list_runs(statuses=[]).items == []


def test_fetch_does_not_publish_a_redirect_response(tmp_path):
    import httpx

    from provium_cloud import CloudClient

    destination = tmp_path / "result.pa"
    with CloudClient("http://localhost") as client:
        client._http.close()
        client._http = httpx.Client(
            base_url=client.url,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    302, headers={"Location": "/sign-in"}, text="sign in"
                )
            ),
        )
        with pytest.raises(ValueError, match="302"):
            client.fetch("run", "result", str(destination))
        assert not destination.exists()


@pytest.mark.parametrize("code", ["404", "NoSuchBucket", "NoSuchKey"])
def test_missing_s3_input_reports_its_location_without_admitting_a_run(
    tmp_path, monkeypatch, code
):
    from unittest.mock import Mock

    from botocore.exceptions import ClientError
    from fastapi.testclient import TestClient

    from provium_cloud.server import create_app

    sdk = Mock()
    sdk.download_file.side_effect = ClientError({"Error": {"Code": code}}, "HeadObject")
    monkeypatch.setattr("boto3.client", lambda service: sdk)
    location = "s3://inputs/missing.pa"
    with TestClient(
        create_app(deployment(tmp_path)),
        base_url="http://localhost",
        raise_server_exceptions=False,
    ) as http:
        response = http.post(
            "/v1/runs", json={"graph": graph(), "inputs": {"document": location}}
        )
        assert response.status_code == 404, response.text
        assert location in response.json()["detail"]
        assert http.get("/v1/runs").json()["items"] == []
