from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import os
import shutil
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Iterator

import duckdb

from datacoolie_studio.core.config import analytics_database_path
from datacoolie_studio.core.process_lock import (
    ProcessLockTimeoutError,
    process_lock,
)
from datacoolie_studio.core.request_timing import timed_stage
from datacoolie_studio.domains.analytics import cache_state, ownership, schema
from datacoolie_studio.domains.analytics.connections import analytics_connections
from datacoolie_studio.domains.analytics.errors import AnalyticsRebuildRequired


analytics_maintenance_lock = RLock()
# A complete candidate rebuild owns the cache lifecycle from assessment through
# atomic swap. External source refreshes take the same lock; per-source repairs do
# not, so a repair can continue alongside unrelated source refreshes.
analytics_global_rebuild_lock = RLock()


class AnalyticsProcessOwnershipError(RuntimeError):
    """Raised when another Studio process owns the analytics cache lifecycle."""

    code = "analytics_process_owned"


@contextmanager
def analytics_process_ownership(path: Path | None = None) -> Iterator[Path]:
    """Hold an OS-backed lock for the live/candidate analytics database.

    DuckDB coordinates writers inside one process, but it does not make the
    live/candidate swap safe across independent Studio processes.  The lock file
    descriptor stays open for the entire application lifetime, so the operating
    system releases ownership automatically if the process exits unexpectedly.
    """

    live_path = path or analytics_database_path()
    live_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = live_path.with_name(f"{live_path.name}.owner.lock")
    try:
        with process_lock(
            lock_path,
            timeout_seconds=0,
            owner_label="analytics cache",
        ):
            yield lock_path
    except ProcessLockTimeoutError as exc:
        raise AnalyticsProcessOwnershipError(
            "Another DataCoolie Studio process owns the analytics cache "
            f"(lock: {lock_path})"
        ) from exc


def connect(path: Path, *, read_only: bool = False, existing_only: bool = False):
    return analytics_connections.connect(path, read_only=read_only, existing_only=existing_only)


def _begin_read_snapshot(conn) -> None:
    # Live reads and publishers share a native instance. Limit reads at the
    # transaction level so DuckDB can use MVCC and still allow temporary data.
    conn.execute("BEGIN TRANSACTION READ ONLY")


def connect_read_snapshot(path: Path, *, native_read_only: bool = False):
    """Open an existing cache snapshot. Closing the handle rolls it back."""
    conn = connect(path, read_only=native_read_only, existing_only=True)
    try:
        _begin_read_snapshot(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def cache_is_ready(path: Path, *, native_read_only: bool = False) -> bool:
    try:
        with closing(connect_read_snapshot(path, native_read_only=native_read_only)) as conn:
            return _snapshot_is_ready(conn)
    except (FileNotFoundError, duckdb.Error):
        return False


def _snapshot_is_ready(conn) -> bool:
    return schema.typed_cache_schema_is_ready(conn) and schema.analytics_publication_is_ready(conn)


def schema_rebuild_required(path: Path) -> bool:
    try:
        with closing(connect_read_snapshot(path)) as conn:
            return not _snapshot_is_ready(conn)
    except FileNotFoundError:
        return False
    except duckdb.Error:
        return True


def candidate_path(path: Path) -> Path:
    return path.with_name(f"{path.stem}.candidate{path.suffix}")


def discard_candidate(path: Path) -> None:
    for candidate in (path, Path(f"{path}.wal")):
        if candidate.exists():
            candidate.unlink()


def swap_candidate(
    candidate_path: Path,
    live_path: Path,
    *,
    on_rollback_retained: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any] | None:
    """Replace a cache only after validation and managed-reader drain."""
    with analytics_connections.exclusive_maintenance():
        if not candidate_path.exists():
            raise RuntimeError("Analytics rebuild candidate is missing")
        rollback = None
        if live_path.exists():
            # Managed connections wait for maintenance to finish. This owner
            # already drained them and must open its checkpoint connection directly.
            old = duckdb.connect(str(live_path))
            try:
                old.execute("CHECKPOINT")
                meta = cache_state.analytics_meta(old) or {}
            finally:
                old.close()
            with live_path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            retained = live_path.with_name(f"{live_path.stem}.rollback-v{meta.get('schema_version', 'unknown')}-g{meta.get('generation', 0)}-{digest[:12]}{live_path.suffix}")
            if not retained.exists():
                with retained.open("xb") as output, live_path.open("rb") as source:
                    shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
            with retained.open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                    raise RuntimeError("Retained analytics rollback copy failed hash verification")
            rollback = {"path": str(retained), "sha256": digest, **meta}
            if on_rollback_retained is not None:
                on_rollback_retained(rollback)
        # Persist the new identity inside the candidate file before it becomes
        # live so recovery and later readers see it with the published rows.
        with closing(duckdb.connect(str(candidate_path))) as candidate:
            cache_state.assign_candidate_publication_id(candidate)
            candidate.execute("CHECKPOINT")
        candidate_path.replace(live_path)
        live_wal = Path(f"{live_path}.wal")
        candidate_wal = Path(f"{candidate_path}.wal")
        if candidate_wal.exists():
            candidate_wal.replace(live_wal)
        elif live_wal.exists():
            live_wal.unlink()
        return rollback


def materialization_token(source_ids: list[int]) -> str:
    if not source_ids:
        return f"analytics-v{schema.ANALYTICS_SCHEMA_VERSION}:empty"
    try:
        with timed_stage("reader_connect"):
            conn = connect_read_snapshot(analytics_database_path())
    except FileNotFoundError:
        return unavailable_token(source_ids, "missing_database")
    except duckdb.Error:
        return unavailable_token(source_ids, "database_unavailable")
    with closing(conn):
        try:
            return materialization_token_from_connection(conn, source_ids)
        except AnalyticsRebuildRequired as exc:
            return unavailable_token(source_ids, exc.reason)


@contextmanager
def reader(
    source_ids: list[int],
    *,
    prepare_connection: Callable[[Any], None] | None = None,
) -> Iterator[tuple[Any, list[int], str]]:
    if not source_ids:
        yield None, [], f"analytics-v{schema.ANALYTICS_SCHEMA_VERSION}:empty"
        return
    try:
        with timed_stage("reader_connect"):
            conn = connect(analytics_database_path(), existing_only=True)
    except FileNotFoundError:
        yield None, [], unavailable_token(source_ids, "missing_database")
        return
    except duckdb.Error:
        yield None, [], unavailable_token(source_ids, "database_unavailable")
        return
    with closing(conn):
        # Registration writes to DuckDB's shared catalog and must finish
        # before the read-only transaction captures a snapshot.
        if prepare_connection is not None:
            with timed_stage("reader_prepare"):
                prepare_connection(conn)
        _begin_read_snapshot(conn)
        try:
            token = materialization_token_from_connection(conn, source_ids)
        except AnalyticsRebuildRequired as exc:
            upgrade_error = _upgrade_error(source_ids)
            if upgrade_error is not None:
                raise upgrade_error from exc
            yield None, [], unavailable_token(source_ids, exc.reason)
        else:
            yield conn, source_ids, token


def materialization_token_from_connection(
    conn,
    enabled_source_ids: list[int],
) -> str:
    from datacoolie_studio.domains.analytics.schema_compiler import contract_fingerprint

    with timed_stage("reader_schema"):
        fingerprint = contract_fingerprint()
        if not schema.typed_cache_schema_is_ready(conn, expected_fingerprint=fingerprint):
            raise AnalyticsRebuildRequired(
                "Monitoring analytics use an incompatible schema; rebuild the Log sources",
                source_ids=enabled_source_ids,
                missing_source_ids=enabled_source_ids,
                reason="schema_mismatch",
            )
    with timed_stage("reader_metadata"):
        meta = cache_state.analytics_meta(conn, include_publication_id=True)
        source_generations = cache_state.cache_source_generations(conn)
        missing_source_ids = sorted(set(enabled_source_ids).difference(source_generations))
        if (
            meta is None
            or meta["schema_version"] != schema.ANALYTICS_SCHEMA_VERSION
            or meta["build_state"] != "ready"
            or missing_source_ids
        ):
            raise AnalyticsRebuildRequired(
                "Monitoring analytics are incomplete; sync the Log sources to rebuild them",
                source_ids=enabled_source_ids,
                missing_source_ids=missing_source_ids or enabled_source_ids,
                reason="incomplete_sources" if missing_source_ids else "not_ready",
            )
        return (
            f"analytics-v{schema.ANALYTICS_SCHEMA_VERSION}:"
            + fingerprint[:16]
            + f":{meta['publication_id'] or 'legacy'}:"
            + ",".join(
                f"{source_id}:{source_generations[source_id]}"
                for source_id in enabled_source_ids
            )
        )


def validate_source_complete_candidate(conn, expected_source_ids: list[int]) -> None:
    materialization_token_from_connection(conn, expected_source_ids)
    cached_source_ids = cache_state.cache_source_ids(conn)
    if cached_source_ids != set(expected_source_ids):
        raise AnalyticsRebuildRequired(
            "Monitoring analytics candidate has unexpected source coverage",
            source_ids=expected_source_ids,
            missing_source_ids=sorted(set(expected_source_ids) - cached_source_ids),
            reason="source_scope_changed",
        )


def unavailable_token(source_ids: list[int], reason: str) -> str:
    source_key = ",".join(str(source_id) for source_id in source_ids)
    return (
        f"analytics-v{schema.ANALYTICS_SCHEMA_VERSION}:"
        f"unavailable:{reason}:{source_key}"
    )


def _upgrade_error(source_ids: list[int]) -> AnalyticsRebuildRequired | None:
    status = ownership.cache_upgrade_status()
    if status is None:
        return None
    state = str(status.get("state") or "")
    if state not in {
        "pending",
        "building",
        "staging",
        "repairing",
        "finalizing",
        "validating",
        "publishing",
        "failed",
    }:
        return None
    failed = state == "failed"
    return AnalyticsRebuildRequired(
        (
            "Monitoring analytics upgrade failed and will be retried"
            if failed
            else "Monitoring analytics are being upgraded"
        ),
        source_ids=source_ids,
        missing_source_ids=source_ids,
        reason="analytics_upgrade_failed" if failed else "analytics_upgrade_in_progress",
    )
