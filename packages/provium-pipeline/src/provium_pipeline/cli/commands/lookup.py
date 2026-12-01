"""Locate an intermediate or final cached artifact."""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING, Any

from provium.cli.command import Command

from provium_pipeline.cli.arguments import (
    apply_configuration,
    assignments,
    configure_overrides,
    configure_storage,
)

if TYPE_CHECKING:
    from provium_pipeline.lookup import ResultReader
    from provium_pipeline.planning import Plan
    from provium_pipeline.store import ArtifactStore


class LookupCommand(Command):
    name = "lookup"
    group = "pipeline"
    help = "Locate a cached artifact by pipeline output reference and input set"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        self.configure_storage(parser)
        parser.add_argument(
            "reference", help="pipeline.nodes.node.output or pipeline.outputs.output"
        )
        parser.add_argument("-f", "--file", action="append", default=[])
        parser.add_argument("--definition")
        self.configure_inputs(parser)

    def configure_storage(self, parser: argparse.ArgumentParser) -> None:
        configure_storage(parser)

    def prepare(
        self, arguments: argparse.Namespace
    ) -> tuple[Plan, ResultReader | None]:
        from provium_pipeline.preparation import prepare_pipeline

        apply_configuration(arguments)
        if not arguments.file:
            raise ValueError("provide -f for a local pipeline")
        prepared = prepare_pipeline(
            files=arguments.file,
            scratch_directory=arguments.scratch_directory,
            definition_reference=arguments.definition,
        )
        return prepared.plan, None

    def configure_inputs(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--input", action="append", default=[], metavar="NAME=FILE")
        configure_overrides(parser)

    def resolve_inputs(
        self,
        arguments: argparse.Namespace,
        store: ArtifactStore,
        plan: Plan | None = None,
    ) -> dict[str, Any]:
        from provium_pipeline.input_sets import inspect_inputs

        inputs = assignments(arguments.input)
        if plan and plan.overrides:
            from provium_pipeline.lookup import select_lookup

            selected = select_lookup(plan, arguments.reference)
            if inputs.keys() - plan.input_types.keys():
                raise ValueError("input names do not match pipeline")
            inputs = {k: v for k, v in inputs.items() if k in selected.input_types}
        return (
            inspect_inputs(store, inputs, plan.input_types if plan else None)
            if inputs
            else {}
        )

    def execute(self, arguments: argparse.Namespace) -> int:
        try:
            from provium_pipeline.input_sets import input_set_hash
            from provium_pipeline.lookup import lookup_artifact
            from provium_pipeline.overrides import bind_overrides
            from provium_pipeline.store import ArtifactStore

            plan, backend = self.prepare(arguments)
            with ArtifactStore(
                arguments.store, scratch=arguments.scratch_directory
            ) as store:
                if supplied := getattr(arguments, "override", []):
                    plan = bind_overrides(
                        plan, store, assignments(supplied), backend=backend
                    )
                inputs = self.resolve_inputs(arguments, store, plan)
                artifact = lookup_artifact(
                    plan, store, inputs, arguments.reference, backend=backend
                )
            if arguments.json:
                print(
                    json.dumps(
                        {
                            "input_set_hash": input_set_hash(inputs)
                            if inputs
                            else None,
                            "reference": arguments.reference,
                            "artifact": {
                                "location": artifact.location,
                                **artifact.fingerprint,
                            },
                        }
                    )
                )
            else:
                print(artifact.location)
        except Exception as error:
            print(f"provium {self.group} lookup: {error}", file=sys.stderr)
            return 2
        return 0
