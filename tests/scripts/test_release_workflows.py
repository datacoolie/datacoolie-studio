from __future__ import annotations

import json
import os
import subprocess
import sys
from hashlib import sha256

import pytest
import yaml

from tests.support.paths import REPOSITORY_ROOT


def workflow(name: str) -> dict:
    return yaml.load(
        (REPOSITORY_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def test_tag_publication_requires_the_same_run_verification_artifact():
    release = workflow("release.yml")
    ci = workflow("ci.yml")
    publisher = workflow("publish-pypi.yml")

    assert release["on"]["workflow_call"]["inputs"]["tag"]["required"] == "true"
    assert "workflow_call" in ci["on"]
    assert "tags" not in ci["on"]["push"]
    assert "workflow_call" not in publisher["on"]
    assert publisher["on"]["push"] == {"tags": ["v*"]}
    assert publisher["on"]["workflow_dispatch"]["inputs"]["tag"]["required"] == "true"
    assert publisher["jobs"]["verify"]["uses"] == "./.github/workflows/ci.yml"
    assert publisher["jobs"]["verify"]["if"] == "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
    assert publisher["jobs"]["publish"]["needs"] == "verify"
    assert publisher["jobs"]["github-release"]["needs"] == "publish"
    assert publisher["jobs"]["github-release"]["uses"] == "./.github/workflows/release.yml"
    assert publisher["concurrency"]["group"] == "publish-pypi-${{ inputs.tag || github.ref_name }}"
    assert publisher["concurrency"]["cancel-in-progress"] == "false"

    upload = next(
        step for step in ci["jobs"]["release"]["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    download = next(
        step for step in publisher["jobs"]["publish"]["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    )
    assert upload["with"]["name"] == download["with"]["name"] == "python-distributions"
    assert download["with"]["path"] == "dist"
    assert "run-id" not in download["with"]
    assert "repository" not in download["with"]
    assert publisher["jobs"]["verify"]["with"]["ref"] == "${{ inputs.tag || github.ref }}"
    checkout = publisher["jobs"]["publish"]["steps"][0]
    assert checkout["with"]["ref"] == publisher["jobs"]["verify"]["with"]["ref"]
    assert ci["jobs"]["release"]["steps"][0]["with"]["ref"] == "${{ inputs.ref || github.ref }}"
    assert ci["jobs"]["release"]["steps"][0]["id"] == "source"
    assert ci["jobs"]["release"]["outputs"]["verified_commit"] == "${{ steps.source.outputs.commit }}"
    assert ci["on"]["workflow_call"]["outputs"]["verified_commit"]["value"] == "${{ jobs.release.outputs.verified_commit }}"
    github_steps = release["jobs"]["github-release"]["steps"]
    github_download = next(step for step in github_steps if step.get("uses", "").startswith("actions/download-artifact@"))
    assert github_download["with"] == download["with"]
    assert github_steps[0]["with"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    assert github_steps.index(github_download) < github_steps.index(github_steps[-1])
    assert github_steps[-1]["run"] == "python scripts/publish_github_release.py"
    assert github_steps[-1]["env"]["STUDIO_DISTRIBUTION_DIGESTS"] == "${{ inputs.distribution_digests }}"
    assert github_steps[-1]["env"]["STUDIO_RELEASE_COMMIT"] == "${{ inputs.release_commit }}"
    assert publisher["jobs"]["github-release"]["with"] == {
        "tag": "${{ inputs.tag || github.ref_name }}",
        "release_commit": "${{ needs.publish.outputs.release_commit }}",
        "distribution_digests": "${{ needs.publish.outputs.distribution_digests }}",
    }
    assert publisher["jobs"]["publish"]["outputs"] == {
        "release_commit": "${{ steps.release_source.outputs.commit }}",
        "distribution_digests": "${{ steps.distributions.outputs.digests }}",
    }
    assert publisher["jobs"]["publish"]["environment"]["name"] == "pypi"
    assert publisher["jobs"]["publish"]["permissions"]["id-token"] == "write"


def test_ci_installs_locked_dependencies_and_keeps_release_checks():
    ci = workflow("ci.yml")
    commands = "\n".join(step.get("run", "") for step in ci["jobs"]["release"]["steps"])
    assert "uv sync --locked --all-extras" in commands
    assert "uv run --no-sync python scripts/verify.py" in commands
    assert "pip install --upgrade" not in commands
    assert "npm ci" in commands
    assert "npm run test:lifecycle" in commands


def test_ci_uses_a_locked_platform_smoke_matrix():
    smoke = workflow("ci.yml")["jobs"]["platform-smoke"]
    assert smoke["if"] == "${{ inputs.ref == '' }}"
    assert smoke["strategy"]["matrix"] == {
        "os": ["ubuntu-24.04", "windows-2025", "macos-15"],
        "python": ["3.11", "3.12"],
        "exclude": [{"os": "ubuntu-24.04", "python": "3.11"}],
    }
    commands = "\n".join(step.get("run", "") for step in smoke["steps"])
    assert "uv sync --locked --extra dev" in commands
    assert "uv run --no-sync python -m pytest" in commands
    assert "scripts/verify.py release" not in commands


def test_ci_runs_backend_once_on_python_311_and_keeps_full_release_scope(script_module_loader):
    ci = workflow("ci.yml")
    assert set(ci["jobs"]) == {"release", "platform-smoke"}
    job = ci["jobs"]["release"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert "strategy" not in job
    steps = job["steps"]
    python = next(step for step in steps if step.get("uses", "").startswith("actions/setup-python@"))
    assert python["with"]["python-version"] == "3.11"
    verification = next(step for step in steps if "scripts/verify.py" in step.get("run", ""))
    assert verification["run"] == "python -m uv run --no-sync python scripts/verify.py release"
    verify = script_module_loader("scripts/verify.py", "studio_ci_verify")
    release_plan = verify.command_plan("release", python="python", npm="npm")
    backend_plan = verify.command_plan("backend", python="python")
    assert release_plan[:len(backend_plan)] == backend_plan
    assert [command.label for command in release_plan].count("Backend deterministic suite") == 1
    assert {command.label for command in release_plan} == {
        "Backend lint", "Backend deterministic suite", "OpenAPI contract", "Generated API types",
        "Frontend suite", "Frontend production build", "Frontend dependency audit",
        "Python lock and dependency audit", "Build distributions", "Check distributions",
        "Smoke-test the built wheel",
    }
    lifecycle = next(step for step in steps if "npm run test:lifecycle" in step.get("run", ""))
    browser = next(step for step in steps if "playwright install" in step.get("run", ""))
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert steps.index(verification) < steps.index(browser) < steps.index(lifecycle) < steps.index(upload)
    assert not any(step.get("continue-on-error") == "true" for step in steps)


def test_publisher_checks_version_and_does_not_rebuild_verified_artifacts():
    publisher = workflow("publish-pypi.yml")
    steps = publisher["jobs"]["publish"]["steps"]
    version_index = next(i for i, step in enumerate(steps) if "tomllib" in step.get("run", ""))
    publish_index = next(
        i for i, step in enumerate(steps)
        if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
    )
    assert version_index < publish_index
    commands = "\n".join(step.get("run", "") for step in steps)
    assert 'expected_tag = f"v{version}"' in commands
    assert 'refs/tags/{actual_tag}^{{commit}}' in commands
    assert '"--is-ancestor", head, "origin/main"' in commands
    assert 'f"datacoolie_studio-{version}-py3-none-any.whl"' in commands
    assert 'f"datacoolie_studio-{version}.tar.gz"' in commands
    assert "python -m build" not in commands
    assert "scripts/verify.py release" not in commands


@pytest.mark.parametrize("failure", [None, "unstable", "version", "checkout", "verified_checkout", "ancestry"])
def test_release_guard_uses_requested_tag_during_main_dispatch(tmp_path, failure):
    steps = workflow("publish-pypi.yml")["jobs"]["publish"]["steps"]
    guard = next(step for step in steps if step.get("name") == "Verify release tag matches package version")
    assert guard["env"] == {
        "STUDIO_RELEASE_TAG": "${{ inputs.tag || github.ref_name }}",
        "STUDIO_VERIFIED_COMMIT": "${{ needs.verify.outputs.verified_commit }}",
    }
    script = guard["run"].removeprefix("python - <<'PY'\n").removesuffix("PY\n")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "--initial-branch=main")
    git("config", "user.name", "Release guard test")
    git("config", "user.email", "release-test@example.invalid")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.2.1"\n', encoding="utf-8")
    git("add", "pyproject.toml")
    git("commit", "-m", "Release fixture")
    commit = git("rev-parse", "HEAD")
    tag = "v0.2.1" if failure not in {"unstable", "version"} else {"unstable": "main", "version": "v0.2.0"}[failure]
    git("tag", "-a", tag, "-m", "Release fixture")
    git("update-ref", "refs/remotes/origin/main", commit)
    if failure in {"checkout", "ancestry"}:
        git("commit", "--allow-empty", "-m", "Unpublished change")
        if failure == "ancestry":
            git("tag", "-d", tag)
            git("tag", "-a", tag, "-m", "Not on origin/main")
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "GITHUB_REF_NAME": "main", "STUDIO_RELEASE_TAG": tag,
             "STUDIO_VERIFIED_COMMIT": "a" * 40 if failure == "verified_checkout" else git("rev-parse", "HEAD"),
             "GITHUB_OUTPUT": str(tmp_path / "output")},
    )
    assert (result.returncode == 0) == (failure is None), result.stdout + result.stderr
    if failure is None:
        assert (tmp_path / "output").read_text().strip() == f"commit={commit}"


def test_pypi_job_records_the_sha256_of_the_files_it_uploads(tmp_path):
    steps = workflow("publish-pypi.yml")["jobs"]["publish"]["steps"]
    check = next(step for step in steps if step.get("id") == "distributions")
    assert steps.index(check) < next(i for i, step in enumerate(steps) if step.get("name") == "Publish to PyPI")
    source = check["run"].removeprefix("python - <<'PY'\n").removesuffix("PY\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.2.3"\n', encoding="utf-8")
    dist = tmp_path / "dist"
    dist.mkdir()
    for name, data in DISTRIBUTIONS.items():
        (dist / name).write_bytes(data)
    output = tmp_path / "output"
    subprocess.run(
        [sys.executable, "-c", source], cwd=tmp_path, check=True,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
    )
    assert json.loads(output.read_text().strip().removeprefix("digests=")) == DIGESTS


TAG = "v0.2.3"
COMMIT = "a" * 40
REPO = "owner/project"
RELEASES = f"repos/{REPO}/releases"
RELEASE = RELEASES + "/42"
UPLOAD = "https://uploads.github.com/repos/owner/project/releases/42/assets"
WHEEL = "datacoolie_studio-0.2.3-py3-none-any.whl"
SDIST = "datacoolie_studio-0.2.3.tar.gz"
DISTRIBUTIONS = {WHEEL: b"verified wheel", SDIST: b"verified sdist"}
DIGESTS = {name: "sha256:" + sha256(data).hexdigest() for name, data in DISTRIBUTIONS.items()}


@pytest.fixture
def github_release(script_module_loader, tmp_path, monkeypatch):
    from pathlib import Path
    from urllib.parse import parse_qs, urlsplit

    module = script_module_loader("scripts/publish_github_release.py", "studio_github_release")
    release = {
        "id": 42,
        "tag_name": TAG,
        "draft": True,
        "body": "Owner release notes",
        "upload_url": UPLOAD + "{?name,label}",
        "html_url": "https://github.com/owner/project/releases/tag/v0.2.3",
    }
    assets = {
        WHEEL: {"id": 21, "name": WHEEL, "state": "uploaded", "digest": "sha256:" + "0" * 64},
        SDIST: {"id": 22, "name": SDIST, "state": "uploaded", "digest": DIGESTS[SDIST]},
        "notes.txt": {"id": 23, "name": "notes.txt", "state": "uploaded"},
    }
    requests = []
    states = {"release_exists": True, "corrupt_upload": False, "fail_upload": False}

    def api(endpoint, *options, method="GET", payload=None):
        requests.append((method, endpoint))
        if endpoint.startswith(UPLOAD) and method == "POST":
            if states["fail_upload"]:
                raise subprocess.CalledProcessError(1, "upload")
            name = parse_qs(urlsplit(endpoint).query)["name"][0]
            uploaded = Path(options[options.index("--input") + 1]).read_bytes()
            assert uploaded == DISTRIBUTIONS[name]
            digest = "sha256:" + sha256(uploaded).hexdigest()
            assets[name] = {
                "id": 24 + len(requests), "name": name, "state": "uploaded",
                "digest": None if states["corrupt_upload"] else digest,
            }
            return assets[name].copy()
        if method == "DELETE":
            assert release["draft"] and endpoint == RELEASES + "/assets/21"
            del assets[WHEEL]
            return None
        if endpoint == RELEASES + "?per_page=100":
            assert options == ("--paginate", "--slurp")
            return [[{"id": 1, "tag_name": "v0.2.2"}], [release.copy()]] if states["release_exists"] else [[]]
        if endpoint == RELEASES and method == "POST":
            assert payload["draft"] and payload["tag_name"] == TAG
            assert payload["generate_release_notes"] and payload["target_commitish"] == COMMIT
            states["release_exists"] = True
            return release.copy()
        if endpoint == RELEASE + "/assets?per_page=100":
            assert options == ("--paginate", "--slurp")
            return [[asset.copy()] for asset in assets.values()]
        if endpoint == RELEASE and method == "GET":
            if states.get("publish_after_listing"):
                release["draft"] = False
            return release.copy()
        if endpoint == RELEASE and method == "PATCH":
            assert payload["draft"] is False and payload["make_latest"] == "true"
            release.update(payload)
            return release.copy()
        raise AssertionError((endpoint, options, method, payload))

    def tag_ref(*args, **kwargs):
        return f"{'b' * 40}\trefs/tags/{TAG}\n{COMMIT}\trefs/tags/{TAG}^{{}}\n"

    monkeypatch.setattr(module.subprocess, "check_output", tag_ref)
    monkeypatch.setattr(module, "gh_api", api)
    for name, data in DISTRIBUTIONS.items():
        (tmp_path / name).write_bytes(data)
    return module, release, assets, requests, states


def test_release_replaces_stale_draft_wheel_before_publishing(github_release, tmp_path):
    module, release, assets, requests, _ = github_release
    module.publish_release(REPO, TAG, COMMIT, tmp_path, DIGESTS)
    assert not release["draft"] and release["body"].startswith("Owner release notes")
    assert assets[WHEEL]["digest"] == DIGESTS[WHEEL]
    assert assets[SDIST]["id"] == 22 and assets["notes.txt"]["id"] == 23
    assert release["body"].count("| Artifact | SHA-256 |") == 1
    for name, digest in DIGESTS.items():
        assert f"| `{name}` | `{digest.removeprefix('sha256:')}` |" in release["body"]
    assert requests.index(("POST", UPLOAD + "?name=" + WHEEL)) < requests.index(("PATCH", RELEASE))


def test_release_replaces_old_checksums_in_draft_notes(github_release, tmp_path):
    module, release, _, _, _ = github_release
    old_wheel, old_sdist, other_digest = "1" * 64, "2" * 64, "3" * 64
    release["body"] = (
        "Owner release notes\n\n"
        "## Review artifacts\n\n"
        "| Artifact | SHA-256 |\n"
        "| --- | --- |\n"
        f"| `{WHEEL}` | `{old_wheel}` |\n"
        f"| `{SDIST}` | `{old_sdist}` |\n"
        f"| `notes.txt` | `{other_digest}` |\n\n"
        "More release notes.\n"
    )
    module.publish_release(REPO, TAG, COMMIT, tmp_path, DIGESTS)
    assert not release["draft"]
    assert release["body"].count("| Artifact | SHA-256 |") == 1
    for name, digest in DIGESTS.items():
        assert f"| `{name}` | `{digest.removeprefix('sha256:')}` |" in release["body"]
    assert old_wheel not in release["body"] and old_sdist not in release["body"]
    assert f"| `notes.txt` | `{other_digest}` |" in release["body"]
    assert release["body"].startswith("Owner release notes\n")
    assert release["body"].endswith("More release notes.\n")


def test_release_notes_complete_a_partial_checksum_table(script_module_loader):
    module = script_module_loader("scripts/publish_github_release.py", "studio_github_release")
    notes = (
        "Owner release notes\r\n\r\n"
        "| File name | SHA256 |\r\n"
        "| :--- | ---: |\r\n"
        f"| {WHEEL} | {'1' * 64} |\r\n\r\n"
        "More release notes.\r\n"
    )
    updated = module.with_distribution_checksums(notes, DIGESTS)
    assert "## Distribution checksums" not in updated
    for name, digest in DIGESTS.items():
        assert f"| `{name}` | `{digest.removeprefix('sha256:')}` |\r\n" in updated
    assert updated.endswith("\r\n\r\nMore release notes.\r\n")
    assert module.with_distribution_checksums(updated, DIGESTS) == updated


def test_release_creates_draft_and_uploads_both_files(github_release, tmp_path):
    module, release, assets, requests, states = github_release
    states["release_exists"] = False
    assets.clear()
    module.publish_release(REPO, TAG, COMMIT, tmp_path, DIGESTS)
    assert not release["draft"]
    assert {name: asset["digest"] for name, asset in assets.items()} == DIGESTS
    assert requests.index(("POST", RELEASES)) < requests.index(("POST", UPLOAD + "?name=" + WHEEL))


def test_published_release_with_matching_artifacts_is_read_only(github_release, tmp_path):
    module, release, assets, requests, _ = github_release
    release["draft"] = False
    assets[WHEEL]["digest"] = DIGESTS[WHEEL]
    module.publish_release(REPO, TAG, COMMIT, tmp_path, DIGESTS)
    assert all(method == "GET" for method, _ in requests)


@pytest.mark.parametrize(
    "failure", ["tag", "local_digest", "upload", "remote_digest", "published", "publish_after_listing"],
)
def test_release_does_not_publish_on_mismatch_or_failed_upload(github_release, tmp_path, monkeypatch, failure):
    module, release, assets, requests, states = github_release
    if failure == "tag":
        monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: "")
    if failure == "local_digest":
        (tmp_path / WHEEL).write_bytes(b"unexpected wheel")
    if failure == "upload":
        states["fail_upload"] = True
    if failure == "remote_digest":
        states["corrupt_upload"] = True
    if failure == "published":
        release["draft"] = False
    if failure == "publish_after_listing":
        states["publish_after_listing"] = True
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        module.publish_release(REPO, TAG, COMMIT, tmp_path, DIGESTS)
    assert not any(method == "PATCH" for method, _ in requests)
    if failure in {"tag", "local_digest", "published", "publish_after_listing"}:
        assert all(method == "GET" for method, _ in requests)
        assert assets[WHEEL]["id"] == 21
    if failure == "upload":
        assert release["draft"]
        states["fail_upload"] = False
        module.publish_release(REPO, TAG, COMMIT, tmp_path, DIGESTS)
        assert not release["draft"]
