"""Publish the same verified packages that the release workflow uploaded to PyPI."""
from __future__ import annotations

import json
import os
import re
import subprocess
from hashlib import file_digest
from pathlib import Path
from urllib.parse import urlencode, urlsplit


CHECKSUM_TABLE = re.compile(
    r"^[ \t]*\|[ \t]*(?:CI[ \t]+)?(?:Artifact|File(?:[ \t]*Name)?)[ \t]*"
    r"\|[ \t]*SHA-?256[ \t]*\|[ \t]*\r?\n"
    r"[ \t]*\|[ \t]*:?-{3,}:?[ \t]*\|[ \t]*:?-{3,}:?[ \t]*\|[ \t]*"
    r"(?:\r?\n[ \t]*\|[^|\r\n]*\|[^|\r\n]*\|[ \t]*)*",
    re.IGNORECASE | re.MULTILINE,
)


def gh_api(endpoint, *options, method="GET", payload=None):
    command = ["gh", "api", endpoint, "--method", method, *options]
    body = None
    if payload is not None:
        command.extend(("--header", "Content-Type: application/json", "--input", "-"))
        body = json.dumps(payload).encode()
    result = subprocess.run(command, input=body, stdout=subprocess.PIPE, check=True)
    return json.loads(result.stdout) if result.stdout else None


def list_items(endpoint):
    return [
        item
        for page in gh_api(f"{endpoint}?per_page=100", "--paginate", "--slurp")
        for item in page
    ]


def check_tag(tag, commit):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("A stable version tag is required")
    ref = f"refs/tags/{tag}"
    peeled = f"{ref}^{{}}"
    lines = subprocess.check_output(["git", "ls-remote", "origin", ref, peeled], text=True)
    refs = {path: oid for oid, path in (line.split() for line in lines.splitlines())}
    if refs.get(peeled, refs.get(ref)) != commit:
        raise RuntimeError(f"Remote tag {tag} does not point to the commit verified by PyPI")


def distribution_digests(directory):
    digests = {}
    for path in sorted(directory.iterdir()):
        with path.open("rb") as handle:
            digests[path.name] = "sha256:" + file_digest(handle, "sha256").hexdigest()
    return digests


def release_assets(endpoint, digests):
    matching = {}
    for asset in list_items(endpoint + "/assets"):
        name = asset["name"]
        if name not in digests:
            continue
        if name in matching:
            raise RuntimeError(f"Multiple GitHub Release assets named {name}")
        matching[name] = asset
    return matching


def check_assets(endpoint, digests):
    assets = release_assets(endpoint, digests)
    for name, digest in digests.items():
        asset = assets.get(name, {})
        if asset.get("state") != "uploaded" or asset.get("digest") != digest:
            raise RuntimeError(f"GitHub Release asset {name} does not match the PyPI artifact")


def with_distribution_checksums(body: str | None, digests: dict[str, str]) -> str:
    notes = body or ""
    newline = "\r\n" if "\r\n" in notes else "\n"
    rows = {
        name: f"| `{name}` | `{digest.removeprefix('sha256:')}` |"
        for name, digest in sorted(digests.items())
    }
    missing = set(rows)

    def update_table(match: re.Match[str]) -> str:
        header, divider, *entries = match[0].splitlines()
        for index, entry in enumerate(entries):
            name = entry.strip().split("|")[1].strip().strip("`")
            if name in rows:
                entries[index] = rows[name]
                missing.discard(name)
        return newline.join((header, divider, *entries))

    notes = CHECKSUM_TABLE.sub(update_table, notes)
    if not missing:
        return notes
    new_rows = newline.join(rows[name] for name in sorted(missing))
    table = CHECKSUM_TABLE.search(notes)
    if table is not None:
        return notes[:table.end()] + newline + new_rows + notes[table.end():]
    table_text = newline.join(("## Distribution checksums", "", "| Artifact | SHA-256 |", "| --- | --- |", new_rows))
    return notes.rstrip() + (newline * 2 if notes.strip() else "") + table_text + newline


def publish_release(repo, tag, commit, directory, digests):
    check_tag(tag, commit)
    version = tag.removeprefix("v")
    content_types = {
        f"datacoolie_studio-{version}-py3-none-any.whl": "application/zip",
        f"datacoolie_studio-{version}.tar.gz": "application/gzip",
    }
    if set(digests) != set(content_types) or distribution_digests(directory) != digests:
        raise RuntimeError("Downloaded distributions do not match the PyPI artifact digests")

    releases_endpoint = f"repos/{repo}/releases"
    matches = [release for release in list_items(releases_endpoint) if release["tag_name"] == tag]
    if len(matches) > 1:
        raise RuntimeError(f"Multiple GitHub releases are associated with {tag}")
    if matches:
        release = matches[0]
    else:
        release = gh_api(releases_endpoint, method="POST", payload={
            "tag_name": tag,
            "target_commitish": commit,
            "name": tag,
            "generate_release_notes": True,
            "draft": True,
        })
        if not release["draft"]:
            raise RuntimeError("Expected GitHub to create a draft release")

    endpoint = f"{releases_endpoint}/{release['id']}"
    release = gh_api(endpoint)
    if release["tag_name"] != tag:
        raise RuntimeError("GitHub release tag changed during lookup")
    if release["draft"]:
        upload_url = release["upload_url"].split("{", 1)[0]
        upload = urlsplit(upload_url)
        if upload.scheme != "https" or upload.netloc != "uploads.github.com":
            raise RuntimeError("Unexpected GitHub Release upload host")
        assets = release_assets(endpoint, digests)
        for name, digest in digests.items():
            asset = assets.get(name)
            if asset and asset.get("state") == "uploaded" and asset.get("digest") == digest:
                continue
            if asset:
                gh_api(f"{releases_endpoint}/assets/{asset['id']}", "--silent", method="DELETE")
            gh_api(
                f"{upload_url}?{urlencode({'name': name})}",
                "--header", f"Content-Type: {content_types[name]}",
                "--input", str(directory / name),
                method="POST",
            )
        check_assets(endpoint, digests)
        current = gh_api(endpoint)
        if current["tag_name"] != tag or not current["draft"]:
            raise RuntimeError("GitHub release changed before publication")
        check_tag(tag, commit)
        release = gh_api(endpoint, method="PATCH", payload={
            "draft": False,
            "make_latest": "true",
            "body": with_distribution_checksums(current.get("body"), digests),
        })
        if release["draft"] or release["tag_name"] != tag:
            raise RuntimeError("GitHub did not publish the expected release")

    check_assets(endpoint, digests)
    print(release["html_url"])
    for name, digest in digests.items():
        print(f"{digest}  {name}")


if __name__ == "__main__":
    publish_release(
        os.environ["GH_REPO"],
        os.environ["STUDIO_RELEASE_TAG"],
        os.environ["STUDIO_RELEASE_COMMIT"],
        Path("dist"),
        json.loads(os.environ["STUDIO_DISTRIBUTION_DIGESTS"]),
    )
