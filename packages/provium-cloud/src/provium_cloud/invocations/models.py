"""Serializable plans, independent of scheduling providers and run identity."""

from pathlib import Path
from typing import Annotated, Any, Literal

import provium_pipeline
from provium_pipeline.models import Node, PipelineConfiguration
from pydantic import BaseModel, ConfigDict, Field

from provium_cloud.deployment.config import ResolvedJobSettings


class PipelineGraph(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["PipelineConfiguration"] = "PipelineConfiguration"
    inputs: dict[str, str | dict[str, str]]
    nodes: dict[str, Node]
    targets: dict[str, str]

    @classmethod
    def load(cls, graph: Any) -> "PipelineGraph":
        if isinstance(graph, (str, Path)):
            import yaml
            from provium_pipeline.documents import UniqueLoader

            with Path(graph).open(encoding="utf-8") as stream:
                graph = yaml.load(stream, Loader=UniqueLoader)
        return cls.model_validate(graph)

    def pipeline(self) -> PipelineConfiguration:
        # The legacy planner requires a name; it never enters cloud identity or state.
        return PipelineConfiguration.model_validate(
            {**self.model_dump(), "name": "cloud"}
        )


class TaskPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    procedure: str
    record: dict[str, Any]
    configuration: dict[str, Any]
    inputs: dict[str, str | None]
    setup_inputs: dict[str, str | None]
    value_types: dict[str, str] = Field(default_factory=dict)
    output_types: dict[str, str]
    settings: ResolvedJobSettings
    force: bool = False


type ArtifactSource = str | Path | dict[str, Any] | provium_pipeline.Artifact


class PinnedArtifact(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    location: str = Field(min_length=1)
    identity: str = Field(min_length=1)
    fingerprint: dict[str, str]


class ArtifactBinding(BaseModel):
    artifact_type: str
    source: Annotated[str, Field(min_length=1)] | PinnedArtifact


class InvocationPlan(BaseModel):
    graph: PipelineGraph
    tasks: dict[str, TaskPlan]
    targets: dict[str, str]
    artifact_bindings: dict[str, ArtifactBinding] = Field(default_factory=dict)
    pruned_inputs: list[str] = Field(default_factory=list)
