"""Run and manage work through a configured cloud controller."""

from provium.cli.catalog import CommandCatalog
from provium.cli.group import CommandGroup

from provium_cloud.cli.commands.artifacts import FetchCommand, LookupCommand
from provium_cloud.cli.commands.execution import (
    ControllerCommand,
    LogsCommand,
    WorkerCommand,
)
from provium_cloud.cli.commands.invocations import EnqueueCommand, PlanCommand
from provium_cloud.cli.commands.runs import (
    CancelCommand,
    InspectCommand,
    ListCommand,
    RetryCommand,
    StatusCommand,
    WaitCommand,
)
from provium_cloud.cli.commands.validate import ValidateCommand


class CloudCommand(CommandGroup):
    name = "cloud"
    help = "Manage runs through a Provium Cloud controller"
    catalog = CommandCatalog()


CloudCommand.catalog.register(ValidateCommand)

for command in (
    PlanCommand,
    EnqueueCommand,
    ListCommand,
    StatusCommand,
    InspectCommand,
    CancelCommand,
    RetryCommand,
    WaitCommand,
    LookupCommand,
    FetchCommand,
    LogsCommand,
    ControllerCommand,
    WorkerCommand,
):
    CloudCommand.catalog.register(command)
