"""Backend operations owned by the controller and admitted workers."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Self
from uuid import UUID

from provium.semantic import output_key

from provium_cloud.artifacts import ArtifactBackend, ArtifactReference, open_artifacts
from provium_cloud.deployment import CloudDeployment, SchedulingOptions, load_deployment
from provium_cloud.execution.interface import Executor
from provium_cloud.invocations.inputs import prepare_inputs
from provium_cloud.invocations.models import (
    ArtifactBinding,
    ArtifactSource,
    InvocationPlan,
    PinnedArtifact,
    PipelineGraph,
)
from provium_cloud.invocations.planning import prepare_pipeline, prepare_procedure
from provium_cloud.state import StateBackend, open_state
from provium_cloud.state.coordination import Coordinator
from provium_cloud.state.models import Computation, Generation, Run, RunPage
from provium_cloud.state.runs import RunStore


class CloudRuntime:
    def __init__(
        self,
        deployment: CloudDeployment,
        *,
        artifacts: ArtifactBackend | None = None,
        state: StateBackend | None = None,
        executor: Executor | None = None,
    ) -> None:
        self.deployment = deployment
        self.artifacts = artifacts or open_artifacts(deployment.artifacts)
        self._owns_artifacts = artifacts is None
        try:
            self.state = state or open_state(
                deployment.state, namespace=self.artifacts.namespace
            )
        except BaseException:
            if self._owns_artifacts:
                self.artifacts.close()
            raise
        self.executor = executor
        self.runs = RunStore(self.state)
        self.coordinator = Coordinator(self.state)

    @classmethod
    def from_file(cls, path: str | Path) -> Self:
        return cls(load_deployment(path))

    def _resolve_binding(
        self, name: str, binding: ArtifactBinding
    ) -> ArtifactReference:
        source = binding.source
        if isinstance(source, str) and source.startswith("cache:"):
            match = re.fullmatch(r"cache:([0-9a-f]{64})/([^/]+)", source)
            if match is None:
                raise ValueError("expected cache:COMPUTATION_KEY/PORT")
            key, port = match.groups()
            generation = self._successful_generation(key)
            outputs = generation.outputs if generation else None
            if not outputs or port not in outputs:
                raise ValueError(f"missing cached output: {source}")
            reference = outputs[port]
            self.artifacts.verify(
                {port: reference}, {port: output_key(key, port, binding.artifact_type)}
            )
        else:
            location = source.location if isinstance(source, PinnedArtifact) else source
            reference = self.artifacts.put(location)
            if isinstance(source, PinnedArtifact) and (
                reference["identity"] != source.identity
                or reference["fingerprint"] != source.fingerprint
            ):
                raise ValueError(f"artifact binding changed: {name}")
        if reference["fingerprint"]["type"] != binding.artifact_type:
            raise ValueError(
                f"incompatible artifact binding: {name}, expected "
                f"{binding.artifact_type}"
            )
        return reference

    def enqueue(
        self,
        plan: InvocationPlan,
        inputs: dict[str, Any],
        *,
        request_id: str | None = None,
        run_id: UUID | str | None = None,
    ) -> Run:
        values = prepare_inputs(plan, inputs, self.artifacts)
        bindings = {
            name: self._resolve_binding(name, binding)
            for name, binding in plan.artifact_bindings.items()
        }
        return self.runs.create(
            plan,
            values,
            self.deployment,
            request_id=request_id,
            run_id=run_id,
            artifact_bindings=bindings,
        )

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
    ) -> Run:
        plan = prepare_pipeline(
            graph,
            self.deployment,
            targets=targets,
            force=force,
            overrides=overrides,
            artifact_bindings=artifact_bindings,
        )
        return self.enqueue(plan, inputs, request_id=request_id, run_id=run_id)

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
    ) -> Run:
        plan = prepare_procedure(
            procedure,
            self.deployment,
            configuration=configuration,
            tags=tags,
            force=force,
            overrides=overrides,
        )
        return self.enqueue(plan, inputs, request_id=request_id, run_id=run_id)

    def get_run(self, identity: str) -> Run:
        return self.runs.refresh(identity)

    def list_runs(
        self,
        *,
        statuses: list[str] | None = None,
        input_set_id: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> RunPage:
        page = self.runs.list(
            statuses=statuses, input_set_id=input_set_id, cursor=cursor, limit=limit
        )
        page.items = [self.runs.refresh(run.id) for run in page.items]
        return page

    def cancel(self, identity: str) -> Run:
        run = self.runs.cancel(identity)
        for key in {task.computation for task in run.tasks.values()} - {None}:
            assert key is not None
            self.coordinator.cancel_orphans(key)
        return run

    def retry(self, identity: str) -> Run:
        return self.runs.retry(identity)

    def attempts(self, identity: str, node: str) -> Computation | None:
        task = self.get_run(identity).tasks[node]
        return (
            None if task.computation is None else self.coordinator.get(task.computation)
        )

    def fetch(
        self, identity: str, output: str, destination: str, *, overwrite: bool = False
    ) -> None:
        run = self.get_run(identity)
        if output not in run.outputs:
            raise LookupError(f"output is not available: {output}")
        self.artifacts.fetch(run.outputs[output], destination, overwrite=overwrite)

    def _successful_generation(self, computation: str) -> Generation | None:
        with self.state.transaction() as tx:
            record = tx.get_computation(computation)
        if record is None:
            return None
        return next(
            (g for g in reversed(record.generations) if g.status == "succeeded"), None
        )

    def lookup(self, computation: str) -> dict[str, Any] | None:
        generation = self._successful_generation(computation)
        if generation is None:
            return None
        outputs = generation.outputs or {}
        self.artifacts.verify(outputs, generation.payload["expected"])
        return outputs

    def close(self) -> None:
        if self._owns_artifacts:
            self.artifacts.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
