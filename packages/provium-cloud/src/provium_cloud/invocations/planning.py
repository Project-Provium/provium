"""Adapt unnamed requests to the existing Provium pipeline planner."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from provium.procedure.config import ConfigurationSnapshot
from provium.procedure.discovery import discover_procedure_catalogs
from provium.provenance import ProcedureRecord
from provium_pipeline.models import refs
from provium_pipeline.planning import Plan, build_plan, select_targets

from provium_cloud.deployment import CloudDeployment, SchedulingOptions
from provium_cloud.invocations.models import (
    ArtifactBinding,
    ArtifactSource,
    InvocationPlan,
    PipelineGraph,
    TaskPlan,
)


def _artifact_bindings(
    plan: Plan, sources: Mapping[str, ArtifactSource]
) -> dict[str, ArtifactBinding]:
    types = {
        f"$nodes.{node}.{port}": kind
        for node, ports in plan.output_types.items()
        for port, kind in ports.items()
    }
    by_port: dict[str, list[str]] = {}
    for ref in types:
        by_port.setdefault(ref.rsplit(".", 1)[1], []).append(ref)
    types.update(
        (f"$inputs.{name}", kind)
        for name, kind in plan.input_types.items()
        if isinstance(kind, str)
    )
    bindings: dict[str, ArtifactBinding] = {}
    for key, source in sources.items():
        ref = plan.configuration.targets.get(key)
        if ref is None:
            ports = by_port.get(key, [])
            if len(ports) > 1:
                raise ValueError(
                    f"ambiguous artifact binding {key!r}; use nodes.NODE.PORT"
                )
            ref = ports[0] if ports else "$" + key.removeprefix("$")
        if ref not in types:
            raise ValueError(f"unknown artifact binding: {key}")
        if ref in bindings:
            raise ValueError(f"duplicate artifact binding: {ref}")
        bindings[ref] = ArtifactBinding.model_validate(
            {
                "source": str(source) if isinstance(source, Path) else source,
                "artifact_type": types[ref],
            }
        )
    return bindings


def prepare_pipeline(
    graph: PipelineGraph | Mapping[str, Any] | str | Path,
    deployment: CloudDeployment,
    *,
    targets: Sequence[str] | None = None,
    artifact_bindings: Mapping[str, ArtifactSource] | None = None,
    force: bool | Sequence[str] = False,
    overrides: SchedulingOptions | Mapping[str, object] | None = None,
) -> InvocationPlan:
    graph = PipelineGraph.load(graph)
    plan = build_plan(graph.pipeline())
    bindings = _artifact_bindings(plan, artifact_bindings) if artifact_bindings else {}
    plan = select_targets(plan, list(graph.targets if targets is None else targets))
    order = plan.order
    inputs = plan.configuration.inputs
    if bindings:
        # Traverse in reverse topological order so all consumers have contributed
        # their requirements before deciding whether a producer is needed.
        needed = set(plan.configuration.outputs.values())
        nodes: set[str] = set()
        for name in reversed(order):
            outputs = (f"$nodes.{name}.{port}" for port in plan.output_types[name])
            if any(ref in needed and ref not in bindings for ref in outputs):
                nodes.add(name)
                node = plan.configuration.nodes[name]
                for value in (*node.inputs.values(), *node.setup_inputs.values()):
                    needed.update(refs(value))
        order = [name for name in order if name in nodes]
        ordinary = needed - bindings.keys()
        inputs = {
            name: kind for name, kind in inputs.items() if f"$inputs.{name}" in ordinary
        }
        bindings = {ref: binding for ref, binding in bindings.items() if ref in needed}
    selectors = list(force) if not isinstance(force, bool) else []
    available = {
        selector
        for name, node in plan.configuration.nodes.items()
        for selector in (
            f"nodes.{name}",
            f"procedures.{node.procedure}",
            *(f"tags.{tag}" for tag in node.tags),
        )
    }
    if set(selectors) - available:
        raise ValueError("unknown or unmatched force selector")
    tasks: dict[str, TaskPlan] = {}
    for name in order:
        node = plan.configuration.nodes[name]
        contract = plan.procedures[name].resolve_contract()
        task_inputs = {
            "inputs": dict(node.inputs),
            "setup_inputs": dict(node.setup_inputs),
        }
        value_types: dict[str, str] = {}
        for scope in task_inputs:
            for field in getattr(contract.metadata, scope):
                task_inputs[scope].setdefault(field.name, None)
                if field.value_type is not None:
                    value_types[f"{scope}.{field.name}"] = field.value_type
        task_selectors = {
            f"nodes.{name}",
            f"procedures.{node.procedure}",
            *(f"tags.{tag}" for tag in node.tags),
        }
        tasks[name] = TaskPlan(
            procedure=node.procedure,
            record=plan.records[name].to_dict(),
            configuration=plan.configurations[name],
            inputs=cast(dict[str, str | None], task_inputs["inputs"]),
            setup_inputs=cast(dict[str, str | None], task_inputs["setup_inputs"]),
            value_types=value_types,
            output_types=plan.output_types[name],
            settings=deployment.resolve(
                procedure=node.procedure, node=name, tags=node.tags, overrides=overrides
            ),
            force=force is True or bool(task_selectors.intersection(selectors)),
        )
    return InvocationPlan(
        graph=PipelineGraph(
            inputs=inputs,
            nodes={name: plan.configuration.nodes[name] for name in order},
            targets=plan.configuration.outputs,
        ),
        tasks=tasks,
        targets=plan.configuration.outputs,
        artifact_bindings=bindings,
        pruned_inputs=sorted(graph.inputs.keys() - inputs.keys())
        if artifact_bindings
        else [],
    )


def prepare_procedure(
    procedure: str,
    deployment: CloudDeployment,
    *,
    configuration: Mapping[str, Any] | None = None,
    tags: Sequence[str] = (),
    force: bool = False,
    overrides: SchedulingOptions | Mapping[str, object] | None = None,
) -> InvocationPlan:
    definition = discover_procedure_catalogs().resolve(procedure)
    contract = definition.resolve_contract()
    inputs: dict[str, Any] = {}
    bindings: dict[str, dict[str, str]] = {"inputs": {}, "setup_inputs": {}}
    for scope in bindings:
        for field in getattr(contract.metadata, scope):
            name = field.name if scope == "inputs" else f"setup_{field.name}"
            if name in inputs:
                raise ValueError(f"conflicting standalone input name: {name}")
            inputs[name] = (
                {"value_type": field.value_type}
                if field.value_type
                else field.artifact_identifier
            )
            bindings[scope][field.name] = f"$inputs.{name}"
    graph = PipelineGraph.model_validate(
        {
            "inputs": inputs,
            "nodes": {
                "procedure": {
                    "procedure": procedure,
                    "configuration": dict(configuration or {}),
                    "tags": list(tags),
                    **bindings,
                }
            },
            "targets": {
                field.name: f"$nodes.procedure.{field.name}"
                for field in contract.metadata.outputs
            },
        }
    )
    for field in (
        *contract.metadata.inputs,
        *contract.metadata.setup_inputs,
        *contract.metadata.outputs,
    ):
        if field.repeated or field.maximum != 1:
            raise ValueError(
                "cloud procedures currently support only single-value fields"
            )
    record, resolved_configuration = resolve_record(
        definition, dict(configuration or {})
    )
    task = TaskPlan(
        procedure=procedure,
        record=record.to_dict(),
        configuration=resolved_configuration,
        inputs=dict(bindings["inputs"]),
        setup_inputs=dict(bindings["setup_inputs"]),
        value_types={
            f"{scope}.{field.name}": field.value_type
            for scope in bindings
            for field in getattr(contract.metadata, scope)
            if field.value_type is not None
        },
        output_types={
            field.name: cast(str, field.artifact_identifier)
            for field in contract.metadata.outputs
        },
        settings=deployment.resolve(
            procedure=procedure, node="procedure", tags=tags, overrides=overrides
        ),
        force=force,
    )
    return InvocationPlan(graph=graph, tasks={"procedure": task}, targets=graph.targets)


def resolve_record(
    definition: Any, configuration: Mapping[str, Any]
) -> tuple[ProcedureRecord, dict[str, Any]]:
    contract = definition.resolve_contract()
    if contract.configuration is None:
        if configuration:
            raise ValueError("procedure has no configuration")
        return ProcedureRecord(definition.identifier, contract.metadata.digest), {}
    config = contract.configuration.model_validate(configuration)
    snapshot = ConfigurationSnapshot.from_configuration(config)
    return ProcedureRecord(
        definition.identifier, contract.metadata.digest, snapshot.value, "pydantic-v2"
    ), config.model_dump(mode="json")
