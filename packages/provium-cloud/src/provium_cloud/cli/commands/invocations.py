"""Plan and enqueue unnamed pipeline or standalone procedure invocations."""

import argparse

from provium_cloud.cli.arguments import (
    configure_invocation,
    connect,
    invocation,
)
from provium_cloud.cli.commands.base import CloudAction
from provium_cloud.invocations.models import InvocationPlan
from provium_cloud.state.models import RunInfo


class PlanCommand(CloudAction):
    name = "plan"
    help = "Validate and resolve a graph and scheduling routes without submitting work"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        configure_invocation(parser)

    def action(self, arguments: argparse.Namespace) -> InvocationPlan:
        with connect(arguments) as client:
            return client.plan(invocation(arguments))


class EnqueueCommand(CloudAction):
    name = "enqueue"
    help = "Durably enqueue a procedure or pipeline input set"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        configure_invocation(parser)
        parser.add_argument(
            "--run-id", metavar="UUID", help="Use this UUID as the run ID"
        )
        parser.add_argument("--request-id", help="Idempotency key for this submission")

    def action(self, arguments: argparse.Namespace) -> RunInfo:
        with connect(arguments) as client:
            return client.submit(invocation(arguments))
