"""Controller, worker, and provider log commands."""

import argparse
import os
from typing import Any

from provium_cloud.cli.arguments import (
    configure_connection,
    configure_deployment,
    connect,
    deployment,
)
from provium_cloud.cli.commands.base import CloudAction


class ControllerCommand(CloudAction):
    name = "controller"
    help = "Serve the REST API and schedule work for a deployment"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        configure_deployment(parser)
        parser.add_argument("--host", default="127.0.0.1")
        parser.add_argument("--port", type=int, default=8765)
        parser.add_argument("--interval", type=float, default=2)

    def action(self, arguments: argparse.Namespace) -> None:
        import uvicorn

        from provium_cloud.server import create_app

        token = os.getenv("PROVIUM_CLOUD_TOKEN")
        if arguments.host not in ("localhost", "127.0.0.1") and not token:
            raise ValueError("set PROVIUM_CLOUD_TOKEN to listen beyond localhost")
        app = create_app(
            deployment(arguments), interval=arguments.interval, token=token
        )
        uvicorn.run(app, host=arguments.host, port=arguments.port, proxy_headers=False)


class WorkerCommand(CloudAction):
    name = "worker"
    help = "Execute an admitted computation inside a configured Batch job"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        configure_deployment(parser, worker=True)
        parser.add_argument("--computation", required=True)
        parser.add_argument("--generation", required=True, type=int)
        parser.add_argument("--attempt", required=True)

    def action(self, arguments: argparse.Namespace) -> dict[str, bool]:
        from provium_cloud.execution.worker import execute_job

        return {
            "executed": execute_job(
                deployment(arguments),
                arguments.computation,
                arguments.generation,
                arguments.attempt,
                job_id=os.environ.get("AWS_BATCH_JOB_ID"),
            )
        }


class LogsCommand(CloudAction):
    name = "logs"
    help = "Read a page of job logs from the configured executor"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        configure_connection(parser)
        parser.add_argument("job_id")
        parser.add_argument("--cursor")
        parser.add_argument("--limit", type=int, default=100)

    def action(self, arguments: argparse.Namespace) -> dict[str, Any]:
        with connect(arguments) as client:
            return client.logs(
                arguments.job_id, cursor=arguments.cursor, limit=arguments.limit
            )
