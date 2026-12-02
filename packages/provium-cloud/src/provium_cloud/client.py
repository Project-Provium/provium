"""HTTP client for a configured Provium Cloud controller."""

import filecmp
import json
import math
import os
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, BinaryIO, Self, cast
from urllib.parse import quote
from uuid import UUID

from provium_cloud.deployment import SchedulingOptions
from provium_cloud.invocations.models import (
    ArtifactSource,
    InvocationPlan,
    PinnedArtifact,
    PipelineGraph,
)
from provium_cloud.invocations.request import Invocation
from provium_cloud.state.models import Computation, RunHistory, RunInfo

if TYPE_CHECKING:
    import httpx


DEFAULT_URL = "http://127.0.0.1:8765"
URL_ENV = {"cloud.controller_url": "PROVIUM_CLOUD_URL"}


def controller_url(settings: Mapping[str, object]) -> str:
    cloud = settings.get("cloud", {})
    if not isinstance(cloud, dict):
        raise TypeError("cloud configuration must be a table")
    return str(cast(dict[str, object], cloud).get("controller_url", DEFAULT_URL))


class CloudClient:
    def __init__(self, url: str | None = None, *, token: str | None = None) -> None:
        import httpx
        from provium.configuration import load_configuration

        self.url = url or controller_url(
            load_configuration(environment_aliases=URL_ENV)
        )
        token = token if token is not None else os.getenv("PROVIUM_CLOUD_TOKEN")
        self._http = httpx.Client(
            base_url=self.url,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=60,
        )

    @staticmethod
    def _check(response: "httpx.Response") -> None:
        if not response.is_success:
            response.read()
            try:
                message = response.json()["detail"]
            except (ValueError, KeyError, TypeError):
                message = response.text
            if response.status_code == 404:
                raise LookupError(message)
            raise ValueError(f"controller returned {response.status_code}: {message}")

    def _request(self, method: str, path: str, **options: Any) -> Any:
        import httpx

        try:
            response = self._http.request(method, path, **options)
        except httpx.ConnectError as error:
            raise ConnectionError(
                f"cannot connect to controller at {self.url}"
            ) from error
        self._check(response)
        return response.json()

    def plan(self, submission: Invocation) -> InvocationPlan:
        return InvocationPlan.model_validate(
            self._request(
                "POST",
                "/v1/plans",
                json=submission.model_dump(mode="json", exclude={"inputs", "run_id"}),
            )
        )

    def submit(self, submission: Invocation) -> RunInfo:
        from provium_pipeline.store import local_path
        from provium_pipeline.values import encode_value

        plan = self.plan(submission)
        if (
            submission.inputs.keys()
            - plan.graph.inputs.keys()
            - set(plan.pruned_inputs)
        ):
            raise ValueError("unknown invocation inputs")
        with ExitStack() as stack:
            files: dict[str, tuple[str, BinaryIO, str]] = {}

            @cache
            def upload(location: str) -> str:
                if location.startswith(("s3://", "cache:")):
                    return location
                key = f"upload:{len(files)}"
                files[key] = (
                    "artifact.pa",
                    stack.enter_context(local_path(location).open("rb")),
                    "application/octet-stream",
                )
                return key

            def pinned(src: PinnedArtifact) -> dict[str, Any]:
                location = src.location
                if not (
                    location.startswith("file://")
                    and not local_path(location).is_file()
                ):
                    location = upload(location)
                return {**src.model_dump(), "location": location}

            payload = submission.model_dump(
                mode="json", exclude={"inputs", "artifact_bindings", "run_id"}
            )
            if submission.run_id is not None:
                payload["run_id"] = str(submission.run_id)
            inputs = {}
            for name, kind in plan.graph.inputs.items():
                value = submission.inputs.get(name)
                if value is not None:
                    inputs[name] = (
                        upload(str(value))
                        if isinstance(kind, str)
                        else encode_value(kind, value)
                    )
            payload["inputs"] = inputs
            bindings = {}
            for name, binding in plan.artifact_bindings.items():
                src = binding.source
                bindings[name] = (
                    pinned(src) if isinstance(src, PinnedArtifact) else upload(src)
                )
            payload["artifact_bindings"] = bindings
            options = (
                {"files": files, "data": {"invocation": json.dumps(payload)}}
                if files
                else {"json": payload}
            )
            return RunInfo.model_validate(self._request("POST", "/v1/runs", **options))

    def enqueue_pipeline(
        self,
        graph: PipelineGraph | Mapping[str, Any] | str | Path,
        inputs: dict[str, Any],
        *,
        request_id: str | None = None,
        run_id: UUID | str | None = None,
        targets: Sequence[str] | None = None,
        artifact_bindings: Mapping[str, ArtifactSource] | None = None,
        force: bool | Sequence[str] = False,
        overrides: SchedulingOptions | Mapping[str, object] | None = None,
    ) -> RunInfo:
        sources = {
            k: str(v) if isinstance(v, Path) else v
            for k, v in (artifact_bindings or {}).items()
        }
        return self.submit(
            Invocation.model_validate(
                {
                    "graph": PipelineGraph.load(graph),
                    "inputs": inputs,
                    "artifact_bindings": sources,
                    "request_id": request_id,
                    "run_id": run_id,
                    "targets": targets,
                    "force": force,
                    "overrides": overrides,
                }
            )
        )

    def enqueue_procedure(
        self,
        procedure: str,
        inputs: dict[str, Any],
        *,
        request_id: str | None = None,
        run_id: UUID | str | None = None,
        configuration: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
        force: bool = False,
        overrides: SchedulingOptions | Mapping[str, object] | None = None,
    ) -> RunInfo:
        return self.submit(
            Invocation.model_validate(
                {
                    "procedure": procedure,
                    "inputs": inputs,
                    "request_id": request_id,
                    "run_id": run_id,
                    "configuration": configuration or {},
                    "tags": tags,
                    "force": force,
                    "overrides": overrides,
                }
            )
        )

    def get_run(self, identity: str) -> RunInfo:
        return RunInfo.model_validate(
            self._request("GET", f"/v1/runs/{quote(identity, safe='')}")
        )

    def list_runs(
        self,
        *,
        statuses: list[str] | None = None,
        input_set_id: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> RunHistory:
        params = {
            "status": [""] if statuses == [] else statuses,
            "input_set_id": input_set_id,
            "cursor": cursor,
            "limit": limit,
        }
        return RunHistory.model_validate(
            self._request(
                "GET",
                "/v1/runs",
                params={k: v for k, v in params.items() if v is not None},
            )
        )

    def cancel(self, identity: str) -> RunInfo:
        return RunInfo.model_validate(
            self._request("POST", f"/v1/runs/{quote(identity, safe='')}/cancel")
        )

    def retry(self, identity: str) -> RunInfo:
        return RunInfo.model_validate(
            self._request("POST", f"/v1/runs/{quote(identity, safe='')}/retry")
        )

    def attempts(self, identity: str, node: str) -> Computation | None:
        raw = self._request(
            "GET",
            f"/v1/runs/{quote(identity, safe='')}/tasks/"
            f"{quote(node, safe='')}/attempts",
        )
        return Computation.model_validate(raw) if raw is not None else None

    def lookup(self, computation: str) -> dict[str, Any] | None:
        return self._request(
            "GET", f"/v1/computations/{quote(computation, safe='')}/outputs"
        )

    def logs(
        self, job_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/v1/jobs/{quote(job_id, safe='')}/logs",
            params={"limit": limit, **({"cursor": cursor} if cursor else {})},
        )

    def wait(
        self, identity: str, *, timeout: float | None = None, interval: float = 2
    ) -> RunInfo:
        if (
            not math.isfinite(interval)
            or interval <= 0
            or timeout is not None
            and (not math.isfinite(timeout) or timeout < 0)
        ):
            raise ValueError("invalid wait interval or timeout")
        deadline = monotonic() + timeout if timeout is not None else None
        while True:
            run = self.get_run(identity)
            if run.status not in ("queued", "running"):
                return run
            delay = (
                interval if deadline is None else min(interval, deadline - monotonic())
            )
            if delay <= 0:
                raise TimeoutError(f"timed out waiting for {identity}")
            sleep(delay)

    def fetch(
        self, identity: str, output: str, destination: str, *, overwrite: bool = False
    ) -> None:
        from provium_pipeline.store import local_path

        dest = local_path(destination)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._http.stream(
            "GET",
            f"/v1/runs/{quote(identity, safe='')}/outputs/{quote(output, safe='')}",
        ) as response:
            self._check(response)
            with TemporaryDirectory(dir=dest.parent) as scratch:
                temporary = Path(scratch) / "download"
                with temporary.open("wb") as stream:
                    for chunk in response.iter_bytes():
                        stream.write(chunk)
                if overwrite:
                    os.replace(temporary, dest)
                else:
                    try:
                        os.link(temporary, dest)
                    except FileExistsError:
                        if not filecmp.cmp(temporary, dest, shallow=False):
                            raise

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
