from unittest.mock import Mock

import pytest

from provium_cloud.deployment import CloudDeployment
from provium_cloud.runtime import CloudRuntime


def deployment(tmp_path):
    return CloudDeployment.model_validate(
        {
            "provider": "aws",
            "region": "us-east-1",
            "state": {
                "backend": "sqlite",
                "options": {"path": str(tmp_path / "state")},
            },
            "artifacts": {
                "backend": "file",
                "options": {"location": str(tmp_path / "artifacts")},
            },
            "defaults": {"job_queue": "cpu", "job_definition": "worker:1"},
        }
    )


def test_client_owned_resources_close_on_open_failure(tmp_path, monkeypatch):
    artifact = Mock()
    monkeypatch.setattr("provium_cloud.runtime.open_artifacts", lambda _: artifact)

    def fail(*args, **kwargs):
        raise RuntimeError("state unavailable")

    monkeypatch.setattr("provium_cloud.runtime.open_state", fail)
    with pytest.raises(RuntimeError):
        CloudRuntime(deployment(tmp_path))
    artifact.close.assert_called_once()
    artifact.close.reset_mock()
    with pytest.raises(RuntimeError):
        CloudRuntime(deployment(tmp_path), artifacts=artifact)
    artifact.close.assert_not_called()


def test_injected_backend_is_not_closed(tmp_path):
    artifact = Mock()
    with CloudRuntime(deployment(tmp_path), artifacts=artifact, state=Mock()):
        pass
    artifact.close.assert_not_called()


def test_client_queries_wait_and_missing_outputs(tmp_path, document, monkeypatch):
    import yaml

    path = tmp_path / "deployment.yaml"
    path.write_text(yaml.safe_dump(deployment(tmp_path).model_dump(mode="json")))
    with CloudRuntime.from_file(path) as client:
        run = client.enqueue_procedure(
            "provium_text_pipeline_example.TokenizeV1",
            {"source": str(document)},
            request_id="one",
        )
        assert (
            client.enqueue_procedure(
                "provium_text_pipeline_example.TokenizeV1",
                {"source": str(document)},
                request_id="one",
            ).id
            == run.id
        )
        assert client.lookup("missing") is None
        assert client.attempts(run.id, "procedure") is None
        with pytest.raises(LookupError):
            client.fetch(run.id, "destination", str(tmp_path / "not-yet.pa"))


def test_ordinary_run_keeps_legacy_record_and_request_identity(tmp_path, document):
    import json
    import sqlite3

    from provium.semantic import canonical_hash

    from provium_cloud.invocations.planning import prepare_procedure

    config = deployment(tmp_path)
    with CloudRuntime(config) as client:
        plan = prepare_procedure("provium_text_pipeline_example.TokenizeV1", config)
        run = client.enqueue(plan, {"source": str(document)}, request_id="original")
        with sqlite3.connect(tmp_path / "state") as db:
            (raw,) = db.execute(
                "SELECT data FROM provium_cloud_state WHERE identity=?", (run.id,)
            ).fetchone()
        assert "artifact_bindings" not in json.loads(raw)
        assert "submission_digest" not in json.loads(raw)
        assert client.get_run(run.id).artifact_bindings == {}
        legacy_digest = canonical_hash(
            {
                "plan": plan.model_dump(
                    mode="json", include={"graph", "tasks", "targets"}
                ),
                "inputs": {"source": run.inputs["source"]["fingerprint"]},
                "deployment": config.model_dump(mode="json"),
            }
        )
        with client.state.transaction() as tx:
            assert tx.request("original") == (run.id, legacy_digest)
