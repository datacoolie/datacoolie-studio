from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.orm import Session

from datacoolie_studio.db.models import Environment
from datacoolie_studio.domains.freshness.service import source_freshness_statuses
from datacoolie_studio.domains.sources.repository import list_sources
from datacoolie_studio.domains.sources.serialization import source_to_dict
from datacoolie_studio.domains.sync import service as sync


SOURCE_KINDS = ("metadata", "sql", "logs", "code")


def sources_workspace_log_summary(session: Session, environment_id: int) -> dict[str, Any]:
    """Return the configured log sources and their state for Diagnostics."""
    return _sources_workspace(session, environment_id, logs_only=True)


def sources_workspace(session: Session, environment_id: int) -> dict[str, Any]:
    return _sources_workspace(session, environment_id, logs_only=False)


def _sources_workspace(
    session: Session,
    environment_id: int,
    *,
    logs_only: bool,
) -> dict[str, Any]:
    if session.get(Environment, environment_id) is None:
        raise LookupError(f"Environment not found: {environment_id}")
    sources = list_sources(session, environment_id, "logs" if logs_only else None)
    freshness_by_source, observations = source_freshness_statuses(session, sources)
    load_statuses = (
        sync.source_sync_statuses_compact if logs_only else sync.source_sync_statuses
    )
    statuses = load_statuses(session, sources, observations=observations)
    for status in statuses:
        item = freshness_by_source.get(status["source_id"])
        if item is not None:
            status["freshness"] = {
                "state": "not_synced" if item["status"] == "not_cached" else item["status"],
                "source_modified_at": item.get("source_modified_at"),
                "cache_source_modified_at": item.get("cache_source_modified_at"),
                "cache_synced_at": item.get("cache_synced_at"),
                "summary": item.get("message"),
            }
        if logs_only:
            # Omit the result property from the compact transport and its fingerprint.
            status["sync_execution"] = {
                key: value
                for key, value in (status.get("sync_execution") or {}).items()
                if key != "result"
            }

    source_versions = []
    cloud_source_ids = set()
    by_kind: dict[str, list[dict]] = {kind: [] for kind in SOURCE_KINDS}
    for source in sources:
        if source.source_kind in by_kind:
            by_kind[source.source_kind].append(source_to_dict(source))
        if source.storage_provider != "local":
            cloud_source_ids.add(source.id)
        source_versions.append(
            {
                "id": source.id,
                "kind": source.source_kind,
                "uri": source.uri,
                "enabled": source.enabled,
                "config": source.source_config_json,
                "storage_provider": source.storage_provider,
                "storage_auth_mode": source.storage_auth_mode,
                "updated_at": source.updated_at,
            }
        )
    earliest_cloud_due_at = min(
        (
            due_at
            for status in statuses
            if status["source_id"] in cloud_source_ids
            and (due_at := (status.get("observation") or {}).get("next_check_at")) is not None
        ),
        default=None,
    )
    version_payload = {"sources": source_versions, "statuses": statuses}
    if logs_only:
        version_payload["view"] = "logs-summary"
    dependency_version = hashlib.sha256(
        json.dumps(
            version_payload,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "sources-workspace.v1",
        "environment_id": environment_id,
        "metadata_sources": by_kind["metadata"],
        "sql_sources": by_kind["sql"],
        "log_sources": by_kind["logs"],
        "code_artifacts": by_kind["code"],
        "statuses": statuses,
        "earliest_cloud_due_at": earliest_cloud_due_at,
        "dependency_version": dependency_version,
    }


def list_metadata_sources(session: Session, environment_id: int) -> list[dict]:
    return _serialized_sources(session, environment_id, "metadata")


def list_sql_sources(session: Session, environment_id: int) -> list[dict]:
    return _serialized_sources(session, environment_id, "sql")


def list_code_artifacts(session: Session, environment_id: int) -> list[dict]:
    return _serialized_sources(session, environment_id, "code")


def list_log_sources(session: Session, environment_id: int) -> list[dict]:
    return _serialized_sources(session, environment_id, "logs")


def _serialized_sources(
    session: Session,
    environment_id: int,
    source_kind: str,
) -> list[dict]:
    return [
        source_to_dict(source)
        for source in list_sources(session, environment_id, source_kind)
    ]
