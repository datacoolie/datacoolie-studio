from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from datacoolie_studio.domains.analytics import access, cache_state, publication, schema
from datacoolie_studio.domains.analytics_upgrade.recovery import analytics_swap_completed
from tests.support.monitoring_fixture import build_analytics_fixture


def test_successful_swap_retains_closed_old_database_and_hash(tmp_path):
    live, candidate = tmp_path / "analytics.duckdb", tmp_path / "analytics.candidate.duckdb"
    with duckdb.connect(str(live)) as conn:
        conn.execute("CREATE TABLE evidence AS SELECT 'old' AS value")
    build_analytics_fixture(candidate, source_ids=[7], dataflow_rows=10)
    publication.validate_analytics_candidate(candidate, [7])
    original = live.read_bytes()
    retained = access.swap_candidate(candidate, live)
    assert retained
    backup = Path(retained["path"])
    assert backup.read_bytes() == original
    assert hashlib.sha256(original).hexdigest() == retained["sha256"]
    with duckdb.connect(str(live)) as conn:
        assert conn.execute(f"SELECT count(*) FROM {schema.DATAFLOW_TABLE}").fetchone() == (10,)
    # Recovery proof uses an isolated restored copy, not the active user cache.
    restored = tmp_path / "restored.duckdb"
    restored.write_bytes(backup.read_bytes())
    with duckdb.connect(str(restored)) as conn:
        assert conn.execute("SELECT value FROM evidence").fetchone()[0] == "old"


def test_rollback_evidence_commit_failure_keeps_live_cache(tmp_path):
    live, candidate = tmp_path / "live.duckdb", tmp_path / "candidate.duckdb"
    for path, value in ((live, "old"), (candidate, "new")):
        with duckdb.connect(str(path)) as conn:
            conn.execute("CREATE TABLE evidence AS SELECT ? AS value", [value])
    def reject_recording(evidence):
        assert Path(evidence["path"]).is_file()
        with duckdb.connect(str(live)) as conn:
            assert conn.execute("SELECT value FROM evidence").fetchone() == ("old",)
        raise RuntimeError("control commit failed")
    with pytest.raises(RuntimeError, match="control commit"):
        access.swap_candidate(candidate, live, on_rollback_retained=reject_recording)
    assert candidate.is_file()
    with duckdb.connect(str(live)) as conn:
        assert conn.execute("SELECT value FROM evidence").fetchone() == ("old",)


def test_candidate_publication_id_failure_keeps_live_cache_and_rollback(studio_paths, monkeypatch):
    live = studio_paths.analytics_path
    candidate = access.candidate_path(live)
    build_analytics_fixture(live, source_ids=[7], dataflow_rows=5)
    build_analytics_fixture(candidate, source_ids=[7], dataflow_rows=10)
    publication.validate_analytics_candidate(candidate, [7])
    old_token = access.materialization_token([7])
    retained = []

    def fail_publication_id(_conn):
        raise RuntimeError("publication ID write failed")

    with monkeypatch.context() as patch:
        patch.setattr(cache_state, "assign_candidate_publication_id", fail_publication_id)
        with pytest.raises(RuntimeError, match="publication ID write failed"):
            access.swap_candidate(candidate, live, on_rollback_retained=retained.append)

    assert candidate.is_file()
    assert access.materialization_token([7]) == old_token
    rollback, = retained
    assert hashlib.sha256(Path(rollback["path"]).read_bytes()).hexdigest() == rollback["sha256"]
    upgrade = SimpleNamespace(state="publishing", candidate_path=str(candidate))
    assert not analytics_swap_completed(live, upgrade)

    access.swap_candidate(candidate, live)
    assert access.materialization_token([7]) != old_token
    assert analytics_swap_completed(live, upgrade)
