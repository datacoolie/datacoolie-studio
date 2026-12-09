from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, current_thread
from types import SimpleNamespace

import duckdb
import pytest

from datacoolie_studio.domains.analytics import access, cache_state, maintenance, publication, schema
from datacoolie_studio.domains.analytics.errors import AnalyticsRebuildRequired
from datacoolie_studio.domains.analytics_upgrade.recovery import analytics_swap_completed
from tests.support.monitoring_fixture import build_analytics_fixture


def test_managed_connection_applies_effective_duckdb_resource_limits(
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setenv("DATACOOLIE_STUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATACOOLIE_STUDIO_ANALYTICS_DUCKDB_THREADS", "2")
    monkeypatch.setenv("DATACOOLIE_STUDIO_ANALYTICS_DUCKDB_MEMORY_LIMIT", "512MiB")

    with access.connect(tmp_path / "analytics.duckdb") as connection:
        assert connection.execute("SELECT current_setting('threads')").fetchone()[0] == 2
        assert connection.execute("SELECT current_setting('memory_limit')").fetchone()[0] == "512.0 MiB"
        assert connection.execute("SELECT current_setting('temp_directory')").fetchone()[0] == str(
            tmp_path / "cache" / "analytics-tmp"
        )


def test_managed_connection_and_settings_report_same_auto_budget(monkeypatch, tmp_path):
    from datacoolie_studio.core import config
    from datacoolie_studio.domains.analytics.maintenance import analytics_resource_limits

    monkeypatch.setenv('DATACOOLIE_STUDIO_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('DATACOOLIE_STUDIO_ANALYTICS_DUCKDB_THREADS', 'auto')
    monkeypatch.setenv('DATACOOLIE_STUDIO_ANALYTICS_DUCKDB_MEMORY_LIMIT', 'auto')
    monkeypatch.setattr(config, 'available_cpu_count', lambda: 32)
    monkeypatch.setattr(config, 'available_memory_bytes', lambda: 2 * 1024**3)
    reported = analytics_resource_limits()
    with access.connect(tmp_path / 'analytics.duckdb') as connection:
        assert reported['duckdb_threads'] == connection.execute("SELECT current_setting('threads')").fetchone()[0] == 4
        assert reported['duckdb_memory_limit'] == '1433MiB'
        assert connection.execute("SELECT current_setting('memory_limit')").fetchone()[0] == '1.3 GiB'


@pytest.mark.parametrize('outcome', ['ready', 'consumer_error', 'unavailable', 'upgrade_error', 'begin_error', 'prepare_error'])
def test_snapshot_reader_always_closes_and_releases_transaction(monkeypatch, tmp_path, outcome):
    database = tmp_path / 'analytics.duckdb'
    database.touch()

    class Connection:
        def __init__(self):
            self.commands = []
            self.closed = False

        def execute(self, command):
            self.commands.append(command)
            if outcome == 'begin_error':
                raise RuntimeError(outcome)

        def close(self):
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(access, 'analytics_database_path', lambda: database)
    monkeypatch.setattr(access, 'connect', lambda *args, **kwargs: connection)

    def token(conn, source_ids):
        if outcome in {'unavailable', 'upgrade_error'}:
            raise AnalyticsRebuildRequired('not ready', source_ids=source_ids, missing_source_ids=source_ids, reason='not_ready')
        return 'generation-1'

    upgrade_error = AnalyticsRebuildRequired('upgrading', source_ids=[1], missing_source_ids=[1], reason='analytics_upgrade_in_progress')
    monkeypatch.setattr(access, 'materialization_token_from_connection', token)
    monkeypatch.setattr(access, '_upgrade_error', lambda source_ids: upgrade_error if outcome == 'upgrade_error' else None)

    def prepare(conn):
        assert conn is connection
        if outcome == 'prepare_error':
            raise RuntimeError(outcome)

    def consume():
        with access.reader([1], prepare_connection=prepare) as result:
            if outcome == 'unavailable':
                assert result[0] is None and result[1] == []
                assert ':unavailable:not_ready:1' in result[2]
            else:
                assert result == (connection, [1], 'generation-1')
            if outcome == 'consumer_error':
                raise RuntimeError(outcome)

    if outcome == 'upgrade_error':
        with pytest.raises(AnalyticsRebuildRequired, match='upgrading'):
            consume()
    elif outcome in {'consumer_error', 'begin_error', 'prepare_error'}:
        with pytest.raises(RuntimeError, match=outcome):
            consume()
    else:
        consume()
    assert connection.closed
    assert connection.commands == ([] if outcome == 'prepare_error' else ['BEGIN TRANSACTION READ ONLY'])


@pytest.mark.parametrize("operation", ["swap", "clear"])
def test_live_reader_admission_waits_for_file_maintenance(studio_paths, monkeypatch, operation):
    live = studio_paths.analytics_path
    candidate = access.candidate_path(live)
    build_analytics_fixture(live, source_ids=[7], dataflow_rows=5)
    if operation == "swap":
        build_analytics_fixture(candidate, source_ids=[7], dataflow_rows=10)
        with duckdb.connect(str(live), read_only=True) as conn:
            publication_id = cache_state.analytics_meta(conn, include_publication_id=True)["publication_id"]
        assert publication_id is not None
        with duckdb.connect(str(candidate)) as conn:
            # A candidate copied from live can keep the prior publication ID.
            conn.execute(f"UPDATE {schema.ANALYTICS_META_TABLE} SET publication_id = ?", [publication_id])
            assert access.materialization_token_from_connection(conn, [7]) == access.materialization_token([7])
        publication.validate_analytics_candidate(candidate, [7])

    draining = Event()
    waiting_reader = Event()
    wait = access.analytics_connections._condition.wait

    def observe_wait(timeout=None):
        name = current_thread().name
        if name.startswith("cache-maintenance"):
            draining.set()
        elif name.startswith("queued-reader"):
            waiting_reader.set()
        return wait(timeout)

    monkeypatch.setattr(access.analytics_connections._condition, "wait", observe_wait)

    def maintain():
        if operation == "clear":
            return maintenance.clear_cache()
        return access.swap_candidate(candidate, live)

    def read_count():
        with access.reader([7]) as (conn, _, token):
            return (None if conn is None else count(conn)), token

    def count(conn):
        return conn.execute(f"SELECT count(*) FROM {schema.DATAFLOW_TABLE}").fetchone()[0]

    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="cache-maintenance") as maintenance_thread,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="queued-reader") as reader_thread,
    ):
        with access.reader([7]) as (old, _, old_token):
            assert count(old) == 5
            changing = maintenance_thread.submit(maintain)
            assert draining.wait(15)
            queued = reader_thread.submit(read_count)
            assert waiting_reader.wait(15)
            assert not changing.done() and not queued.done()
            assert count(old) == 5
        result = changing.result(timeout=15)
        observed, token = queued.result(timeout=15)

    if operation == "clear":
        assert result["deleted_files"] >= 1
        assert observed is None and ":unavailable:missing_database:" in token
        assert not live.exists()
    else:
        assert observed == 10
        assert token != old_token
        retained = Path(result["path"])
        assert hashlib.sha256(retained.read_bytes()).hexdigest() == result["sha256"]
        with duckdb.connect(str(retained), read_only=True) as before:
            assert count(before) == 5
            assert access.materialization_token_from_connection(before, [7]) == old_token
        upgrade = SimpleNamespace(state="publishing", candidate_path=str(candidate))
        assert analytics_swap_completed(live, upgrade)
