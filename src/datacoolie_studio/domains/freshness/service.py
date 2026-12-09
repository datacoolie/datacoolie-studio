from __future__ import annotations

import json
import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import Row, literal, select, union_all
from sqlalchemy.orm import Session

from datacoolie_studio.core.time import epoch_value_to_nanoseconds
from datacoolie_studio.db.models import (
    CodeArtifactMaterialization,
    Environment,
    EnvironmentSource,
    LogFileManifest,
    MetadataMaterialization,
    Project,
    ProjectReferenceMapping,
    SourceObservation,
)

FRESHNESS_ORDER = {
    "missing": 5,
    "sync_failed": 4,
    "not_cached": 2,
    "unknown": 1,
    "current": 0,
}


@dataclass(frozen=True)
class EnvironmentContextState:
    environment: Environment
    project: Project
    all_sources: list[EnvironmentSource]
    sources: list[EnvironmentSource]
    observations: dict[int, SourceObservation]
    metadata_materializations: dict[int, MetadataMaterialization]
    code_materializations: dict[int, CodeArtifactMaterialization]
    manifest_rows: dict[int, list[Row]]
    mappings: list[ProjectReferenceMapping]


def environment_freshness(session: Session, environment_id: int) -> dict[str, Any]:
    return _freshness_from_state(_load_environment_context_state(session, environment_id))


def source_freshness_statuses(
    session: Session,
    sources: list[EnvironmentSource],
) -> tuple[dict[int, dict[str, Any]], dict[int, SourceObservation]]:
    """Load per-source freshness with one bulk query per source-data family."""

    source_ids = [source.id for source in sources]
    if not source_ids:
        return {}, {}
    observations = {
        item.source_id: item
        for item in session.scalars(
            select(SourceObservation).where(SourceObservation.source_id.in_(source_ids))
        )
    }
    metadata_materializations: dict[int, Any] = {}
    code_materializations: dict[int, Any] = {}
    cache_queries = []
    metadata_ids = [source.id for source in sources if source.source_kind == "metadata"]
    if metadata_ids:
        cache_queries.append(
            select(
                MetadataMaterialization.source_id,
                literal("metadata").label("source_kind"),
                MetadataMaterialization.source_revision_json,
                MetadataMaterialization.materialized_at,
            ).where(MetadataMaterialization.source_id.in_(metadata_ids))
        )
    code_ids = [source.id for source in sources if source.source_kind == "code"]
    if code_ids:
        cache_queries.append(
            select(
                CodeArtifactMaterialization.source_id,
                literal("code").label("source_kind"),
                CodeArtifactMaterialization.source_revision_json,
                CodeArtifactMaterialization.materialized_at,
            ).where(CodeArtifactMaterialization.source_id.in_(code_ids))
        )
    manifest_rows: dict[int, list[SimpleNamespace]] = defaultdict(list)
    log_ids = [source.id for source in sources if source.source_kind == "logs"]
    if log_ids:
        cache_queries.append(
            select(
                LogFileManifest.source_id,
                literal("logs").label("source_kind"),
                LogFileManifest.revision_json.label("source_revision_json"),
                LogFileManifest.last_seen_at.label("materialized_at"),
            ).where(LogFileManifest.source_id.in_(log_ids))
        )
    if cache_queries:
        for row in session.execute(union_all(*cache_queries)).mappings():
            if row["source_kind"] == "logs":
                manifest_rows[int(row["source_id"])].append(
                    SimpleNamespace(
                        revision_json=row["source_revision_json"],
                        last_seen_at=row["materialized_at"],
                    )
                )
                continue
            materialization = SimpleNamespace(
                source_revision_json=row["source_revision_json"],
                materialized_at=row["materialized_at"],
            )
            if row["source_kind"] == "metadata":
                metadata_materializations[int(row["source_id"])] = materialization
            else:
                code_materializations[int(row["source_id"])] = materialization

    items = {}
    for source in sources:
        item, _ = _source_freshness(
            source,
            observation=observations.get(source.id),
            metadata_materialization=metadata_materializations.get(source.id),
            code_materialization=code_materializations.get(source.id),
            manifest_rows=manifest_rows.get(source.id, []),
        )
        items[source.id] = item
    return items, observations


def environment_context(session: Session, environment_id: int) -> dict[str, Any]:
    state = _load_environment_context_state(session, environment_id)
    freshness = _freshness_from_state(state)
    return {
        "schema_version": "environment-context.v1",
        "project": {"id": state.project.id, "name": state.project.name},
        "environment": {
            "id": state.environment.id,
            "project_id": state.environment.project_id,
            "name": state.environment.name,
        },
        "source_counts": {
            "metadata": freshness["metadata_source_count"],
            "logs": freshness["log_source_count"],
            "code": sum(source.source_kind == "code" for source in state.sources),
        },
        "freshness": {
            "status": freshness["status"],
            "message": freshness["message"],
            "max_source_modified_at": freshness["max_source_modified_at"],
            "metadata": freshness["metadata"],
            "logs": freshness["logs"],
        },
        "versions": _dependency_versions(state),
        "checked_at": datetime.now(timezone.utc),
    }


def metadata_catalog_version(
    session: Session,
    sources: list[EnvironmentSource],
) -> str:
    """Return the same Metadata dependency version exposed by Environment Context."""
    from datacoolie_studio.domains.assets.identity_catalog import metadata_catalog_revision
    # Enabled/kind may have changed in another Session; the shared scalar read
    # applies those predicates against committed rows without refreshing edits.
    return metadata_catalog_revision(session, source_ids=[source.id for source in sources])


def _load_environment_context_state(session: Session, environment_id: int) -> EnvironmentContextState:
    environment = session.get(Environment, environment_id)
    if environment is None:
        raise LookupError(f"Environment not found: {environment_id}")
    project = session.get(Project, environment.project_id)
    if project is None:
        raise LookupError(f"Project not found: {environment.project_id}")
    all_sources = list(
        session.scalars(
            select(EnvironmentSource)
            .where(EnvironmentSource.environment_id == environment_id)
            .order_by(EnvironmentSource.id)
        )
    )
    sources = [source for source in all_sources if source.enabled]
    source_ids = [source.id for source in sources]
    observations = {
        item.source_id: item
        for item in session.scalars(
            select(SourceObservation).where(
                SourceObservation.source_id.in_(source_ids)
            )
        )
    } if source_ids else {}
    metadata_materializations = _structural_materializations(
        session, MetadataMaterialization, [source.id for source in sources if source.source_kind == "metadata"],
    )
    code_materializations = _structural_materializations(
        session, CodeArtifactMaterialization, [source.id for source in sources if source.source_kind == "code"],
    )
    manifest_rows: dict[int, list[Row]] = defaultdict(list)
    log_ids = [source.id for source in sources if source.source_kind == "logs"]
    if log_ids:
        for row in session.execute(
            select(
                LogFileManifest.source_id,
                LogFileManifest.id,
                LogFileManifest.revision_json,
                LogFileManifest.row_count,
                LogFileManifest.status,
                LogFileManifest.last_seen_at,
            )
            .where(LogFileManifest.source_id.in_(log_ids))
            .order_by(LogFileManifest.source_id, LogFileManifest.id)
        ):
            manifest_rows[row.source_id].append(row)
    mappings = list(session.scalars(
        select(ProjectReferenceMapping)
        .where(ProjectReferenceMapping.project_id == environment.project_id)
        .order_by(ProjectReferenceMapping.id)
    ))
    return EnvironmentContextState(
        environment=environment,
        project=project,
        all_sources=all_sources,
        sources=sources,
        observations=observations,
        metadata_materializations=metadata_materializations,
        code_materializations=code_materializations,
        manifest_rows=dict(manifest_rows),
        mappings=mappings,
    )


def _freshness_from_state(state: EnvironmentContextState) -> dict[str, Any]:
    item_pairs = [
        _source_freshness(
            source,
            observation=state.observations.get(source.id),
            metadata_materialization=state.metadata_materializations.get(source.id),
            code_materialization=state.code_materializations.get(source.id),
            manifest_rows=state.manifest_rows.get(source.id, []),
        )
        for source in state.sources
    ]
    items = [item for item, _ in item_pairs]
    metadata_items = [item for item in items if item["source_kind"] == "metadata"]
    log_items = [item for item in items if item["source_kind"] == "logs"]
    status = _aggregate_status(items)
    max_modified_at = _max_datetime([item.get("source_modified_at") for item in items])
    return {
        "environment_id": state.environment.id,
        "status": status,
        "message": _freshness_message(status, max_modified_at),
        "max_source_modified_at": max_modified_at,
        "metadata_source_count": len(metadata_items),
        "log_source_count": len(log_items),
        "source_cache_version": _source_cache_version(state.sources, [materialized for _, materialized in item_pairs]),
        "structural_cache_version": _structural_cache_version(
            state.sources,
            state.metadata_materializations,
            state.code_materializations,
            state.mappings,
        ),
        "metadata": _group_summary(metadata_items),
        "logs": _group_summary(log_items),
        "items": items,
    }


def _dependency_versions(state: EnvironmentContextState) -> dict[str, str]:
    return {
        "source_registry": _fingerprint([
            {
                "id": source.id,
                "kind": source.source_kind,
                "uri": source.uri,
                "label": source.label,
                "enabled": source.enabled,
                "config": source.source_config_json,
                "read_check_status": source.read_check_status,
                "read_checked_at": source.read_checked_at,
                "read_check_result": source.read_check_result_json,
                "updated_at": source.updated_at,
            }
            for source in state.all_sources
        ]),
        "metadata_catalog": _catalog_version_for_sources(
            [source for source in state.sources if source.source_kind == "metadata"],
            state.metadata_materializations,
        ),
        "code_catalog": _catalog_version_for_sources(
            [source for source in state.sources if source.source_kind == "code"],
            state.code_materializations,
        ),
        "operations": _fingerprint([
            {
                "source_id": source.id,
                "revision": state.observations.get(source.id).observed_revision_json if state.observations.get(source.id) else None,
                "status": state.observations.get(source.id).last_outcome if state.observations.get(source.id) else None,
                "pending_changes": state.observations.get(source.id).pending_changes if state.observations.get(source.id) else None,
                "manifests": [
                    (row.id, row.revision_json, row.row_count, row.status, row.last_seen_at)
                    for row in state.manifest_rows.get(source.id, [])
                ],
            }
            for source in state.sources
            if source.source_kind == "logs"
        ]),
        "reference_mappings": _fingerprint([
            {
                "id": mapping.id,
                "reference_signature": mapping.reference_signature_json,
                "target_kind": mapping.target_identifier_kind,
                "target_value": mapping.target_normalized_value,
                "target_display": mapping.target_display_value,
                "note": mapping.note,
                "updated_at": mapping.updated_at,
            }
            for mapping in state.mappings
        ]),
    }


def _catalog_version_for_sources(
    sources: list[EnvironmentSource],
    materializations: dict[int, MetadataMaterialization | CodeArtifactMaterialization],
) -> str:
    return _fingerprint([
        {
            "source_id": source.id,
            "uri": source.uri,
            "config": source.source_config_json,
            "materialization_fingerprint": materialization.materialization_fingerprint if materialization else None,
        }
        for source in sources
        for materialization in [materializations.get(source.id)]
    ])


def _fingerprint(payload: Any) -> str:
    canonical = json.dumps({"version": 1, "payload": payload}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _source_freshness(
    source: EnvironmentSource,
    *,
    observation: SourceObservation | None,
    metadata_materialization: MetadataMaterialization | None,
    code_materialization: CodeArtifactMaterialization | None,
    manifest_rows: Sequence[Row | SimpleNamespace],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    stored_revision = (
        _json_or_none(observation.observed_revision_json)
        if observation
        else None
    )
    if source.source_kind == "sql":
        status = _sql_source_status(source)
        checked_at = _as_utc(source.read_checked_at) if source.read_checked_at else None
        synced_at = _cache_synced_at(
            source,
            metadata_materialization=None,
            code_materialization=None,
            manifest_rows=[],
        ) or checked_at
        return {
            "source_id": source.id,
            "source_kind": source.source_kind,
            "label": source.label,
            "uri": source.uri,
            "status": status,
            "source_modified_at": None,
            "cache_synced_at": synced_at,
            "cache_source_modified_at": None,
            "revision": _public_revision(stored_revision),
            "cache_revision": None,
            "message": _source_message(status, source.source_kind),
        }, None
    materialized_revision = _materialized_revision(
        source,
        observation,
        metadata_materialization=metadata_materialization,
        code_materialization=code_materialization,
        manifest_rows=manifest_rows,
    )
    cache_revision = _cache_revision(source, materialized_revision)
    observed_revision = _observed_revision(source, stored_revision)
    source_modified_at = _revision_modified_at(observed_revision)
    cached_modified_at = _revision_modified_at(cache_revision)
    cache_synced_at = _cache_synced_at(
        source,
        metadata_materialization=metadata_materialization,
        code_materialization=code_materialization,
        manifest_rows=manifest_rows,
    )
    status = _source_status(observation, cache_revision)
    return {
        "source_id": source.id,
        "source_kind": source.source_kind,
        "label": source.label,
        "uri": source.uri,
        "status": status,
        "source_modified_at": source_modified_at,
        "cache_synced_at": cache_synced_at,
        "cache_source_modified_at": cached_modified_at,
        "revision": _public_revision(observed_revision),
        "cache_revision": _public_revision(cache_revision),
        "message": _source_message(status, source.source_kind),
    }, materialized_revision


def _materialized_revision(
    source: EnvironmentSource,
    observation: SourceObservation | None,
    *,
    metadata_materialization: MetadataMaterialization | None,
    code_materialization: CodeArtifactMaterialization | None,
    manifest_rows: Sequence[Row | SimpleNamespace],
) -> dict[str, Any] | None:
    if source.source_kind == "metadata":
        return _json_or_none(metadata_materialization.source_revision_json) if metadata_materialization else None
    if source.source_kind == "logs":
        if not manifest_rows:
            return (
                _json_or_none(observation.observed_revision_json)
                if observation and observation.last_outcome != "error"
                else None
            )
        revisions = [_json_or_none(row.revision_json) for row in manifest_rows]
        revisions = [revision for revision in revisions if revision]
        mtime_values = [
            epoch_value_to_nanoseconds(revision.get("mtime_ns"))
            for revision in revisions
        ]
        mtime_values = [value for value in mtime_values if value is not None]
        return {
            "object_type": "directory",
            "file_count": len(manifest_rows),
            "max_mtime_ns": max(mtime_values, default=None),
            "total_size": sum((revision.get("size") or 0 for revision in revisions), start=0),
        }
    if source.source_kind == "code":
        return _json_or_none(code_materialization.source_revision_json) if code_materialization else None
    return None


def _cache_revision(source: EnvironmentSource, materialized_revision: dict[str, Any] | None) -> dict[str, Any] | None:
    if source.source_kind == "code" and materialized_revision:
        source_stat = materialized_revision.get("source_stat")
        return source_stat if isinstance(source_stat, dict) else materialized_revision
    return materialized_revision


def _observed_revision(source: EnvironmentSource, revision: dict[str, Any] | None) -> dict[str, Any] | None:
    if source.source_kind == "code" and revision:
        source_stat = revision.get("source_stat")
        return source_stat if isinstance(source_stat, dict) else None
    return revision


def _source_status(
    observation: SourceObservation | None,
    cache_revision: dict[str, Any] | None,
) -> str:
    if observation and observation.last_outcome == "error":
        error = _json_or_none(observation.error_json)
        if error and error.get("code") == "not_found":
            return "missing"
        return "sync_failed"
    if cache_revision is None:
        return "not_cached"
    if observation and observation.pending_changes:
        return "not_cached"
    if observation is None or observation.last_outcome == "never":
        return "unknown"
    return "current"


def _sql_source_status(source: EnvironmentSource) -> str:
    """Map the latest SQL readability check to the freshness contract.

    SQL sources are not materialized by Studio, so their freshness is the
    availability of the configured path rather than a cache revision.
    """

    validation_status = str(source.read_check_status or "").lower()
    if validation_status in {"ok", "warning"}:
        return "current"
    if validation_status == "error":
        result = _json_or_none(source.read_check_result_json) or {}
        errors = result.get("errors")
        if isinstance(errors, list):
            for error in errors:
                if isinstance(error, dict) and str(error.get("code") or "").lower() in {
                    "not_found",
                    "missing",
                }:
                    return "missing"
        message = str(result.get("message") or "").lower()
        return "missing" if "not found" in message else "sync_failed"
    return "unknown"


def _group_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    status = _aggregate_status(items)
    return {
        "status": status,
        "max_source_modified_at": _max_datetime([item.get("source_modified_at") for item in items]),
        "cache_synced_at": _max_datetime([item.get("cache_synced_at") for item in items]),
        "count": len(items),
        "pending_sync_count": sum(item["status"] == "not_cached" for item in items),
    }


def _aggregate_status(items: list[dict[str, Any]]) -> str:
    if not items:
        return "unknown"
    return max((item["status"] for item in items), key=lambda status: FRESHNESS_ORDER.get(status, 0))


def _revision_modified_at(revision: dict[str, Any] | None) -> datetime | None:
    if not revision:
        return None
    value = revision.get("mtime_ns") if revision.get("object_type") == "file" else revision.get("max_mtime_ns")
    normalized = epoch_value_to_nanoseconds(value)
    if normalized is None:
        return None
    return datetime.fromtimestamp(normalized / 1_000_000_000, tz=timezone.utc)


def _cache_synced_at(
    source: EnvironmentSource,
    *,
    metadata_materialization: Any | None,
    code_materialization: Any | None,
    manifest_rows: Sequence[Row | SimpleNamespace],
) -> datetime | None:
    if source.last_successful_sync_at:
        return _as_utc(source.last_successful_sync_at)
    if source.source_kind == "metadata":
        return _as_utc(
            metadata_materialization.materialized_at
            if metadata_materialization
            else None
        )
    if source.source_kind == "code":
        return _as_utc(
            code_materialization.materialized_at
            if code_materialization
            else None
        )
    if source.source_kind == "logs":
        return _max_datetime(
            [_as_utc(getattr(row, "last_seen_at", None)) for row in manifest_rows]
        )
    return None


def _public_revision(revision: dict[str, Any] | None) -> dict[str, Any] | None:
    if not revision:
        return None
    return {
        key: value
        for key, value in revision.items()
        if key in {"object_type", "exists", "size", "mtime_ns", "file_count", "total_size", "max_mtime_ns"}
    }


def _json_or_none(payload: str | None) -> dict[str, Any] | None:
    if not payload:
        return None
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _structural_materializations(session: Session, model, source_ids: list[int]) -> dict[int, Any]:
    if not source_ids:
        return {}
    rows = session.scalars(select(model).where(model.source_id.in_(source_ids)))
    return {int(row.source_id): row for row in rows}


def _source_cache_version(
    sources: list[EnvironmentSource],
    materialized_revisions: list[dict[str, Any] | None],
) -> str:
    payload = {
        "version": 1,
        "sources": [
            {
                "id": source.id,
                "source_kind": source.source_kind,
                "uri": source.uri,
                "source_config": _json_or_none(source.source_config_json) or source.source_config_json or {},
                "materialized_revision": materialized_revision,
            }
            for source, materialized_revision in zip(sources, materialized_revisions, strict=True)
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _structural_cache_version(
    sources: list[EnvironmentSource],
    metadata_materializations: dict[int, MetadataMaterialization],
    code_materializations: dict[int, CodeArtifactMaterialization],
    mappings: list[ProjectReferenceMapping],
) -> str:
    structural_sources = [source for source in sources if source.source_kind in {"metadata", "code"}]
    payload = {
        "version": 1,
        "sources": [
            {
                "id": source.id,
                "kind": source.source_kind,
                "uri": source.uri,
                "config": source.source_config_json,
                "materialization_fingerprint": materialization.materialization_fingerprint if materialization else None,
            }
            for source in structural_sources
            for materialization in [
                (
                    metadata_materializations
                    if source.source_kind == "metadata"
                    else code_materializations
                ).get(source.id)
            ]
        ],
        "reference_mappings": [
            {
                "id": mapping.id,
                "reference_type": mapping.reference_type,
                "reference_value": mapping.reference_normalized_value,
                "reference_signature": mapping.reference_signature_json,
                "target_kind": mapping.target_identifier_kind,
                "target_value": mapping.target_normalized_value,
                "target_display": mapping.target_display_value,
                "note": mapping.note,
                "updated_at": mapping.updated_at,
            }
            for mapping in mappings
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _max_datetime(values: list[datetime | None]) -> datetime | None:
    present = [value for value in values if value is not None]
    return max(present) if present else None


def _freshness_message(status: str, modified_at: datetime | None) -> str:
    if modified_at is None:
        return _source_message(status, "source")
    return _source_message(status, "source")


def _source_message(status: str, source_kind: str) -> str:
    noun = {
        "metadata": "metadata",
        "logs": "logs",
        "sql": "SQL source",
    }.get(source_kind, "source")
    if source_kind == "sql":
        return {
            "current": "SQL source is readable",
            "missing": "SQL source is missing",
            "sync_failed": "SQL source validation failed",
            "unknown": "SQL source not validated",
        }.get(status, "SQL source freshness unknown")
    return {
        "current": f"{noun.capitalize()} cache is current",
        "not_cached": f"{noun.capitalize()} source is not synced",
        "missing": f"{noun.capitalize()} source is missing",
        "sync_failed": f"{noun.capitalize()} sync failed",
        "unknown": f"{noun.capitalize()} freshness unknown",
    }.get(status, f"{noun.capitalize()} freshness unknown")
