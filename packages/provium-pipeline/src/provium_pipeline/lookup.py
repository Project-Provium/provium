"""Resolve cached output references using manifests, without executing procedures."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from provium.semantic import computation_key, output_key

from provium_pipeline.coordination import ResultReader as ResultReader
from provium_pipeline.overrides import bind_overrides
from provium_pipeline.planning import Plan, select_targets
from provium_pipeline.store import Artifact, ArtifactStore
from provium_pipeline.values import encode_value


def split_selector(selector: str) -> tuple[str, str]:
    for marker in (".nodes.", ".outputs."):
        if marker in selector:
            pipeline, reference = selector.rsplit(marker, 1)
            parts = reference.split(".")
            if (
                pipeline
                and all(parts)
                and len(parts) == (2 if marker == ".nodes." else 1)
            ):
                return pipeline, marker[1:] + reference
    raise ValueError("expected pipeline.nodes.node.output or pipeline.outputs.output")


def select_lookup(plan: Plan, selector: str) -> Plan:
    pipeline, target = split_selector(selector)
    if pipeline != plan.configuration.name:
        raise ValueError(f"selector pipeline does not match {plan.configuration.name}")
    if target.startswith("outputs."):
        target = target.removeprefix("outputs.")
        if target not in plan.configuration.outputs:
            raise ValueError(f"unknown pipeline output: {target}")
    try:
        return select_targets(plan, [target])
    except ValueError as error:
        raise ValueError(f"unknown output reference: {target}") from error


def lookup_artifact(
    plan: Plan,
    store: ArtifactStore,
    inputs: dict[str, Any],
    selector: str,
    *,
    backend: ResultReader | None = None,
    overrides: Mapping[str, str | Path | Artifact] | None = None,
) -> Artifact:
    if overrides:
        plan = bind_overrides(plan, store, overrides, backend=backend)
    selected = select_lookup(plan, selector)
    required = selected.input_types if plan.overrides else plan.input_types
    if required.keys() - inputs.keys() or inputs.keys() - plan.input_types.keys():
        raise ValueError("input names do not match pipeline")
    if plan.overrides:
        inputs = {name: inputs[name] for name in selected.input_types}
        plan = selected
    value_inputs = {
        f"$inputs.{name}": encode_value(declaration, inputs[name])
        for name, declaration in plan.input_types.items()
        if isinstance(declaration, dict)
    }
    artifacts = {
        name: item
        for name, item in inputs.items()
        if isinstance(plan.input_types[name], str)
    }
    values = store.restore(
        artifacts,
        {name: item["fingerprint"]["provenance"] for name, item in artifacts.items()},
    )
    for name, artifact in values.items():
        if artifact.fingerprint["type"] != plan.input_types[name]:
            raise ValueError(f"incompatible pipeline input: {name}")
    values = {f"$inputs.{name}": artifact for name, artifact in values.items()}
    values.update(selected.overrides)
    for name in selected.order:
        node = plan.configuration.nodes[name]
        contract = plan.procedures[name].resolve_contract()

        def bind(scope: str) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for field in getattr(contract.metadata, scope):
                value = getattr(node, scope).get(
                    field.name, [] if field.repeated else None
                )
                if field.value_type is not None:
                    payload = (
                        value_inputs[value]
                        if value is not None
                        else {"value_input": {"type": field.value_type, "value": None}}
                    )
                    if payload["value_input"]["value"] is None and not field.optional:
                        raise ValueError(
                            f"{name}.{field.name}: required value is absent"
                        )
                    result[field.name] = payload
                    continue
                result[field.name] = (
                    None
                    if value is None
                    else [values[item].fingerprint for item in cast(list[str], value)]
                    if isinstance(value, list)
                    else values[value].fingerprint
                )
            return result

        key = computation_key(plan.records[name], bind("inputs"), bind("setup_inputs"))
        manifest = (
            backend.result(store.namespace, key) if backend else store.manifest(key)
        )
        if manifest is None:
            raise ValueError(f"no cached result for node {name!r} (computation {key})")
        expected = {
            output: output_key(key, output, kind)
            for output, kind in plan.output_types[name].items()
        }
        restored = store.restore(manifest, expected)
        for output_name, artifact in restored.items():
            if artifact.fingerprint["type"] != plan.output_types[name][output_name]:
                raise ValueError(f"incompatible cached output: {name}.{output_name}")
            values.setdefault(f"$nodes.{name}.{output_name}", artifact)
    return values[next(iter(selected.configuration.outputs.values()))]
