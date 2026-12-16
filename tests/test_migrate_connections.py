"""Migration rollback snapshots close their private SQLite handles on every path."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine

import spm_api.cli as cli
from spm_api.config import Settings
from tests.test_master_migration import old_database


class TrackedConnection(sqlite3.Connection):
    was_closed = False
    fail_backup = False

    def close(self) -> None:
        self.was_closed = True
        super().close()

    def backup(
        self,
        target: sqlite3.Connection,
        *,
        pages: int = -1,
        progress: Callable[[int, int, int], object] | None = None,
        name: str = "main",
        sleep: float = 0.25,
    ) -> None:
        if self.fail_backup:
            raise sqlite3.OperationalError("synthetic backup failure")
        super().backup(target, pages=pages, progress=progress, name=name, sleep=sleep)


def track_connections(
    monkeypatch: pytest.MonkeyPatch, *, fail_backup: bool = False
) -> list[TrackedConnection]:
    opened: list[TrackedConnection] = []

    def connect(path: Path, **kwargs: Any) -> TrackedConnection:
        connection = sqlite3.connect(path, factory=TrackedConnection, **kwargs)
        connection.fail_backup = fail_backup
        opened.append(connection)
        return connection

    # Patch only the CLI's module reference, not SQLAlchemy's database driver.
    monkeypatch.setattr(cli, "sqlite3", SimpleNamespace(connect=connect))
    return opened


def assert_closed(opened: list[TrackedConnection], expected: int) -> None:
    states = [connection.was_closed for connection in opened]
    for connection in opened:
        if not connection.was_closed:
            connection.close()
    assert len(states) == expected and all(states)


def test_current_schema_check_closes_the_source(
    settings: Settings, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert engine.url.database == str(settings.database_path)
    opened = track_connections(monkeypatch)
    cli.migrate(settings)
    assert_closed(opened, 1)


def test_upgrade_closes_source_and_snapshot_connections(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = old_database(settings)
    previous.dispose()
    opened = track_connections(monkeypatch)
    cli.migrate(settings)
    assert_closed(opened, 2)
    assert len(list(settings.data_dir.glob("pre-migration-*.sqlite3"))) == 1


def test_failed_snapshot_closes_source_and_destination_without_upgrading(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = old_database(settings)
    previous.dispose()
    opened = track_connections(monkeypatch, fail_backup=True)
    with pytest.raises(sqlite3.OperationalError, match="synthetic backup failure"):
        cli.migrate(settings)
    assert_closed(opened, 2)
    with closing(sqlite3.connect(settings.database_path)) as con:
        assert con.execute("SELECT version_num FROM alembic_version").fetchone() == ("0002_auth",)


def test_corrupt_source_closes_without_modifying_the_database(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.data_dir.mkdir(mode=0o700)
    original = b"Synthetic corrupt SQLite input"
    settings.database_path.write_bytes(original)
    opened = track_connections(monkeypatch)
    with pytest.raises(sqlite3.DatabaseError):
        cli.migrate(settings)
    assert_closed(opened, 1)
    assert settings.database_path.read_bytes() == original
    assert list(settings.data_dir.glob("pre-migration-*.sqlite3")) == []
