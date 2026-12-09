import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.orm import Session

from datacoolie_studio.db.models import (
    Base,
    Environment,
    EnvironmentSource,
    LogFileManifest,
    Project,
    SourceObservation,
    SyncJob,
)
from datacoolie_studio.db.legacy_operations import (
    _ensure_source_observation_pause_column,
    _ensure_sync_job_running_index,
)
from datacoolie_studio.domains.sync.scheduler import (
    _is_due,
    observe_environment_local_sources,
    run_due_schedules_once,
)
from datacoolie_studio.domains.sync import scheduler
from datacoolie_studio.domains.source_observation.contracts import ObservationResult
from datacoolie_studio.domains.source_observation.repository import (
    claim_due_observation_ids,
    claim_local_observation,
    complete_observation,
    ensure_periodic_observations,
    observation_delay_seconds,
    reset_observation,
    resume_observation,
)
from datacoolie_studio.domains.sync.service import (
    SyncJobOverlapError,
    begin_sync_job,
    source_sync_status,
    source_refresh_guard,
)
from datacoolie_studio.domains.sources.initialization import (
    queue_source_initializations,
)
from datacoolie_studio.domains.sources import application as source_application
from datacoolie_studio.domains.studio_settings.service import (
    update_studio_settings,
)
from datacoolie_studio.domains.workspace import service as workspace


def test_log_schedule_uses_one_minute_for_legacy_null_interval():
    now = datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc)
    log_source = SimpleNamespace(
        source_kind="logs",
        sync_interval_minutes=None,
        last_scheduled_sync_at=now - timedelta(minutes=2),
    )
    assert _is_due(log_source, now) is True


@pytest.mark.parametrize("failing_step", ["requeue", "settings"])
def test_scheduler_retries_transient_startup_steps(monkeypatch, failing_step):
    async def run_scheduler():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        calls = []

        def attempt(step):
            if step == failing_step and step not in calls:
                calls.append(step)
                raise RuntimeError("transient scheduler startup failure")
            calls.append(step)

        def settings():
            attempt("settings")
            return 600

        def run_schedules():
            calls.append("schedules")
            loop.call_soon_threadsafe(stop.set)

        monkeypatch.setattr(scheduler, "SCHEDULER_INTERVAL_SECONDS", 0)
        monkeypatch.setattr(
            scheduler, "requeue_interrupted_source_initializations", lambda: attempt("requeue")
        )
        monkeypatch.setattr(scheduler, "configured_source_check_interval_seconds", settings)
        monkeypatch.setattr(
            scheduler, "run_queued_source_initializations_once", lambda: attempt("initializations")
        )
        monkeypatch.setattr(scheduler, "run_due_source_checks_once", lambda: attempt("observations"))
        monkeypatch.setattr(scheduler, "run_due_schedules_once", run_schedules)

        await asyncio.wait_for(scheduler.scheduler_loop(stop), timeout=5)
        expected = ["requeue", "settings", "initializations", "observations", "schedules"]
        expected.insert(expected.index(failing_step), failing_step)
        assert calls == expected

    asyncio.run(run_scheduler())


def test_source_refresh_guard_rejects_overlap_and_releases_afterwards():
    with source_refresh_guard(987654) as first:
        assert first is True
        with source_refresh_guard(987654) as overlapping:
            assert overlapping is False

    with source_refresh_guard(987654) as after_release:
        assert after_release is True


def test_queued_initialization_exposes_persisted_operation_phase():
    session, source = _sync_session()
    try:
        job_id = queue_source_initializations(session, [source])[0]

        validating = source_sync_status(session, source)
        assert validating["status"] == "running"
        assert validating["validation"]["state"] == "validating"
        assert validating["sync_execution"]["state"] == "never"

        job = session.get(SyncJob, job_id)
        assert job is not None
        job.message = "Source is readable; syncing cache"
        job.result_json = json.dumps({"active_operation": "sync"})
        session.commit()

        syncing = source_sync_status(session, source)
        assert syncing["status"] == "running"
        assert syncing["validation"]["state"] == "not_validated"
        assert syncing["sync_execution"]["state"] == "running"
        assert syncing["sync_execution"]["job_id"] == job_id
    finally:
        session.close()


def test_metadata_initialization_starts_as_sync_without_validation_phase():
    session, source = _sync_session(source_kind="metadata")
    try:
        job_id = queue_source_initializations(session, [source])[0]

        status = source_sync_status(session, source)
        assert status["status"] == "running"
        assert status["sync_execution"]["state"] == "running"
        assert status["sync_execution"]["job_id"] == job_id
        assert status["sync_execution"]["summary"] == "Waiting to sync discovered source"
    finally:
        session.close()


def test_adaptive_source_check_cadence_and_change_reset():
    policy = {
        "source_check_mode": "adaptive",
        "source_check_interval_seconds": 30,
        "source_check_max_interval_seconds": 300,
    }

    assert observation_delay_seconds(
        policy, unchanged_streak=0, failure_streak=0
    ) == 30
    assert observation_delay_seconds(
        policy, unchanged_streak=1, failure_streak=0
    ) == 60
    assert observation_delay_seconds(
        policy, unchanged_streak=2, failure_streak=0
    ) == 300
    assert observation_delay_seconds(
        {**policy, "source_check_mode": "fixed"},
        unchanged_streak=20,
        failure_streak=0,
    ) == 30


def test_due_source_check_lease_prevents_second_claim():
    session, source = _sync_session(storage_provider="s3")
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    try:
        reset_observation(session, source.id, due_at=now)
        session.commit()

        first_owner, first = claim_due_observation_ids(
            session, now=now, lease_owner="first"
        )
        second_owner, second = claim_due_observation_ids(
            session, now=now, lease_owner="second"
        )

        assert first_owner == "first"
        assert first == [source.id]
        assert second_owner == "second"
        assert second == []

        complete_observation(
            session,
            result=ObservationResult(
                source_id=source.id,
                source_kind=source.source_kind,
                outcome="unchanged",
                pending_changes=False,
                observed_revision=None,
                error=None,
                inventory_metrics=None,
                started_at=now,
                completed_at=now,
            ),
            lease_owner=first_owner,
            policy={
                "source_check_mode": "adaptive",
                "source_check_interval_seconds": 30,
                "source_check_max_interval_seconds": 300,
            },
        )
        state = session.get(SourceObservation, source.id)
        assert state is not None
        assert state.unchanged_streak == 1
        assert state.lease_owner is None
        next_check_at = state.next_observation_at.replace(
            tzinfo=state.next_observation_at.tzinfo or timezone.utc
        )
        assert next_check_at > now
    finally:
        session.close()


def test_periodic_claim_includes_local_logs_but_excludes_local_metadata():
    session, source = _sync_session()
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    try:
        metadata = EnvironmentSource(
            environment_id=source.environment_id,
            source_kind="metadata",
            uri="/tmp/metadata.json",
            storage_provider="local",
        )
        session.add(metadata)
        session.flush()
        reset_observation(session, source.id, due_at=now)
        reset_observation(session, metadata.id, due_at=now)
        session.commit()

        _, claimed = claim_due_observation_ids(session, now=now)

        assert claimed == [source.id]
    finally:
        session.close()


def test_observation_error_preserves_pending_and_skipped_preserves_evidence():
    session, source = _sync_session(storage_provider="s3")
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    policy = {
        "source_check_mode": "adaptive",
        "source_check_interval_seconds": 30,
        "source_check_max_interval_seconds": 300,
    }
    try:
        reset_observation(session, source.id, due_at=now, pending_changes=True)
        session.commit()
        owner, claimed = claim_due_observation_ids(
            session, now=now, lease_owner="error-owner"
        )
        assert claimed == [source.id]
        complete_observation(
            session,
            result=ObservationResult(
                source_id=source.id,
                source_kind=source.source_kind,
                outcome="error",
                pending_changes=None,
                observed_revision=None,
                error={"code": "storage_access_failed", "message": "denied"},
                inventory_metrics=None,
                started_at=now,
                completed_at=now,
            ),
            lease_owner=owner,
            policy=policy,
        )
        state = session.get(SourceObservation, source.id)
        assert state is not None
        assert state.pending_changes is True
        assert state.last_outcome == "error"

        state.lease_owner = "skip-owner"
        state.lease_expires_at = now + timedelta(minutes=1)
        session.commit()
        complete_observation(
            session,
            result=ObservationResult(
                source_id=source.id,
                source_kind=source.source_kind,
                outcome="skipped",
                pending_changes=None,
                observed_revision=None,
                error=None,
                inventory_metrics=None,
                started_at=now,
                completed_at=now,
            ),
            lease_owner="skip-owner",
            policy=policy,
        )
        state = session.get(SourceObservation, source.id)
        assert state is not None
        assert state.pending_changes is True
        assert state.last_outcome == "error"
        assert state.lease_owner is None
    finally:
        session.close()


def test_third_automatic_failure_hard_pauses_and_cannot_be_reclaimed():
    session, source = _sync_session(storage_provider="s3")
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    policy = {
        "source_check_mode": "adaptive",
        "source_check_interval_seconds": 30,
        "source_check_max_interval_seconds": 300,
    }
    try:
        reset_observation(session, source.id, due_at=now)
        session.commit()
        for attempt in range(1, 4):
            owner = f"failure-{attempt}"
            state = session.get(SourceObservation, source.id)
            state.lease_owner = owner
            state.lease_expires_at = now + timedelta(minutes=1)
            session.commit()
            complete_observation(
                session,
                result=ObservationResult(
                    source_id=source.id,
                    source_kind=source.source_kind,
                    outcome="error",
                    pending_changes=None,
                    observed_revision=None,
                    error={"code": "storage_access_failed", "message": "denied"},
                    inventory_metrics=None,
                    started_at=now,
                    completed_at=now + timedelta(seconds=attempt),
                ),
                lease_owner=owner,
                policy=policy,
            )

        state = session.get(SourceObservation, source.id)
        assert state.failure_streak == 3
        assert state.automatic_observation_paused_at is not None
        assert state.next_observation_at is None

        ensure_periodic_observations(session, now + timedelta(days=1))
        _, claimed = claim_due_observation_ids(
            session, now=now + timedelta(days=1)
        )
        assert claimed == []
        assert session.get(SourceObservation, source.id).next_observation_at is None
    finally:
        session.close()


def test_resume_clears_pause_debt_but_preserves_success_evidence():
    session, source = _sync_session(storage_provider="s3")
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    try:
        state = reset_observation(session, source.id, due_at=now)
        state.last_succeeded_at = now - timedelta(hours=1)
        state.observed_revision_json = '{"etag":"kept"}'
        state.last_outcome = "error"
        state.error_json = '{"message":"denied"}'
        state.failure_streak = 3
        state.automatic_observation_paused_at = now
        state.next_observation_at = None
        session.commit()

        resume_observation(
            session, source.id, due_at=now + timedelta(minutes=1)
        )
        session.commit()

        state = session.get(SourceObservation, source.id)
        assert state.failure_streak == 0
        assert state.automatic_observation_paused_at is None
        assert state.error_json is None
        assert state.last_outcome == "unchanged"
        assert state.observed_revision_json == '{"etag":"kept"}'
        assert state.last_succeeded_at is not None
    finally:
        session.close()


def test_automatic_success_before_threshold_clears_failure_streak():
    session, source = _sync_session(storage_provider="s3")
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    try:
        state = reset_observation(session, source.id, due_at=now)
        state.failure_streak = 2
        state.last_outcome = "error"
        state.error_json = '{"message":"temporary"}'
        state.lease_owner = "recovered"
        state.lease_expires_at = now + timedelta(minutes=1)
        session.commit()

        complete_observation(
            session,
            result=ObservationResult(
                source_id=source.id,
                source_kind=source.source_kind,
                outcome="unchanged",
                pending_changes=False,
                observed_revision={"etag": "same"},
                error=None,
                inventory_metrics=None,
                started_at=now,
                completed_at=now,
            ),
            lease_owner="recovered",
            policy={
                "source_check_mode": "adaptive",
                "source_check_interval_seconds": 30,
                "source_check_max_interval_seconds": 300,
            },
        )

        state = session.get(SourceObservation, source.id)
        assert state.failure_streak == 0
        assert state.automatic_observation_paused_at is None
        assert state.error_json is None
    finally:
        session.close()


def test_paused_local_source_is_not_claimed():
    session, source = _sync_session(
        storage_provider="local", source_kind="metadata"
    )
    now = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    try:
        state = reset_observation(session, source.id)
        state.failure_streak = 3
        state.automatic_observation_paused_at = now
        session.commit()

        assert claim_local_observation(
            session,
            source_id=source.id,
            environment_id=source.environment_id,
            lease_owner="local",
            now=now + timedelta(days=1),
        ) is False
    finally:
        session.close()


def test_paused_log_source_is_excluded_from_scheduled_sync(monkeypatch):
    session, source = _sync_session()
    source.sync_schedule_enabled = True
    state = reset_observation(session, source.id)
    state.failure_streak = 3
    state.automatic_observation_paused_at = datetime(
        2026, 7, 28, 12, 0, tzinfo=timezone.utc
    )
    state.next_observation_at = None
    session.commit()
    calls = []

    monkeypatch.setattr(
        "datacoolie_studio.domains.sync.scheduler.create_session",
        lambda: session,
    )
    monkeypatch.setattr(
        "datacoolie_studio.domains.sync.scheduler._refresh_log_source",
        lambda *_args: calls.append(True) or True,
    )

    assert run_due_schedules_once() == 0
    assert calls == []


def test_pause_column_migration_resets_failure_debt_only_once():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE source_observations "
                "(source_id INTEGER PRIMARY KEY, failure_streak INTEGER NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO source_observations (source_id, failure_streak) "
                "VALUES (1, 8)"
            )
        )

    _ensure_source_observation_pause_column(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE source_observations SET failure_streak = 2, "
                "automatic_observation_paused_at = '2026-07-28 12:00:00'"
            )
        )
    _ensure_source_observation_pause_column(engine)

    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT failure_streak, automatic_observation_paused_at "
                "FROM source_observations"
            )
        ).one()
    assert row[0] == 2
    assert row[1] is not None


def test_disabling_preserves_pause_and_reenabling_resumes():
    session, source = _sync_session(
        storage_provider="local", source_kind="metadata"
    )
    try:
        state = reset_observation(session, source.id)
        state.failure_streak = 3
        state.last_outcome = "error"
        state.error_json = '{"message":"denied"}'
        state.automatic_observation_paused_at = datetime(
            2026, 7, 28, 12, 0, tzinfo=timezone.utc
        )
        state.next_observation_at = None
        session.commit()

        source_application.update_metadata_source(
            session,
            source.environment_id,
            source.id,
            enabled=False,
        )
        assert (
            session.get(SourceObservation, source.id)
            .automatic_observation_paused_at
            is not None
        )

        source_application.update_metadata_source(
            session,
            source.environment_id,
            source.id,
            enabled=True,
        )
        resumed = session.get(SourceObservation, source.id)
        assert resumed.automatic_observation_paused_at is None
        assert resumed.failure_streak == 0
        assert resumed.last_outcome == "never"
        assert resumed.error_json is None
    finally:
        session.close()


def test_policy_change_does_not_resume_paused_source():
    session, source = _sync_session(storage_provider="s3")
    try:
        state = reset_observation(session, source.id)
        state.failure_streak = 3
        state.automatic_observation_paused_at = datetime(
            2026, 7, 28, 12, 0, tzinfo=timezone.utc
        )
        state.next_observation_at = None
        session.commit()

        update_studio_settings(
            session,
            {"source_check_interval_seconds": 45},
        )

        state = session.get(SourceObservation, source.id)
        assert state.automatic_observation_paused_at is not None
        assert state.failure_streak == 3
        assert state.next_observation_at is None
    finally:
        session.close()


def test_environment_local_observation_does_not_touch_cloud_sources(tmp_path):
    session, source = _sync_session()
    try:
        metadata_path = tmp_path / "metadata.json"
        metadata_path.write_text(
            '{"connections": [], "dataflows": [], "schema_hints": []}',
            encoding="utf-8",
        )
        source.source_kind = "metadata"
        source.uri = str(metadata_path)
        cloud = EnvironmentSource(
            environment_id=source.environment_id,
            source_kind="logs",
            uri="s3://private-bucket/logs",
            storage_provider="s3",
            storage_auth_mode="ambient",
        )
        session.add(cloud)
        session.flush()
        reset_observation(session, source.id)
        reset_observation(session, cloud.id)
        session.commit()

        result = observe_environment_local_sources(session, source.environment_id)

        assert result["total"] == 1
        assert result["observed"] == 1
        assert result["changed"] == 1
        assert result["failed"] == 0
        status = source_sync_status(session, source)
        assert status["observation"]["checked_at"] is not None
        assert status["observation"]["next_check_at"] is None
        cloud_state = session.get(SourceObservation, cloud.id)
        assert cloud_state is not None
        assert cloud_state.last_attempted_at is None
    finally:
        session.close()


def test_database_rejects_second_running_job_for_same_source():
    session, source = _sync_session()
    try:
        begin_sync_job(session, source, "manual_refresh")

        with pytest.raises(SyncJobOverlapError, match="already running"):
            begin_sync_job(session, source, "scheduled_refresh")

        assert session.scalar(
            select(func.count(SyncJob.id)).where(
                SyncJob.source_id == source.id,
                SyncJob.status == "running",
            )
        ) == 1
    finally:
        session.close()


def test_sources_workspace_query_count_is_constant_with_source_count():
    session, source = _sync_session()
    engine = session.get_bind()

    def select_count() -> int:
        statements: list[str] = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", capture)
        try:
            session.expire_all()
            workspace.sources_workspace(session, source.environment_id)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        return len(statements)

    try:
        one_source_queries = select_count()
        session.add_all(
            [
                EnvironmentSource(
                    environment_id=source.environment_id,
                    source_kind=("metadata", "code", "logs")[index % 3],
                    uri=f"source-{index}",
                    storage_provider="local",
                )
                for index in range(12)
            ]
        )
        session.commit()

        many_source_queries = select_count()

        assert one_source_queries == many_source_queries
        assert many_source_queries <= 7  # One bulk admission-summary query for all Log sources.
    finally:
        session.close()


def test_sources_workspace_views_preserve_statuses_and_dependency_versions():
    session, local_logs = _sync_session()
    try:
        now = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)
        local_logs.updated_at = now
        cloud_logs = EnvironmentSource(
            environment_id=local_logs.environment_id,
            source_kind="logs",
            uri="s3://fixture/logs",
            storage_provider="s3",
            storage_auth_mode="ambient",
            source_config_json='{"check":true}',
            updated_at=now,
        )
        metadata = EnvironmentSource(
            environment_id=local_logs.environment_id,
            source_kind="metadata",
            uri="metadata/fixture.json",
            updated_at=now,
        )
        session.add_all([cloud_logs, metadata])
        session.flush()
        cloud_due = now + timedelta(minutes=10)
        session.add_all([
            SourceObservation(source_id=local_logs.id, next_observation_at=now),
            SourceObservation(
                source_id=cloud_logs.id,
                last_outcome="unchanged",
                next_observation_at=cloud_due,
                pending_changes=False,
            ),
            LogFileManifest(
                source_id=cloud_logs.id,
                file_uri="s3://fixture/logs/fixture.jsonl",
                file_kind="job",
                revision_json='{"mtime_ns": 1784635200000000000, "size": 4}',
                status="ready",
                last_seen_at=now,
            ),
            SyncJob(
                environment_id=cloud_logs.environment_id,
                source_id=cloud_logs.id,
                source_kind="logs",
                job_type="manual_refresh",
                status="succeeded",
                result_json='{"rows":101}',
                started_at=now,
                completed_at=now,
            ),
        ])
        session.commit()
        session.expire_all()

        full = workspace.sources_workspace(session, local_logs.environment_id)
        summary = workspace.sources_workspace_log_summary(session, local_logs.environment_id)
        assert summary.keys() == full.keys()
        assert summary["schema_version"] == full["schema_version"] == "sources-workspace.v1"
        assert [source["id"] for source in full["metadata_sources"]] == [metadata.id]
        assert summary["metadata_sources"] == summary["sql_sources"] == summary["code_artifacts"] == []
        assert [source["id"] for source in full["log_sources"]] == [local_logs.id, cloud_logs.id]
        assert summary["log_sources"] == full["log_sources"]
        assert full["earliest_cloud_due_at"] == summary["earliest_cloud_due_at"] == cloud_due
        assert [status["source_id"] for status in full["statuses"]] == [
            local_logs.id, cloud_logs.id, metadata.id,
        ]
        assert [status["freshness"]["state"] for status in full["statuses"]] == [
            "not_synced", "current", "not_synced",
        ]
        assert full["statuses"][1]["sync_execution"]["result"] == {"rows": 101}
        compact_statuses = []
        for status in full["statuses"][:2]:
            compact = {**status, "sync_execution": dict(status["sync_execution"])}
            del compact["sync_execution"]["result"]
            compact_statuses.append(compact)
        assert summary["statuses"] == compact_statuses

        def source_versions(sources):
            return [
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
                for source in sources
            ]

        versions = source_versions([local_logs, cloud_logs, metadata])
        expected_payloads = [
            {"sources": versions, "statuses": full["statuses"]},
            {"view": "logs-summary", "sources": versions[:2], "statuses": compact_statuses},
        ]
        for view, payload in zip((full, summary), expected_payloads, strict=True):
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
            assert view["dependency_version"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    finally:
        session.close()


def test_running_job_index_migration_closes_older_duplicates():
    session, source = _sync_session()
    engine = session.get_bind()
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX uq_sync_jobs_running_source"))
        session.add_all([
            SyncJob(
                environment_id=source.environment_id,
                source_id=source.id,
                source_kind="logs",
                job_type="manual_refresh",
                status="running",
                started_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
            ),
            SyncJob(
                environment_id=source.environment_id,
                source_id=source.id,
                source_kind="logs",
                job_type="scheduled_refresh",
                status="running",
                started_at=datetime(2026, 7, 2, tzinfo=timezone.utc),
            ),
        ])
        session.commit()

        _ensure_sync_job_running_index(engine)
        session.expire_all()

        jobs = list(session.scalars(select(SyncJob).order_by(SyncJob.started_at)))
        assert [job.status for job in jobs] == ["failed", "running"]
        assert any(
            index["name"] == "uq_sync_jobs_running_source" and index["unique"]
            for index in inspect(engine).get_indexes("sync_jobs")
        )
    finally:
        session.close()


def _sync_session(
    *,
    storage_provider: str = "local",
    source_kind: str = "logs",
) -> tuple[Session, EnvironmentSource]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine, expire_on_commit=False)
    project = Project(name="scheduler")
    session.add(project)
    session.flush()
    environment = Environment(project_id=project.id, name="dev")
    session.add(environment)
    session.flush()
    source = EnvironmentSource(
        environment_id=environment.id,
        source_kind=source_kind,
        uri="logs",
        storage_provider=storage_provider,
    )
    session.add(source)
    session.commit()
    return session, source
