"""REST controller for a single configured deployment."""

# FastAPI registers the nested route handlers through decorators.
# pyright: reportUnusedFunction=false
from __future__ import annotations

import math
import re
import secrets
import shutil
import tempfile
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from functools import cache
from threading import Event, Thread
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from provium_pipeline.store import local_path
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware

from provium_cloud.deployment import CloudDeployment
from provium_cloud.execution.controller import Controller
from provium_cloud.invocations.models import InvocationPlan, PinnedArtifact
from provium_cloud.invocations.request import Invocation
from provium_cloud.runtime import CloudRuntime
from provium_cloud.state.models import Computation, Run, RunHistory, RunInfo
from provium_cloud.state.runs import RunIDConflict


def _admit(
    runtime: CloudRuntime, submission: Invocation, files: dict[str, UploadFile]
) -> Run:
    plan = submission.plan(runtime.deployment)
    inputs = dict(submission.inputs)
    with tempfile.TemporaryDirectory(prefix="provium-submit-") as scratch:

        @cache
        def source(value: str, *, binding: bool = False, pinned: bool = False) -> str:
            if pinned and value.startswith("file://"):
                namespace = runtime.artifacts.namespace + "/"
                if (
                    value.startswith(namespace)
                    and re.fullmatch(
                        r"artifacts/[0-9a-f]{64}/[0-9a-f]{32}/[0-9a-f]{64}\.pa",
                        value.removeprefix(namespace),
                    )
                    and local_path(value).as_uri() == value
                ):
                    return value
            if value.startswith("s3://") or binding and value.startswith("cache:"):
                return value
            if not value.startswith("upload:") or value not in files:
                raise ValueError("local artifacts must be supplied as upload parts")
            with tempfile.NamedTemporaryFile(
                dir=scratch, suffix=".pa", delete=False
            ) as out:
                shutil.copyfileobj(files[value].file, out)
                files[value].file.seek(0)
                return out.name

        for name, kind in plan.graph.inputs.items():
            if isinstance(kind, str) and inputs.get(name) is not None:
                if not isinstance(inputs[name], str):
                    raise ValueError(f"invalid artifact source for {name}")
                inputs[name] = source(inputs[name])
        for binding in plan.artifact_bindings.values():
            if isinstance(binding.source, PinnedArtifact):
                binding.source = binding.source.model_copy(
                    update={"location": source(binding.source.location, pinned=True)}
                )
            else:
                binding.source = source(binding.source, binding=True)
        return runtime.enqueue(
            plan, inputs, request_id=submission.request_id, run_id=submission.run_id
        )


def create_app(
    deployment: CloudDeployment, *, interval: float = 2, token: str | None = None
) -> FastAPI:
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("controller interval must be finite and positive")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        with CloudRuntime(deployment) as runtime:
            app.state.runtime = runtime
            controller = Controller(runtime)
            if deployment.provider == "local":
                controller.provider(deployment)
            app.state.controller = controller
            stop = Event()
            thread = Thread(
                target=controller.serve,
                kwargs={"interval": interval, "stop": stop},
            )
            thread.start()
            try:
                yield
            finally:
                stop.set()
                thread.join()

    app = FastAPI(title="Provium Cloud", lifespan=lifespan)
    if not token:
        app.add_middleware(
            TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]
        )

    @app.middleware("http")
    async def authorize(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if token and not secrets.compare_digest(
            request.headers.get("authorization", "").encode(),
            f"Bearer {token}".encode(),
        ):
            return JSONResponse(
                {"detail": "controller token required"}, status_code=401
            )
        if not token and "origin" in request.headers:
            return JSONResponse(
                {"detail": "browser requests require authentication"}, status_code=403
            )
        return await call_next(request)

    def runtime(request: Request) -> CloudRuntime:
        return request.app.state.runtime

    def transfers(request: Request) -> Iterator[CloudRuntime]:
        # Downloads live until this request finishes streaming its response.
        with CloudRuntime(deployment, state=runtime(request).state) as service:
            yield service

    @app.exception_handler(RunIDConflict)
    async def conflict(request: Request, error: RunIDConflict) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request: Request, error: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.exception_handler(LookupError)
    @app.exception_handler(FileNotFoundError)
    async def missing(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.get("/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "provider": deployment.provider}

    @app.post("/v1/plans")
    def plan(submission: Invocation) -> InvocationPlan:
        return submission.plan(deployment)

    @app.post(
        "/v1/runs",
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Invocation"}
                    },
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["invocation"],
                            "properties": {
                                "invocation": {
                                    "type": "string",
                                }
                            },
                            "additionalProperties": {
                                "type": "string",
                                "format": "binary",
                            },
                        }
                    },
                },
            }
        },
    )
    async def enqueue(
        request: Request, service: CloudRuntime = Depends(transfers)
    ) -> RunInfo:
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            async with request.form() as form:
                manifest = form.get("invocation")
                if not isinstance(manifest, str):
                    raise HTTPException(
                        422, "multipart submissions require an invocation JSON field"
                    )
                submission = Invocation.model_validate_json(manifest)
                files = {k: v for k, v in form.items() if isinstance(v, UploadFile)}
                return await run_in_threadpool(_admit, service, submission, files)
        submission = Invocation.model_validate_json(await request.body())
        return await run_in_threadpool(_admit, service, submission, {})

    @app.get("/v1/runs")
    def runs(
        service: CloudRuntime = Depends(runtime),
        status: Annotated[list[str] | None, Query()] = None,
        input_set_id: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> RunHistory:
        page = service.list_runs(
            statuses=status, input_set_id=input_set_id, cursor=cursor, limit=limit
        )
        return RunHistory(items=list(page.items), next_cursor=page.next_cursor)

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: str, service: CloudRuntime = Depends(runtime)) -> RunInfo:
        return service.get_run(run_id)

    @app.post("/v1/runs/{run_id}/cancel")
    def cancel(run_id: str, service: CloudRuntime = Depends(runtime)) -> RunInfo:
        return service.cancel(run_id)

    @app.post("/v1/runs/{run_id}/retry")
    def retry(run_id: str, service: CloudRuntime = Depends(runtime)) -> RunInfo:
        return service.retry(run_id)

    @app.get(
        "/v1/runs/{run_id}/tasks/{node}/attempts",
        response_model_exclude={
            "generations": {"__all__": {"payload": {"deployment"}}}
        },
    )
    def attempts(
        run_id: str, node: str, service: CloudRuntime = Depends(runtime)
    ) -> Computation | None:
        return service.attempts(run_id, node)

    @app.get("/v1/computations/{key}/outputs")
    def lookup(
        key: str, service: CloudRuntime = Depends(runtime)
    ) -> dict[str, Any] | None:
        return service.lookup(key)

    @app.get("/v1/runs/{run_id}/outputs/{output}")
    def fetch(
        run_id: str, output: str, service: CloudRuntime = Depends(transfers)
    ) -> FileResponse:
        reference = service.get_run(run_id).outputs.get(output)
        if reference is None:
            raise HTTPException(404, "output is unavailable")
        return FileResponse(
            service.artifacts.materialize(reference),
            media_type="application/octet-stream",
        )

    @app.get("/v1/jobs/{job_id}/logs")
    def logs(
        request: Request, job_id: str, cursor: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        controller: Controller = request.app.state.controller
        return controller.provider(deployment).logs(job_id, cursor=cursor, limit=limit)

    return app
