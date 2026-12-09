"""Matched Environment Context and System Log scale diagnostics."""

import argparse
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import process_time

from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from datacoolie_studio.db.models import Environment, EnvironmentSource, LogFileManifest, Project
from datacoolie_studio.db.session import create_session, init_db
from datacoolie_studio.domains.logs.file_state import revision_json
from datacoolie_studio.domains.logs.system_logs import system_log_records
from datacoolie_studio.domains.storage.adapters import LocalStorageAdapter
from datacoolie_studio.main import app
from scripts.benchmarks.registry_queries import _ResourceSampler
from tests.support.monitoring_performance import benchmark_call
from tests.support.v6_records import native_record

STAMP = datetime(2026, 10, 10, tzinfo=timezone.utc)
JOB = "job-large"
SESSION_ID = "benchmark"

def seed(root: Path, scale: int) -> None:
    root.mkdir(parents=True)
    init_db()
    with create_session() as session:
        project = Project(name="Closure")
        session.add(project)
        session.flush()
        environment = Environment(project_id=project.id, name="dev")
        session.add(environment)
        session.flush()
        source = EnvironmentSource(environment_id=environment.id, source_kind="logs", uri=str(root), storage_provider="local")
        session.add(source)
        session.flush()
        for start in range(0, scale, 10000):
            session.execute(insert(LogFileManifest), [
                dict(source_id=source.id, file_uri=f"benchmark://context/part-{i}.jsonl",
                     file_kind="dataflow_json", status="ok", row_count=i % 3 + 1,
                     revision_json=json.dumps({"size": i + 100, "mtime_ns": 1760000000000000000 + i}),
                     first_seen_at=STAMP, last_seen_at=STAMP)
                for i in range(start, min(scale, start + 10000))
            ])
        template = native_record({"_type": "system_log", "job_id": JOB, "log_session_id": SESSION_ID,
                                  "level": "INFO", "logger": "benchmark"})
        files = 1 if scale == 100000 else 10
        for part in range(files):
            path = root / f"system_20261010_000000_1_0_{JOB}_part_{part + 1:08d}.json"
            with path.open("w", encoding="utf-8", newline="\n") as handle:
                for i in range(part * (scale // files), (part + 1) * (scale // files)):
                    rank = (i * 7919) % scale
                    handle.write(json.dumps({
                        **template, "ts": (STAMP + timedelta(seconds=rank // 3)).isoformat(),
                        "msg": f"event {i:06d} " + "x" * 96,
                    }, separators=(",", ":")) + "\n")
            revision = LocalStorageAdapter().stat(str(path))
            session.add(LogFileManifest(
                source_id=source.id, file_uri=revision.canonical_uri, file_kind="system_json",
                revision_json=revision_json(revision), filename_job_id=JOB, log_session_id=SESSION_ID,
                log_timestamp=STAMP, row_count=scale // files, status="ok",
            ))
        session.commit()

def measure(root: Path, scale: int) -> dict:
    import psutil
    process = psutil.Process()
    def sample(fn, samples):
        io = process.io_counters()
        cpu = process_time()
        with _ResourceSampler(root / "cache") as resources:
            receipt = benchmark_call(fn, samples=samples, warmups=0)
        io_end = process.io_counters()
        receipt.update(cpu_ms=(process_time() - cpu) * 1000,
                       read_bytes=io_end.read_bytes - io.read_bytes,
                       write_bytes=io_end.write_bytes - io.write_bytes, resources=resources.result())
        return receipt

    out = {"scale": scale, "source_module": str(Path(system_log_records.__code__.co_filename).resolve())}
    # Skip lifespan to keep scheduler activity out of measurement.
    with create_session() as session:
        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 10000))
        def context():
            response = client.get("/api/v1/environments/1/context")
            response.raise_for_status()
            return response
        def describe(payload):
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            return {"sha256": hashlib.sha256(encoded).hexdigest(), "payload_bytes": len(encoded)}
        out["context"] = sample(context, 8 if scale < 1000000 else 4)
        content = context().json()
        content.pop("checked_at")
        out["context"].update(describe(content))
        client.close()
        source = session.scalars(select(EnvironmentSource)).one()
        for offset in [0, scale // 2]:
            def system_log():
                return system_log_records(session, [source], job_id=JOB, log_session_id=SESSION_ID,
                                          log_session_scope="exact", limit=100, offset=offset)
            out[f"system_log_{offset}"] = sample(system_log, 8 if scale < 1000000 else 3)
            page = system_log()
            assert page["total"] == scale and len(page["records"]) == 100 and not page["errors"], page["errors"]
            out[f"system_log_{offset}"].update(describe(page))
    return out

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seed", "measure"])
    parser.add_argument("scale", type=int, choices=[10000, 100000, 1000000])
    parser.add_argument("scratch", type=Path, help="Root for disposable synthetic fixtures")
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    if args.action == "measure" and args.receipt is None:
        parser.error("--receipt is required for measure")

    root = args.scratch.resolve() / f"fixture-{args.scale}"
    os.environ["DATACOOLIE_STUDIO_DATA_DIR"] = str(root)
    os.environ.pop("DATACOOLIE_STUDIO_DATABASE_URL", None)
    os.environ.pop("DATACOOLIE_STUDIO_RESULT_CACHE_URL", None)
    if args.action == "seed":
        seed(root, args.scale)
    else:
        args.receipt.write_text(json.dumps(measure(root, args.scale), indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
