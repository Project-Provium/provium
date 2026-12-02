import pytest
from pydantic import ValidationError

from provium_cloud.deployment import CloudDeployment


def local_config(tmp_path):
    return {
        "provider": "local",
        "state": {"backend": "sqlite", "options": {"path": str(tmp_path / "state.db")}},
        "artifacts": {
            "backend": "file",
            "options": {"location": str(tmp_path / "artifacts")},
        },
    }


def test_local_deployment_needs_only_state_and_artifacts(tmp_path):
    config = local_config(tmp_path)
    deployment = CloudDeployment.model_validate(config)
    settings = deployment.resolve(procedure="debug.Task", overrides={"timeout": "2m"})
    assert settings.model_dump() == {"timeout": 120}
    with pytest.raises(ValidationError, match="job_queue"):
        deployment.resolve(procedure="debug.Task", overrides={"job_queue": "queue"})
    for options in (
        {"defaults": {"job_queue": "batch"}},
        {"routes": [{"match": "tags.cpu", "job_definition": "image"}]},
    ):
        with pytest.raises(ValidationError, match="Batch"):
            CloudDeployment.model_validate({**config, **options})
    with pytest.raises(ValidationError, match="region"):
        CloudDeployment.model_validate({**config, "provider": "aws"})
    with pytest.raises(ValidationError, match="region"):
        CloudDeployment.model_validate({**config, "region": "us-east-1"})


def test_controller_runs_real_local_pipeline_and_serves_logs(
    tmp_path, document, monkeypatch
):
    from cloud_fixtures import graph

    from infrastructure.aws.runtime.live_test import running_controller
    from provium_cloud import CloudClient

    monkeypatch.setenv("PROVIUM_CLOUD_LOCAL_DIR", str(tmp_path / "jobs"))
    # An accidental AWS SDK lookup would fail immediately.
    monkeypatch.setenv("AWS_PROFILE", "no-such-profile")
    deployment = CloudDeployment.model_validate(local_config(tmp_path))
    with (
        running_controller(deployment, interval=0.02) as url,
        CloudClient(url) as client,
    ):
        run = client.enqueue_pipeline(graph(), {"document": document})
        result = client.wait(run.id, interval=0.05, timeout=10)
        result.raise_for_failure()
        job = client.attempts(run.id, "count").generations[-1].job_ids[0]
        assert job.startswith("local-")
        client.fetch(run.id, "count", str(tmp_path / "result.pa"))
        assert (tmp_path / "result.pa").is_file()
        page = client.logs(job, limit=1)
        assert page["events"] and page["next_cursor"]
        assert (
            client.wait(
                client.enqueue_pipeline(graph(), {"document": document}).id,
                interval=0.05,
                timeout=5,
            ).progress["reused"]
            == 2
        )
    with (
        running_controller(deployment, interval=0.02) as url,
        CloudClient(url) as client,
    ):
        assert client.logs(job)["events"][0] == page["events"][0]


def test_local_capacity_and_duplicate_submissions(tmp_path, monkeypatch):
    import fcntl
    from unittest.mock import Mock
    from uuid import uuid4

    from provium_cloud.execution.local import LocalExecutor
    from provium_cloud.state.models import Generation

    deployment = CloudDeployment.model_validate(local_config(tmp_path))
    gen = Generation(
        number=1,
        attempt=uuid4().hex,
        payload={},
        settings=deployment.resolve(procedure="task"),
        created_at=0,
        updated_at=0,
    )
    executor = LocalExecutor(tmp_path, workers=1)
    spawn = Mock()
    monkeypatch.setattr("provium_cloud.execution.local.subprocess.Popen", spawn)
    with (tmp_path / "slot-0").open("a") as slot:
        fcntl.flock(slot, fcntl.LOCK_EX)
        assert executor.submit("key", gen, deployment) is None
        assert executor.find(gen) == []
    job = executor.submit("key", gen, deployment)
    assert executor.submit("key", gen, deployment) == job
    assert executor.find(gen) == [job]
    assert spawn.call_count == 1


def test_restart_cancels_running_process_and_drains_queued_job(
    tmp_path, monkeypatch, test_catalog
):
    import os
    import time
    from pathlib import Path

    import procedures

    from infrastructure.aws.runtime.live_test import running_controller
    from provium_cloud import CloudClient

    # Advertise the existing test procedures to fresh worker interpreters.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    info = tmp_path / "local_test-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: local-test\nVersion: 1\n")
    (info / "entry_points.txt").write_text(
        "[provium.procedure_catalogs]\ntest = debug_catalog:catalog\n"
    )
    (tmp_path / "debug_catalog.py").write_text(
        "from provium import ProcedureCatalog\nfrom procedures import VALUES\n"
        "catalog = ProcedureCatalog()\ncatalog.register(VALUES)\n"
    )
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            [
                str(tmp_path),
                str(Path(procedures.__file__).parent),
                os.environ.get("PYTHONPATH", ""),
            ]
        ),
    )
    monkeypatch.setenv("PROVIUM_CLOUD_LOCAL_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("PROVIUM_CLOUD_LOCAL_WORKERS", "1")
    config = CloudDeployment.model_validate(local_config(tmp_path))
    inputs = {"count": 3, "setup_scale": 2}
    with running_controller(config, interval=0.02) as url, CloudClient(url) as client:
        slow = client.enqueue_procedure(
            "cloud.tests.Values", inputs, configuration={"delay": 15}
        )
        deadline = time.monotonic() + 6
        while (
            attempt := client.attempts(slow.id, "procedure")
        ) is None or attempt.generations[0].status != "running":
            assert time.monotonic() < deadline
            time.sleep(0.04)
        slow_job = attempt.generations[0].job_ids[0]
        while not list(scratch.glob("provium-cloud-*")):
            assert time.monotonic() < deadline
            time.sleep(0.04)
        slow_scratch = list(scratch.glob("provium-cloud-*"))

    with running_controller(config, interval=0.02) as url, CloudClient(url) as client:
        fast = client.enqueue_procedure("cloud.tests.Values", inputs)
        deadline = time.monotonic() + 3
        while (attempt := client.attempts(fast.id, "procedure")) is None:
            assert time.monotonic() < deadline
            time.sleep(0.04)
        assert attempt.generations[0].job_ids == []
        client.cancel(slow.id)
        client.wait(fast.id, timeout=6, interval=0.04).raise_for_failure()
        assert not any(path.exists() for path in slow_scratch)
        assert client.get_run(slow.id).status == "canceled"
        assert any(
            "canceled" in event["message"] for event in client.logs(slow_job)["events"]
        )
        bad = client.enqueue_procedure(
            "cloud.tests.Values", inputs, configuration={"fail": True}
        )
        assert client.wait(bad.id, timeout=6, interval=0.04).status == "failed"
        bad_job = client.attempts(bad.id, "procedure").generations[0].job_ids[0]
        deadline = time.monotonic() + 4
        while not any(
            "deliberate procedure failure" in event["message"]
            for event in client.logs(bad_job)["events"]
        ):
            assert time.monotonic() < deadline
            time.sleep(0.04)


def test_local_job_diagnostics_and_log_cursors(tmp_path):
    from provium_cloud.execution.local import LocalExecutor

    with pytest.raises(ValueError, match="positive"):
        LocalExecutor(tmp_path, workers=0)
    executor = LocalExecutor(tmp_path, workers=1)
    with pytest.raises(LookupError):
        executor.logs("../other-job")
    job = "local-" + "a" * 32
    (tmp_path / f"{job}.log").write_text("first\nsecond\n")
    first = executor.logs(job, limit=1)
    assert executor.logs(job, cursor=first["next_cursor"])["events"] == [
        {"message": "second"}
    ]
    for options in [
        {"limit": 0},
        {"cursor": "-1"},
        {"cursor": "1000"},
        {"cursor": str(2**70)},
    ]:
        with pytest.raises(ValueError):
            executor.logs(job, **options)


def test_process_start_failure_is_terminal_and_has_logs(tmp_path, monkeypatch):
    import fcntl
    from unittest.mock import Mock
    from uuid import uuid4

    from provium_cloud.execution.local import LocalExecutor
    from provium_cloud.state.models import Generation

    deployment = CloudDeployment.model_validate(local_config(tmp_path))
    gen = Generation(
        number=1,
        attempt=uuid4().hex,
        payload={},
        settings=deployment.resolve(procedure="p"),
        created_at=0,
        updated_at=0,
    )
    executor = LocalExecutor(tmp_path, workers=1)
    job = f"local-{gen.attempt}"
    with (tmp_path / f"{job}.lock").open("ab") as pending:
        fcntl.flock(pending, fcntl.LOCK_EX)
        assert executor.submit("key", gen, deployment) is None
    monkeypatch.setattr(
        "provium_cloud.execution.local.subprocess.Popen",
        Mock(side_effect=OSError("launch error")),
    )
    with pytest.raises(OSError, match="launch error"):
        executor.submit("key", gen, deployment)
    assert executor.find(gen) == [job] and executor.describe([job]) == {job: "FAILED"}
    executor.cancel(job, "FAILED", "finished")
    assert not (tmp_path / f"{job}.cancel").exists()
    assert "launch error" in executor.logs(job)["events"][0]["message"]


@pytest.mark.parametrize("cause", ["cancel", "timeout"])
def test_monitor_reaps_the_process_group_after_cleanup(tmp_path, monkeypatch, cause):
    from unittest.mock import Mock

    from provium_cloud.execution import local_worker

    path = tmp_path / "job"
    if cause == "cancel":
        path.with_suffix(".cancel").touch()
    stop = Mock()
    # One poll before the deadline, one at the deadline, then graceful cleanup.
    stop.wait.side_effect = [False, True] if cause == "cancel" else [False, False, True]
    times = iter([0, 0, 3])
    monkeypatch.setattr(local_worker, "monotonic", lambda: next(times))
    kill = Mock()
    monkeypatch.setattr(local_worker.os, "killpg", kill)
    cancel = local_worker.WorkerStop()
    local_worker._monitor(path, stop, cancel, 2)
    assert cancel.reason == (
        "Local job canceled" if cause == "cancel" else "Local job timed out"
    )
    assert cancel.is_set()
    kill.assert_called_once_with(local_worker.os.getpid(), local_worker.signal.SIGKILL)


def test_local_worker_invokes_the_shared_worker_entry_point(tmp_path, monkeypatch):
    import runpy
    import sys
    from pathlib import Path
    from unittest.mock import Mock

    from provium_cloud.execution import local_worker

    deployment = CloudDeployment.model_validate(local_config(tmp_path))
    path = tmp_path / ("local-" + "1" * 32)
    monkeypatch.setenv("PROVIUM_CLOUD_DEPLOYMENT", deployment.model_dump_json())
    monkeypatch.setattr(sys, "argv", ["local_worker", str(path), "key", "3", "0"])
    execute = Mock(return_value=True)
    monkeypatch.setattr("provium_cloud.execution.worker.execute_job", execute)
    runpy.run_path(str(Path(local_worker.__file__)), run_name="__main__")
    args, kwargs = execute.call_args
    assert args == (deployment, "key", 3, "1" * 32)
    assert kwargs["job_id"] == path.name and path.with_suffix(".done").exists()


def test_worker_preserves_the_local_timeout_reason():
    from unittest.mock import Mock

    from provium_cloud.execution.worker import WorkerStop, _wait

    interrupted = WorkerStop()
    interrupted.reason = "Local job timed out"
    interrupted.set()
    with pytest.raises(RuntimeError, match="Local job timed out"):
        _wait(Mock(), {}, {}, interrupted, 1, 0, None)


def test_local_executor_rejects_job_directory_without_exclusive_locks(
    tmp_path, monkeypatch
):
    from provium_cloud.execution.local import LocalExecutor

    monkeypatch.setattr("fcntl.flock", lambda fd, mode: None)
    with pytest.raises(ValueError, match="PROVIUM_CLOUD_LOCAL_DIR"):
        LocalExecutor(tmp_path, workers=1)
    assert not list(tmp_path.iterdir())
