"""Resolve per-run artifact bindings independently of producer manifests."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from provium.semantic import output_key

from provium_pipeline.coordination import ResultReader
from provium_pipeline.planning import Plan
from provium_pipeline.store import Artifact, ArtifactCache


def _resolve_artifact(
    store: ArtifactCache,
    value: str | Path | Artifact,
    expected_type: str,
    verify: bool,
    backend: ResultReader | None,
) -> Artifact:
    load = store.verify if verify else store.restore
    if isinstance(value, Artifact):
        # References can outlive the scratch directory that supplied their path.
        record = {
            "location": value.location,
            "identity": value.identity,
            "fingerprint": value.fingerprint,
        }
        return load({"source": record}, {"source": value.fingerprint["provenance"]})[
            "source"
        ]
    if isinstance(value, str) and value.startswith("cache:"):
        key, _, port = value[6:].partition("/")
        if not re.fullmatch("[0-9a-f]{64}", key) or not port or "/" in port:
            raise ValueError("expected cache:COMPUTATION_KEY/PORT")
        manifest = (
            backend.result(store.namespace, key) if backend else store.manifest(key)
        )
        if manifest is None or port not in manifest:
            raise ValueError(f"missing cached output: {value}")
        expected = output_key(key, port, expected_type)
        return load({port: manifest[port]}, {port: expected})[port]
    return store.inspect(str(value))


def bind_overrides(
    plan: Plan,
    store: ArtifactCache,
    overrides: Mapping[str, str | Path | Artifact],
    *,
    verify: bool = False,
    backend: ResultReader | None = None,
) -> Plan:
    """Bind run-local artifact sources using the validated graph's output types."""
    types = {
        f"$nodes.{node}.{port}": kind
        for node, fields in plan.output_types.items()
        for port, kind in fields.items()
    }
    ports: dict[str, list[str]] = {}
    for ref in types:
        ports.setdefault(ref.rsplit(".", 1)[1], []).append(ref)
    types.update(
        (f"$inputs.{name}", kind)
        for name, kind in plan.input_types.items()
        if isinstance(kind, str)
    )
    bound = dict(plan.overrides)
    for name, value in overrides.items():
        ref = plan.configuration.targets.get(name)
        if ref is None:
            candidates = ports.get(name, [])
            if len(candidates) > 1:
                raise ValueError(f"ambiguous override {name!r}; use nodes.NODE.PORT")
            ref = candidates[0] if candidates else "$" + name.removeprefix("$")
        if ref not in types:
            raise ValueError(f"unknown artifact override: {name}")
        if ref in bound:
            raise ValueError(f"duplicate override for {ref}")
        artifact = _resolve_artifact(store, value, types[ref], verify, backend)
        if artifact.fingerprint["type"] != types[ref]:
            raise ValueError(f"incompatible override for {ref}; expected {types[ref]}")
        bound[ref] = artifact
    return replace(plan, overrides=bound)
