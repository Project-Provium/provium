"""Exercise state upgrades through the same entry point as controllers and workers."""

import sqlite3
from contextlib import closing, contextmanager

import pytest

from provium_cloud.deployment import BackendConfiguration
from provium_cloud.state import open_state
from provium_cloud.state.backends import migrations


@pytest.fixture(
    params=["sqlite", pytest.param("postgres", marks=pytest.mark.integration)]
)
def database(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        path = tmp_path / "state.sqlite"

        @contextmanager
        def connect():
            with closing(sqlite3.connect(path)) as db, db:
                yield db

        yield (
            BackendConfiguration(backend="sqlite", options={"path": str(path)}),
            connect,
        )
    else:
        import psycopg
        from testcontainers.community.postgres import PostgresContainer

        with PostgresContainer("postgres:17-alpine", driver=None) as postgres:
            dsn = postgres.get_connection_url()
            monkeypatch.setenv("TEST_CLOUD_MIGRATIONS", dsn)
            config = BackendConfiguration(
                backend="postgres", options={"connection_env": "TEST_CLOUD_MIGRATIONS"}
            )
            yield config, lambda: psycopg.connect(dsn)


def test_adopts_unversioned_database_and_preserves_records(database):
    config, connect = database
    # Snapshot of the schema shipped before migrations existed.
    with connect() as db:
        db.execute(
            "CREATE TABLE provium_cloud_state (namespace TEXT NOT NULL, "
            "kind TEXT NOT NULL, identity TEXT NOT NULL, status TEXT NOT NULL, "
            "input_set TEXT NOT NULL, data TEXT NOT NULL, "
            "PRIMARY KEY (namespace, kind, identity))"
        )
        db.execute(
            """INSERT INTO provium_cloud_state VALUES
            ('original','request','submission','','','["run_1","digest"]')"""
        )

    open_state(config, namespace="other")
    state = open_state(config, namespace="original")
    with state.transaction() as tx:
        assert tx.request("submission") == ("run_1", "digest")
    with connect() as db:
        assert db.execute(
            "SELECT version FROM provium_cloud_migrations ORDER BY version"
        ).fetchall() == [(v,) for v in range(1, len(migrations.MIGRATIONS) + 1)]


def test_ordered_python_migrations_run_once_across_namespaces(database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    config, connect = database

    def create_names(db, backend):
        assert backend == config.backend
        db.execute("CREATE TABLE names (name TEXT NOT NULL)")
        db.execute("INSERT INTO names VALUES ('example')")

    def normalize_names(db, backend):
        (name,) = db.execute("SELECT name FROM names").fetchone()
        placeholder = "?" if backend == "sqlite" else "%s"
        db.execute(f"UPDATE names SET name = {placeholder}", (name.title(),))

    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (*migrations.MIGRATIONS, create_names, normalize_names),
    )
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda n: open_state(config, namespace=str(n)), range(4)))
    with connect() as db:
        assert db.execute(
            "SELECT version FROM provium_cloud_migrations ORDER BY version"
        ).fetchall() == [(v,) for v in range(1, len(migrations.MIGRATIONS) + 1)]
        assert db.execute("SELECT name FROM names").fetchall() == [("Example",)]


def test_failed_upgrade_rolls_back_data_schema_and_versions(database, monkeypatch):
    config, connect = database
    state = open_state(config, namespace="original")
    with state.transaction() as tx:
        tx.save_request("submission", "run_1", "before")
    released = migrations.MIGRATIONS

    def add_table(db, backend):
        db.execute("CREATE TABLE migration_test (n INTEGER)")

    def update_data(db, backend):
        db.execute(
            """UPDATE provium_cloud_state SET data = '["run_1","after"]'
            WHERE kind = 'request' AND identity = 'submission'"""
        )

    def broken(db, backend):
        update_data(db, backend)
        raise ValueError("invalid legacy record")

    monkeypatch.setattr(migrations, "MIGRATIONS", (*released, add_table, broken))
    with pytest.raises(ValueError, match="invalid legacy record"):
        open_state(config, namespace="original")
    with connect() as db:
        assert db.execute(
            "SELECT MAX(version) FROM provium_cloud_migrations"
        ).fetchone() == (len(released),)
    with state.transaction() as tx:
        assert tx.request("submission") == ("run_1", "before")

    monkeypatch.setattr(migrations, "MIGRATIONS", (*released, add_table, update_data))
    upgraded = open_state(config, namespace="original")
    with upgraded.transaction() as tx:
        assert tx.request("submission") == ("run_1", "after")


@pytest.mark.parametrize(
    "history", [[2], list(range(1, len(migrations.MIGRATIONS) + 2))]
)
def test_rejects_missing_or_unknown_versions(tmp_path, history):
    config = BackendConfiguration(
        backend="sqlite", options={"path": str(tmp_path / "state")}
    )
    with closing(sqlite3.connect(config.options["path"])) as db, db:
        db.execute(
            "CREATE TABLE provium_cloud_migrations (version INTEGER PRIMARY KEY)"
        )
        db.executemany(
            "INSERT INTO provium_cloud_migrations VALUES (?)", [(v,) for v in history]
        )
    with pytest.raises(ValueError, match="migration history"):
        open_state(config, namespace="original")
