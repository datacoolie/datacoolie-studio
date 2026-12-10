from __future__ import annotations

import asyncio
import re
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from datacoolie_studio import main
from datacoolie_studio.main import app, spa_fallback
from tests.support.paths import REPOSITORY_ROOT


def test_spa_root_deep_link_and_root_asset_are_served_from_static_package():
    client = TestClient(app)

    root = client.get("/")
    deep_link = client.get("/projects/1/environments/2/monitoring")
    favicon = client.get("/favicon.png")

    assert root.status_code == 200
    assert root.headers["content-type"].startswith("text/html")
    assert root.headers["cache-control"] == "no-cache"
    assert deep_link.status_code == 200
    assert deep_link.content == root.content
    assert deep_link.headers["cache-control"] == "no-cache"
    assert favicon.status_code == 200
    assert favicon.headers["content-type"] == "image/png"
    assert favicon.headers["cache-control"] == "no-cache"
    assert favicon.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_vite_assets_are_immutable_including_conditional_responses():
    client = TestClient(app)
    index = client.get("/").text
    asset = re.search(r'src="(/assets/[^"]+\.js)"', index)
    assert asset is not None
    path = asset.group(1)

    served = client.get(path)
    assert served.status_code == 200
    assert served.headers["cache-control"] == "public, max-age=31536000, immutable"

    unchanged = client.get(path, headers={"If-None-Match": served.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == served.headers["cache-control"]

    missing = client.get("/assets/missing-AbCd0123.js")
    assert missing.status_code == 404
    assert "cache-control" not in missing.headers
    assert "cache-control" not in client.get("/health").headers


@pytest.mark.parametrize("cancel_lifespan", [False, True])
def test_lifespan_drains_inflight_work_before_releasing_ownership(monkeypatch, cancel_lifespan):
    async def scenario():
        loop = asyncio.get_running_loop()
        thread_started = asyncio.Event()
        thread_release = Event()
        leave_lifespan = asyncio.Event()
        stopped = asyncio.Event()
        events = []

        @contextmanager
        def ownership():
            try:
                yield
            finally:
                events.append("ownership released")

        async def scheduler(stop_event):
            await stop_event.wait()
            stopped.set()
            if not cancel_lifespan:
                raise RuntimeError("scheduler failed")

        def work():
            loop.call_soon_threadsafe(thread_started.set)
            assert thread_release.wait(timeout=5)
            events.append("thread completed")

        async def upgrade(_stop_event):
            await asyncio.to_thread(work)

        monkeypatch.setattr(main, "analytics_process_ownership", ownership)
        monkeypatch.setattr(main, "init_db", lambda: None)
        monkeypatch.setattr(main, "create_session", lambda: SimpleNamespace(close=lambda: None))
        monkeypatch.setattr(main, "reconcile_metadata_write_operations", lambda _: {"errors": []})
        monkeypatch.setattr(main, "cleanup_orphaned_metadata_artifacts", lambda _: None)
        monkeypatch.setattr(main, "reconcile_orphaned_sync_jobs", lambda _: None)
        monkeypatch.setattr(main, "reconcile_orphaned_analytics_cache", lambda _: None)
        monkeypatch.setattr(main, "cleanup_orphaned_staging", lambda: {"errors": []})
        monkeypatch.setattr(main, "scheduler_loop", scheduler)
        monkeypatch.setattr(main, "analytics_upgrade_loop", upgrade)

        async def run_lifespan():
            async with main.lifespan(app):
                await leave_lifespan.wait()

        lifespan_task = asyncio.create_task(run_lifespan())
        try:
            await asyncio.wait_for(thread_started.wait(), timeout=5)
            leave_lifespan.set()
            await asyncio.wait_for(stopped.wait(), timeout=5)
            if cancel_lifespan:
                lifespan_task.cancel()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(lifespan_task), timeout=0.02)
            assert not events
        finally:
            thread_release.set()

        if cancel_lifespan:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(lifespan_task, timeout=5)
        else:
            with pytest.raises(RuntimeError, match="scheduler failed"):
                await asyncio.wait_for(lifespan_task, timeout=5)
        assert events == ["thread completed", "ownership released"]

    asyncio.run(scenario())


def test_unknown_api_path_does_not_fall_through_to_spa():
    response = TestClient(app).get("/api/does-not-exist")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not found"}


@pytest.mark.parametrize("host", ["untrusted.example", "localhost:65536", "[invalid]", "localhost, localhost"])
def test_local_http_rejects_untrusted_or_invalid_host(host):
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    assert client.get("/health", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("base_url", ["http://localhost", "http://[::1]:8765", "http://192.0.2.1:8765"])
def test_local_http_accepts_direct_listener_authorities(base_url):
    async def get_health():
        # Starlette's synchronous test transport splits IPv6 authorities on
        # their first colon. HTTPX supplies the real bracketed Host header.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client:
            return await client.get("/health")

    assert asyncio.run(get_health()).status_code == 200


@pytest.mark.parametrize("headers", [
    {"Origin": "http://127.0.0.1:4123"},
    {"Origin": "null"},
    {"Origin": "http://127.0.0.1:8765/"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "cross-site"},
    [("Origin", "http://127.0.0.1:8765"), ("Origin", "http://other.example")],
    [("Host", "127.0.0.1:8765"), ("Host", "other.example")],
])
def test_local_http_rejected_mutations_leave_workspace_unchanged(studio_paths, headers):
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/v1/projects", headers=headers, json={"name": "blocked"})
        assert response.status_code == (400 if isinstance(headers, list) and headers[0][0] == "Host" else 403)
        assert client.get("/api/v1/projects").json() == []


@pytest.mark.parametrize("headers", [
    {},
    {"Origin": "http://127.0.0.1:80"},
    {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "cross-site"},
])
def test_local_http_allows_native_same_origin_and_vite_mutations(studio_paths, headers):
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post("/api/v1/projects", headers=headers, json={"name": "allowed"})
        assert response.status_code == 200
        assert [project["name"] for project in client.get("/api/v1/projects").json()] == ["allowed"]


@pytest.mark.parametrize(
    "path",
    [
        "/%2e%2e/%2e%2e/%2e%2e/pyproject.toml",
        "/%2E%2E/%2E%2E/%2E%2E/pyproject.toml",
        "/..%2F..%2F..%2Fpyproject.toml",
        "/%2e%2e%2f%2e%2e%2f%2e%2e%2fpyproject.toml",
        "/%2e%2e%5c%2e%2e%5c%2e%2e%5cpyproject.toml",
        "/C:%5CWindows%5Cwin.ini",
        "/%5C%5Clocalhost%5Cc$%5CWindows%5Cwin.ini",
    ],
)
def test_encoded_static_traversal_is_rejected(path: str):
    response = TestClient(app).get(path)

    assert response.status_code == 404
    assert b"[build-system]" not in response.content


@pytest.mark.parametrize(
    "path",
    [
        "../../../pyproject.toml",
        "../main.py",
        r"..\..\..\pyproject.toml",
        r"C:\Windows\win.ini",
        r"\\localhost\c$\Windows\win.ini",
    ],
)
def test_spa_fallback_rejects_non_http_normalized_traversal(path: str):
    with pytest.raises(HTTPException) as error:
        spa_fallback(path)

    assert error.value.status_code == 404


def test_spa_fallback_never_serves_an_existing_file_outside_static_root():
    repository_config = REPOSITORY_ROOT / "pyproject.toml"

    assert repository_config.is_file()
    with pytest.raises(HTTPException) as error:
        spa_fallback("../../../pyproject.toml")

    assert error.value.status_code == 404
