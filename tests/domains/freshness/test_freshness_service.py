import hashlib
import json
from datetime import datetime, timezone

from datacoolie_studio.db.models import EnvironmentSource, LogFileManifest
from datacoolie_studio.db.session import create_session
from datacoolie_studio.domains.freshness import service
from datacoolie_studio.domains.freshness.service import _revision_modified_at


def test_revision_modified_at_accepts_legacy_millisecond_directory_mtime() -> None:
    modified = datetime(2026, 9, 1, 12, 30, tzinfo=timezone.utc)

    actual = _revision_modified_at(
        {
            "object_type": "directory",
            "max_mtime_ns": int(modified.timestamp() * 1000),
        }
    )

    assert actual == modified


def test_context_keeps_the_operations_digest_across_batches_and_empty_sources(
    studio_project_factory, monkeypatch,
):
    project = studio_project_factory()
    monkeypatch.setattr(service, "_MANIFEST_BATCH_SIZE", 2)
    last_seen = datetime(2026, 10, 10)

    with create_session() as session:
        sources = [
            EnvironmentSource(
                environment_id=project.environment_id, source_kind="logs", uri=f"benchmark://{number}",
            )
            for number in range(3)
        ]
        session.add_all(sources)
        session.flush()
        for source in (sources[0], sources[2]):
            session.add_all([
                LogFileManifest(
                    source_id=source.id, file_uri=f"{source.uri}/part-{number}.jsonl",
                    revision_json='{"size":10,"mtime_ns":1760000000000000000}',
                    file_kind="dataflow_json", status="ok", row_count=1,
                    first_seen_at=last_seen, last_seen_at=last_seen,
                )
                for number in range(3)
            ])
        session.commit()
        rows = session.query(LogFileManifest).order_by(LogFileManifest.id).all()
        old_payload = [
            {
                "source_id": source.id,
                "revision": None,
                "status": None,
                "pending_changes": None,
                "manifests": [
                    (row.id, row.revision_json, row.row_count, row.status, row.last_seen_at)
                    for row in rows
                    if row.source_id == source.id
                ],
            }
            for source in sources
        ]
        encoded = json.dumps(
            {"version": 1, "payload": old_payload}, sort_keys=True, separators=(",", ":"), default=str,
        ).encode("utf-8")

        context = service.environment_context(session, project.environment_id)
        assert context["versions"]["operations"] == hashlib.sha256(encoded).hexdigest()
        assert context["freshness"]["logs"]["cache_synced_at"].date() == last_seen.date()

        rows[-1].row_count = 2
        session.commit()
        updated = service.environment_context(session, project.environment_id)
        assert updated["versions"]["operations"] != context["versions"]["operations"]
