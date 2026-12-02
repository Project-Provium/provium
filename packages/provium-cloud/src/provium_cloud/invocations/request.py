"""Wire representation of an invocation, planned against the daemon deployment."""

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from provium_cloud.deployment import CloudDeployment, SchedulingOptions
from provium_cloud.invocations.models import (
    InvocationPlan,
    PinnedArtifact,
    PipelineGraph,
)
from provium_cloud.invocations.planning import prepare_pipeline, prepare_procedure


class Invocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    graph: PipelineGraph | None = None
    procedure: str | None = None
    targets: list[str] | None = None
    artifact_bindings: dict[str, str | PinnedArtifact] = Field(default_factory=dict)
    configuration: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    overrides: SchedulingOptions | None = None
    force: bool | list[str] = False
    inputs: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None
    run_id: UUID | None = None

    def plan(self, deployment: CloudDeployment) -> InvocationPlan:
        if (self.graph is None) == (self.procedure is None):
            raise ValueError("select exactly one graph or procedure")
        if self.graph is not None:
            if self.configuration or self.tags:
                raise ValueError("parameters and tags require a standalone procedure")
            return prepare_pipeline(
                self.graph,
                deployment,
                targets=self.targets,
                force=self.force,
                overrides=self.overrides,
                artifact_bindings={
                    key: src if isinstance(src, str) else src.model_dump()
                    for key, src in self.artifact_bindings.items()
                },
            )
        assert self.procedure is not None
        if (
            self.targets is not None
            or self.artifact_bindings
            or isinstance(self.force, list)
        ):
            raise ValueError(
                "targets, force selectors and artifact bindings require a pipeline"
            )
        return prepare_procedure(
            self.procedure,
            deployment,
            configuration=self.configuration,
            tags=self.tags,
            force=self.force,
            overrides=self.overrides,
        )
