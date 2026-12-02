"""Entry point for a local job running in its own POSIX process group."""

import os
import signal
import sys
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from provium_cloud.deployment import CloudDeployment
from provium_cloud.execution.worker import WorkerStop, execute_job


def _monitor(path: Path, stop: Event, cancel: WorkerStop, timeout: int) -> None:
    started = monotonic()
    while not stop.wait(0.25):
        if path.with_suffix(".cancel").exists():
            reason = "Local job canceled"
        elif timeout and monotonic() - started >= timeout:
            reason = "Local job timed out"
        else:
            continue
        print(reason, flush=True)
        cancel.reason = reason
        cancel.set()
        # Allow the worker to clean up. A hung worker and its children still
        # belong to our isolated process group after a controller restart.
        stop.wait(5)
        os.killpg(os.getpid(), signal.SIGKILL)
        return


def run(path: Path, key: str, number: int, timeout: int) -> None:
    deployment = CloudDeployment.model_validate_json(
        os.environ["PROVIUM_CLOUD_DEPLOYMENT"]
    )
    print(f"Starting {path.name} for computation {key}", flush=True)
    stop, cancel = Event(), WorkerStop()
    monitor = Thread(target=_monitor, args=(path, stop, cancel, timeout), daemon=True)
    monitor.start()
    try:
        execute_job(
            deployment,
            key,
            number,
            path.name.removeprefix("local-"),
            job_id=path.name,
            cancel=cancel,
        )
        print(f"Finished {path.name}", flush=True)
        path.with_suffix(".done").touch()
    finally:
        stop.set()
        monitor.join()


if __name__ == "__main__":
    run(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
