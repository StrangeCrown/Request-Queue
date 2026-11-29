#!/usr/bin/env python3
"""
Install the newest published release before the resolver starts - no git required.

Only start-with-update.bat calls this; start-resolver.bat starts whatever is on disk.

How it works
------------
* asks the github API for the latest release of this repository
* compares its tag with `update.state`, which records the tag and the hash of every file
  installed last time
* if the tags differ, downloads the release (its zip asset when there is one, otherwise the
  source tarball), checks that it looks like this project, and writes the files over this
  folder - `.venv`, `mux`, logs, a cookie jar and this script's own state are never touched

If a file has been edited since the last install it refuses to run and exits 2, so the
launcher stops instead of overwriting work or running half-edited code.

Configuration
-------------
* owner / repo: constants below, or RQ_REPO="owner/name"
* a private repository needs a token in RQ_TOKEN, GITHUB_TOKEN or a file named
  `update.token` next to this script (gitignored). A public one needs nothing.
* RQ_UPDATE_API overrides the API base (the tests use it)

Exit codes: 0 = carry on and start, 2 = stop (local edits).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
OWNER, REPO = "StrangeCrown", "Request-Queue"
API = os.environ.get("RQ_UPDATE_API", "https://api.github.com").rstrip("/")
TIMEOUT = 30

STATE = "update.state"
TOKEN_FILE = "update.token"
# never written over, and never part of the manifest
KEEP = {".venv", "venv", "mux", "__pycache__", ".git", "cookies.txt", "resolver.log",
        STATE, TOKEN_FILE}
# a release that does not carry this is not this project
REQUIRED = "resolver.py"


def say(text: str) -> None:
    print(f"  update: {text}")
    sys.stdout.flush()


def slug() -> str:
    return os.environ.get("RQ_REPO", f"{OWNER}/{REPO}")


def token() -> str:
    for name in ("RQ_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    try:
        with open(os.path.join(HERE, TOKEN_FILE), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def request(url: str) -> urllib.request.Request:
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "Request-Queue-updater")
    tok = token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    return req


def latest_release() -> dict:
    with urllib.request.urlopen(request(f"{API}/repos/{slug()}/releases/latest"),
                                timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def release_payload(rel: dict) -> tuple[str, bytes]:
    """(kind, bytes) for the release: a zip asset when there is one, else the tarball."""
    for asset in rel.get("assets") or []:
        if str(asset.get("name", "")).lower().endswith(".zip"):
            with urllib.request.urlopen(request(asset["browser_download_url"]),
                                        timeout=TIMEOUT) as resp:
                return "zip", resp.read()
    url = rel.get("tarball_url")
    if not url:
        raise ValueError("the release has no files")
    with urllib.request.urlopen(request(url), timeout=TIMEOUT) as resp:
        return "tar", resp.read()


def _clean(name: str) -> str:
    return name.replace("\\", "/").lstrip("/")


def unpack(kind: str, blob: bytes) -> dict[str, bytes]:
    """{relative path: bytes}, with the release's own top folder stripped."""
    files: dict[str, bytes] = {}

    if kind == "zip":
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = _clean(info.filename).split("/", 1)
                if len(parts) != 2 or ".." in parts[1].split("/"):
                    continue
                files[parts[1]] = zf.read(info)
        return files

    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            parts = _clean(member.name).split("/", 1)
            if len(parts) != 2 or ".." in parts[1].split("/"):
                continue
            handle = tar.extractfile(member)
            if handle is not None:
                files[parts[1]] = handle.read()
    return files


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def local_digest(rel: str) -> str | None:
    try:
        with open(os.path.join(HERE, rel), "rb") as fh:
            return digest(fh.read())
    except OSError:
        return None


def load_state() -> dict:
    try:
        with open(os.path.join(HERE, STATE), encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(tag: str, files: dict[str, bytes]) -> None:
    state = {"tag": tag, "files": {rel: digest(data) for rel, data in files.items()}}
    tmp = os.path.join(HERE, STATE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, os.path.join(HERE, STATE))


def edited_since_install(state: dict) -> list[str]:
    return [rel for rel, expected in (state.get("files") or {}).items()
            if local_digest(rel) != expected]


def install(files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        if rel in KEEP or rel.split("/", 1)[0] in KEEP:
            continue
        target = os.path.join(HERE, rel)
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)


def main() -> int:
    state = load_state()

    if state:
        changed = edited_since_install(state)
        if changed:
            print("  update: ERROR - this folder has local edits since the last install:",
                  file=sys.stderr)
            for rel in changed[:8]:
                print(f"           {rel}", file=sys.stderr)
            if len(changed) > 8:
                print(f"           ...and {len(changed) - 8} more", file=sys.stderr)
            print(f"  update: put them back, or delete {STATE} to accept the installed files.",
                  file=sys.stderr)
            return 2

    try:
        rel = latest_release()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            say(f"no release published for {slug()} yet; starting as it is")
        elif exc.code in (401, 403):
            say("github refused the request (private repo without a token?); starting as it is")
        else:
            say(f"cannot read {slug()} - {exc.code}; starting as it is")
        return 0
    except Exception as exc:                 # noqa: BLE001 - offline, DNS, timeout
        say(f"cannot reach github ({type(exc).__name__}); starting as it is")
        return 0

    tag = str(rel.get("tag_name") or "").strip()
    if not tag:
        say("the latest release has no tag; starting as it is")
        return 0
    if state.get("tag") == tag:
        say("already current")
        return 0

    try:
        kind, blob = release_payload(rel)
        files = unpack(kind, blob)
    except Exception as exc:                 # noqa: BLE001
        say(f"cannot download {tag} ({type(exc).__name__}); starting as it is")
        return 0

    if REQUIRED not in files:
        say(f"{tag} did not look like this project; starting as it is")
        return 0

    before = str(state.get("tag") or "") or "first install"
    install(files)
    save_state(tag, files)
    say(f"{before} -> {tag}  ({len(files)} files)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:                 # noqa: BLE001 - never block the launch
        print(f"  update: skipped ({type(exc).__name__})")
        raise SystemExit(0)
