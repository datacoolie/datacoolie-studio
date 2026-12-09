from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from threading import Condition
from typing import Any, Iterator

import duckdb

from datacoolie_studio.core.config import (
    analytics_duckdb_memory_limit,
    analytics_duckdb_temp_directory,
    analytics_duckdb_threads,
)


def _duckdb_string_literal(value: str) -> str:
    return value.replace("'", "''")


class ManagedDuckDBConnection:
    def __init__(self, manager: AnalyticsConnectionManager, connection: Any) -> None:
        self._manager = manager
        self._connection = connection
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def __enter__(self) -> ManagedDuckDBConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._connection.close()
        finally:
            self._manager.release()


class AnalyticsConnectionManager:
    """Coordinate in-process DuckDB connections with exclusive analytics maintenance."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._active_connections = 0
        self._maintenance_active = False

    def connect(
        self, path: Path, *, read_only: bool = False, existing_only: bool = False
    ) -> ManagedDuckDBConnection:
        with self._condition:
            while self._maintenance_active:
                self._condition.wait()
            if existing_only:
                # Maintenance can remove the file while admission is blocked.
                # Reserve a managed connection before releasing this fence.
                path.stat()
            self._active_connections += 1
        connection = None
        try:
            connection = duckdb.connect(database=str(path), read_only=read_only)
            connection.execute("SET enable_progress_bar = false")
            temp_directory = analytics_duckdb_temp_directory()
            temp_directory.mkdir(parents=True, exist_ok=True)
            connection.execute(f"SET threads = {analytics_duckdb_threads()}")
            connection.execute(
                "SET memory_limit = "
                f"'{_duckdb_string_literal(analytics_duckdb_memory_limit())}'"
            )
            connection.execute(
                "SET temp_directory = "
                f"'{_duckdb_string_literal(str(temp_directory))}'"
            )
            # DataCoolie timestamps are emitted with UTC offsets. DuckDB's JSON
            # reader may infer those values as naive TIMESTAMPs, so every
            # analytics connection must use UTC when normalising them to
            # TIMESTAMPTZ instead of inheriting the host timezone.
            connection.execute("SET TimeZone = 'UTC'")
        except BaseException:
            try:
                if connection is not None:
                    connection.close()
            finally:
                self.release()
            raise
        return ManagedDuckDBConnection(self, connection)

    def release(self) -> None:
        with self._condition:
            self._active_connections -= 1
            if self._active_connections < 0:
                self._active_connections = 0
                raise RuntimeError("Analytics connection manager released too many connections")
            if self._active_connections == 0:
                self._condition.notify_all()

    @contextmanager
    def exclusive_maintenance(self) -> Iterator[None]:
        with self._condition:
            while self._maintenance_active:
                self._condition.wait()
            self._maintenance_active = True
            while self._active_connections:
                self._condition.wait()
        try:
            yield
        finally:
            with self._condition:
                self._maintenance_active = False
                self._condition.notify_all()


analytics_connections = AnalyticsConnectionManager()
