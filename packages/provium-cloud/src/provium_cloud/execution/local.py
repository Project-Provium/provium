"""Single-host process executor with durable logs and OS-owned job slots."""

import fcntl
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from typing import IO, Any

from provium_cloud.deployment import CloudDeployment
from provium_cloud.state.models import Generation


def _acquire(file: IO[bytes]) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class LocalExecutor:
    def __init__(self, directory: Path, *, workers: int) -> None:
        if workers < 1:
            raise ValueError("local worker count must be positive")
        self.directory = directory.resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Job ownership relies on locks belonging to open file descriptions.
        with (
            NamedTemporaryFile(dir=self.directory) as probe,
            open(probe.name, "ab") as other,
        ):
            fcntl.flock(probe, fcntl.LOCK_EX)
            if _acquire(other):
                raise ValueError(
                    "Set PROVIUM_CLOUD_LOCAL_DIR to a filesystem that supports "
                    "exclusive flock locks on independently opened files"
                )
        self.workers = workers

    def _path(self, job: str) -> Path:
        if not re.fullmatch(r"local-[0-9a-f]{32}", job):
            raise LookupError(f"unknown local job: {job}")
        return self.directory / job

    def submit(
        self, key: str, generation: Generation, deployment: CloudDeployment
    ) -> str | None:
        job = f"local-{generation.attempt}"
        path = self._path(job)
        log = path.with_suffix(".log")
        with path.with_suffix(".lock").open("ab") as lock:
            acquired = _acquire(lock)
            if log.exists():
                return job
            if not acquired:
                return None
            for index in range(self.workers):
                with (self.directory / f"slot-{index}").open("ab") as slot:
                    if _acquire(slot):
                        self._launch(
                            path,
                            key,
                            generation,
                            deployment,
                            (lock.fileno(), slot.fileno()),
                        )
                        return job
        return None

    @staticmethod
    def _launch(
        path: Path,
        key: str,
        generation: Generation,
        deployment: CloudDeployment,
        locks: tuple[int, int],
    ) -> None:
        with path.with_suffix(".log").open("xb") as output:
            try:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-u",
                        "-m",
                        "provium_cloud.execution.local_worker",
                        str(path),
                        key,
                        str(generation.number),
                        str(generation.settings.timeout or 0),
                    ],
                    env={
                        **os.environ,
                        "PROVIUM_CLOUD_DEPLOYMENT": deployment.model_dump_json(),
                        "PYTHONUNBUFFERED": "1",
                    },
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    # The worker owns both locks even if the controller exits.
                    pass_fds=locks,
                )
            except OSError as error:
                output.write(f"Could not start local worker: {error}\n".encode())
                raise
        Thread(target=process.wait, daemon=True).start()

    def find(self, generation: Generation) -> list[str]:
        job = f"local-{generation.attempt}"
        return [job] if self._path(job).with_suffix(".log").exists() else []

    def describe(self, jobs: list[str]) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for job in jobs:
            path = self._path(job)
            with path.with_suffix(".lock").open("ab") as lock:
                if not _acquire(lock):
                    statuses[job] = "RUNNING"
                else:
                    statuses[job] = (
                        "SUCCEEDED" if path.with_suffix(".done").exists() else "FAILED"
                    )
        return statuses

    def cancel(self, job: str, status: str, reason: str) -> None:
        if status == "RUNNING":
            self._path(job).with_suffix(".cancel").touch()

    def logs(
        self, job_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        if not 1 <= limit <= 10000:
            raise ValueError("log limit must be between 1 and 10000")
        offset = int(cursor or 0)
        if offset < 0:
            raise ValueError("invalid local log cursor")
        with self._path(job_id).with_suffix(".log").open("rb") as stream:
            if offset > os.fstat(stream.fileno()).st_size:
                raise ValueError("invalid local log cursor")
            stream.seek(offset)
            events: list[dict[str, str]] = []
            for _ in range(limit):
                line = stream.readline(65536)
                if not line:
                    break
                events.append({"message": line.decode(errors="replace").rstrip("\n")})
            return {"events": events, "next_cursor": str(stream.tell())}
