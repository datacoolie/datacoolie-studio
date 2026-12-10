from __future__ import annotations

import json
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing
from datetime import datetime
from heapq import nsmallest
from operator import itemgetter
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from datacoolie_studio.core.time import parse_utc_datetime
from datacoolie_studio.db.models import EnvironmentSource, LogFileManifest
from datacoolie_studio.domains.credentials.store import (
    CredentialSecretStore,
    KeyringCredentialSecretStore,
)
from datacoolie_studio.domains.logs import file_state, staging as log_staging
from datacoolie_studio.domains.logs import batching
from datacoolie_studio.domains.logs.reader import (
    SystemLogScanStats,
    read_system_log_file,
    system_log_time_key,
)
from datacoolie_studio.domains.logs.system_log_selection import (
    filename_job_candidates,
    system_log_manifests,
)
from datacoolie_studio.domains.sources.storage_binding import binding_from_source
from datacoolie_studio.domains.storage.factory import create_storage_adapter
from datacoolie_studio.domains.storage.concurrency import map_storage_io
from datacoolie_studio.domains.storage.uri import uri_basename


def system_log_records(
    session: Session,
    paths: list[EnvironmentSource],
    *,
    job_id: str,
    source_id: int | None = None,
    log_session_id: str | None = None,
    log_session_scope: str = "all",
    dataflow_id: str | None = None,
    dataflow_run_id: str | None = None,
    event_name: str | None = None,
    include_dataflow_logs: bool = False,
    level: str | None = None,
    q: str | None = None,
    limit: int = 500,
    offset: int = 0,
    secret_store: CredentialSecretStore | None = None,
) -> dict[str, Any]:
    enabled_ids = _source_ids(paths)
    if source_id is not None:
        enabled_ids = [candidate for candidate in enabled_ids if candidate == source_id]
    if not enabled_ids or not job_id:
        return {"records": [], "total": 0, "files": [], "errors": []}

    files = list(system_log_manifests(session, enabled_ids, job_id))
    sources = {source.id: source for source in paths}
    errors: list[dict[str, str]] = []
    file_counts: dict[int, int] = {}
    total = 0
    prefix_size = max(1, offset + limit)
    # A second selection is cheap for the first two pages. For a deep offset,
    # keep the original single global selection instead of sorting large file
    # prefixes twice.
    bound_file_page = offset <= limit

    with closing(_materialized_files(session, files, sources, errors, secret_store)) as materialized:
        def matching_records() -> Iterator[tuple[_RecordSortKey, dict[str, Any], LogFileManifest]]:
            nonlocal total
            for manifest, read_uri in materialized:
                try:
                    scan_stats = SystemLogScanStats()
                    file_rows, file_total, file_errors = read_system_log_file(
                        read_uri,
                        job_id=job_id,
                        log_session_id=log_session_id,
                        log_session_scope=log_session_scope,
                        dataflow_id=dataflow_id,
                        dataflow_run_id=dataflow_run_id,
                        event_name=event_name,
                        include_dataflow_logs=include_dataflow_logs,
                        level=level,
                        q=q,
                        limit=prefix_size if bound_file_page else None,
                        scan_stats=scan_stats,
                        filename_job_ids=filename_job_candidates(manifest),
                        chronological=bound_file_page,
                    )
                    file_counts[manifest.id] = scan_stats.admitted_records
                    for item in file_errors:
                        item["uri"] = manifest.file_uri
                    errors.extend(file_errors)
                    total += file_total
                    source_id, file_uri = manifest.source_id, manifest.file_uri
                    for row in file_rows:
                        key = _record_sort_key(row, source_id, file_uri)
                        yield key, row, manifest
                    # Release this file before allocating the next file's rows.
                    del file_rows
                except Exception as exc:
                    errors.append(
                        {
                            "uri": manifest.file_uri,
                            "message": "System log object could not be read",
                            "code": getattr(exc, "code", "storage_read_failed"),
                        }
                    )

        # A row outside its file's prefix cannot enter the global prefix.
        # Only a fully admitted file contributes candidates.
        page = nsmallest(prefix_size, matching_records(), key=itemgetter(0))

    return {
        "records": [
            {
                **row,
                "_source_id": manifest.source_id,
                "_file_uri": manifest.file_uri,
                "_file_kind": manifest.file_kind,
                "_log_session_id": row.get("log_session_id"),
            }
            for _, row, manifest in page[offset : offset + limit]
        ],
        "total": total,
        "files": [
            _manifest_response(file, row_count=file_counts.get(file.id, 0))
            for file in files
        ],
        "errors": errors,
    }


def _materialized_files(
    session: Session,
    files: list[LogFileManifest],
    sources: dict[int, EnvironmentSource],
    errors: list[dict[str, str]],
    secret_store: CredentialSecretStore | None,
) -> Generator[tuple[LogFileManifest, str], None, None]:
    """Hold the staging scope and byte reservation while each batch is read."""

    files_by_source: dict[int, list[LogFileManifest]] = {}
    for manifest in files:
        if manifest.source_id in sources:
            files_by_source.setdefault(manifest.source_id, []).append(manifest)

    for source_id, source_files in files_by_source.items():
        source = sources[source_id]
        with ExitStack() as scopes:
            adapter = None
            staging_dir = None
            if source.storage_provider != "local":
                adapter = create_storage_adapter(
                    binding_from_source(source),
                    uri=source.uri,
                    session=session,
                    secret_store=secret_store or KeyringCredentialSecretStore(),
                )
                scopes.enter_context(log_staging.staging_scope(source_id))
                staging_dir = log_staging.create_staging_dir(source_id)

            def materialize_manifest(manifest: LogFileManifest) -> tuple[LogFileManifest, str]:
                if adapter is None:
                    return manifest, manifest.file_uri
                expected_revision = file_state.file_revision_from_json(
                    manifest.file_uri,
                    manifest.revision_json,
                )
                if expected_revision is None:
                    expected_revision = adapter.stat(manifest.file_uri)
                assert staging_dir is not None
                target = _staged_manifest_path(manifest, staging_dir)
                adapter.materialize(
                    manifest.file_uri, target, expected_revision=expected_revision,
                )
                return manifest, target.as_posix()

            for file_batch in batching.sized_batches(source_files, size_of=_manifest_size):
                with batching.log_byte_budget.acquire(
                    sum(_manifest_size(manifest) for manifest in file_batch)
                ):
                    try:
                        materialized = map_storage_io(
                            adapter or source, materialize_manifest, file_batch,
                        )
                        yield from materialized
                    except Exception as exc:
                        errors.append(
                            {
                                "uri": ", ".join(manifest.file_uri for manifest in file_batch),
                                "message": "System log object could not be read",
                                "code": getattr(exc, "code", "storage_read_failed"),
                            }
                        )
                    finally:
                        if staging_dir is not None:
                            for manifest in file_batch:
                                target = _staged_manifest_path(manifest, staging_dir)
                                log_staging.cleanup_materialized_path(target.as_posix(), staging_dir)


def _source_ids(paths: list[EnvironmentSource]) -> list[int]:
    return sorted(
        path.id
        for path in paths
        if path.enabled
    )


def _manifest_response(file: LogFileManifest, *, row_count: int) -> dict[str, Any]:
    return {
        "source_id": file.source_id,
        "file_uri": file.file_uri,
        "file_kind": file.file_kind,
        "log_session_id": file.log_session_id,
        "row_count": row_count,
        "log_timestamp": _timestamp_text(file.log_timestamp),
        "event_min_timestamp": _timestamp_text(file.event_min_timestamp),
        "event_max_timestamp": _timestamp_text(file.event_max_timestamp),
        "run_date": file.run_date.isoformat() if file.run_date else None,
    }


def _timestamp_text(value: datetime | None) -> str | None:
    timestamp = parse_utc_datetime(value)
    return timestamp.isoformat() if timestamp else None


def _staged_manifest_path(manifest: LogFileManifest, staging_dir: Path) -> Path:
    import hashlib

    digest = hashlib.sha256(manifest.file_uri.encode("utf-8")).hexdigest()[:16]
    return staging_dir / f"{digest}-{uri_basename(manifest.file_uri)}"


def _manifest_size(manifest: LogFileManifest) -> int:
    try:
        return max(
            0,
            int(json.loads(manifest.revision_json or "{}").get("size") or 0),
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return 0


_RecordSortKey = tuple[bool, datetime | None, int, str, int]


def _record_sort_key(row: dict[str, Any], source_id: int, file_uri: str) -> _RecordSortKey:
    return (
        *system_log_time_key(row),
        source_id,
        file_uri,
        row["_record_line"],
    )
