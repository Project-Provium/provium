"""Forward-only migrations for the built-in SQL state backends."""

from collections.abc import Callable
from typing import Any, Literal

type Backend = Literal["sqlite", "postgres"]


def _initial_schema(db: Any, backend: Backend) -> None:
    # IF NOT EXISTS also adopts databases created before version tracking.
    db.execute(
        """CREATE TABLE IF NOT EXISTS provium_cloud_state (
            namespace TEXT NOT NULL, kind TEXT NOT NULL, identity TEXT NOT NULL,
            status TEXT NOT NULL, input_set TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY (namespace, kind, identity)
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS provium_cloud_state_status
        ON provium_cloud_state (namespace, kind, status, identity)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS provium_cloud_state_inputs
        ON provium_cloud_state (namespace, kind, input_set, identity)"""
    )


# Positions are permanent schema versions, starting at 1. Append new steps.
MIGRATIONS: tuple[Callable[[Any, Backend], None], ...] = (_initial_schema,)


def migrate(db: Any, backend: Backend) -> None:
    """Apply pending steps inside the caller's locked startup transaction."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS provium_cloud_migrations "
        "(version INTEGER PRIMARY KEY)"
    )
    versions = [
        row[0]
        for row in db.execute(
            "SELECT version FROM provium_cloud_migrations ORDER BY version"
        )
    ]
    if len(versions) > len(MIGRATIONS) or versions != list(range(1, len(versions) + 1)):
        raise ValueError(
            f"unsupported Provium Cloud migration history {versions}; "
            f"this installation supports versions 1 through {len(MIGRATIONS)}"
        )
    placeholder = "?" if backend == "sqlite" else "%s"
    for version, step in enumerate(
        MIGRATIONS[len(versions) :], start=len(versions) + 1
    ):
        step(db, backend)
        db.execute(
            f"INSERT INTO provium_cloud_migrations (version) VALUES ({placeholder})",
            (version,),
        )
