"""Select the job executor for an admitted deployment."""

import os
from hashlib import sha256
from pathlib import Path

from provium_cloud.deployment import CloudDeployment
from provium_cloud.execution.aws.batch import BatchExecutor
from provium_cloud.execution.interface import Executor


def open_executor(deployment: CloudDeployment, namespace: str) -> Executor:
    if deployment.provider == "local":
        from provium_cloud.execution.local import LocalExecutor

        root = Path(
            os.getenv("PROVIUM_CLOUD_LOCAL_DIR", "~/.local/state/provium-cloud/jobs")
        ).expanduser()
        directory = root / sha256(namespace.encode()).hexdigest()
        return LocalExecutor(
            directory, workers=int(os.getenv("PROVIUM_CLOUD_LOCAL_WORKERS", "1"))
        )
    assert deployment.region is not None
    return BatchExecutor(deployment.region)
