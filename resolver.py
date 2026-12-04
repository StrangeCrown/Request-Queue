#!/usr/bin/env python3
"""
Local helper for player.html (OBS browser source).

Why this exists
---------------
A page served from disk cannot fetch a remote stream on its own: the URLs are locked to
the address that asked for them and are only readable with the right request headers. So
this small local server asks the downloader for the stream URLs, proxies the bytes to the
page, and holds the queue.

Endpoints
---------
  GET /health                          -> {"ok": true, "port": ...}
  GET /resolve?v=ID[&max=1080][&mux=0] -> JSON describing the picked streams
  GET /media?v=ID&k=video|audio[&max=] -> byte stream (Range supported, seekable)
  GET /  and  /player.html             -> serves www/player.html
  GET /dock                            -> serves www/dock.html (OBS control dock)
  GET /sync-test.html                  -> serves www/sync-test.html (A/V calibration)

  Control channel between the dock page and the player pages (they are separate
  browser contexts, so they cannot talk directly - both hold one event stream and the
  server pushes to them; /api/cmd remains the polling fallback):
  GET  /api/events?role=dock|player&pid=X                 -> server-sent events
  POST /api/status  {pid, title, playing, pos, dur, ...}  <- player heartbeat
  GET  /api/state                                        -> who is online, latest state
  POST /api/cmd     {action, value, target}              -> queue a command
  GET  /api/cmd?since=N&pid=X                             -> commands newer than N for X

  Play queue (GET-only clients such as Streamer.bot are the primary target):
  GET  /api/queue?v=ID&by=name      -> append a video (also /api/queue/add, /api/queue/push)
  GET  /api/queue                   -> current item + waiting items
  GET  /api/queue/dismiss|clear     -> drop the current item / empty the queue
  GET  /api/play|pause|toggle|restart                     -> transport shortcuts
  GET  /api/cmd/send?action=seek&value=42                 -> any command with a value
  GET  /api/refresh[?role=dock|player]                    -> every open page reloads itself
  GET  /thumb?id=ID                 -> thumbnail JPEG, cached
  (the POST forms of /api/queue and /api/cmd still work)

Run:  python resolver.py [--port 8765] [--host 127.0.0.1]
"""

from __future__ import annotations

import concurrent.futures as futures
import glob
import itertools
import json
import os
import queue as queue_mod
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
WWW = os.path.join(HERE, "www")          # web root: the only folder this server reads from
PAGE = os.path.join(WWW, "player.html")
DOCK = os.path.join(WWW, "dock.html")
SYNC_PAGE = os.path.join(WWW, "sync-test.html")
CACHE_TTL = 15 * 60          # stream URLs stay valid for hours; re-resolve every 15 min anyway


def build_id() -> str:
    """Newest mtime of the shipped files - pages compare this to spot a stale build."""
    newest = 0.0
    for path in (PAGE, DOCK, os.path.abspath(__file__)):
        try:
            newest = max(newest, os.path.getmtime(path))
        except OSError:
            pass
    return str(int(newest))


def inject_build(body: bytes) -> bytes:
    """Give each served page its own build id so it can tell when it is out of date."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    if "{{BUILD}}" not in text:
        return body
    return text.replace("{{BUILD}}", build_id()).encode("utf-8")


# --------------------------------------------------------------------------- #
# ffmpeg: mux video+audio into one file (single timeline = no A/V desync)
# --------------------------------------------------------------------------- #
def find_ffmpeg() -> str:
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates = [os.path.join(HERE, exe), os.path.join(HERE, "bin", exe)]
    found = shutil.which("ffmpeg")
    if found:
        candidates.insert(0, found)
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES"),
                 os.environ.get("PROGRAMFILES(X86)"), os.environ.get("USERPROFILE")):
        if not base:
            continue
        candidates.extend(glob.glob(os.path.join(base, "*", "tools", "ffmpeg*", "bin", exe)))
        candidates.extend(glob.glob(os.path.join(base, "*ffmpeg*", "bin", exe)))
        candidates.extend(glob.glob(os.path.join(base, "scoop", "apps", "ffmpeg*", "bin", exe)))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


FFMPEG = find_ffmpeg()
MUX_DIR = os.path.join(HERE, "mux")
MUX_LOCK = threading.Lock()
MUX_STATE: dict[str, dict] = {}


def _mux_path(vid: str, max_h: int, aoffset: float = 0.0) -> str:
    tag = str(max_h) if not aoffset else f"{max_h}s{int(round(aoffset * 1000)):+d}"
    return os.path.join(MUX_DIR, f"{vid}-{tag}.mp4")


def parse_aoffset(raw: str) -> float:
    """'0.2' / '200ms' / '-0.15' -> seconds, clamped. Positive = audio ahead of picture."""
    text = (raw or "").strip().lower()
    if not text:
        return 0.0
    scale = 1.0
    if text.endswith("ms"):
        scale, text = 0.001, text[:-2]
    elif text.endswith("s"):
        text = text[:-1]
    try:
        value = float(text) * scale
    except ValueError:
        return 0.0
    return max(-2.0, min(2.0, value))


def _mux_status(path: str) -> dict:
    with MUX_LOCK:
        state: dict[str, Any] = dict(MUX_STATE.get(path) or {})
    if not state:
        if os.path.isfile(path) and os.path.getsize(path) > 20000:
            state = {"state": "ready", "bytes": os.path.getsize(path), "total": os.path.getsize(path)}
        else:
            state = {"state": "idle"}
    if state.get("state") == "running":
        written = 0
        for suffix in (".vsrc", ".asrc", ".part"):
            try:
                written += os.path.getsize(path + suffix)
            except OSError:
                pass
        state["bytes"] = written
        state.setdefault("percent", 0)      # the worker keeps this up to date
    return state


DL_CHUNK = 4 * 1024 * 1024      # bytes per range request
DL_THREADS = 6                  # googlevideo gives ~0.5 MB/s per connection, so fan out


def _stream_size(url: str, headers: dict) -> int:
    """Total byte length, asked for with a 1-byte range so it works without Content-Length."""
    try:
        req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read(1)
            crange = resp.headers.get("Content-Range") or ""
            if "/" in crange:
                tail = crange.rsplit("/", 1)[1].strip()
                if tail.isdigit():
                    return int(tail)
            length = resp.headers.get("Content-Length") or ""
            if length.isdigit():
                return int(length)
    except Exception:
        pass
    return 0


def _fetch_range(url: str, headers: dict, dest: str, start: int, end: int, tries: int = 3) -> int:
    """Fetch one byte range and refuse to treat a short read as success.

    http.client turns an upstream that dies mid-range into a clean EOF rather than an
    exception, so the byte count is the only thing that separates a complete range from a
    truncated one. A short range raises here, which retries it from the top; accepting it
    would leave a hole of zeros in the file that only shows up later as a corrupt mux.
    """
    want = end - start + 1
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "r+b") as fh:
                fh.seek(start)
                got = 0
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    fh.write(chunk)
                    got += len(chunk)
            if got != want:
                raise IOError(f"range {start}-{end} ended after {got} of {want} bytes")
            return want
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(0.4 * (attempt + 1))
    return 0


def download_stream(fmt: dict, dest: str, on_progress=None) -> int:
    """Fetch one stream into `dest`, in parallel ranges when the length is known."""
    url = fmt["url"]
    headers = dict(fmt.get("http_headers") or {})
    size = _stream_size(url, headers)

    if size <= 0:                                  # unknown length: plain sequential copy
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as fh:
            done = 0
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done)
        return done

    with open(dest, "wb") as fh:
        fh.truncate(size)

    ranges = [(s, min(s + DL_CHUNK - 1, size - 1)) for s in range(0, size, DL_CHUNK)]
    workers = max(1, min(DL_THREADS, len(ranges)))
    done = 0
    with futures.ThreadPoolExecutor(workers) as pool:
        pending = [pool.submit(_fetch_range, url, headers, dest, s, e) for s, e in ranges]
        for job in futures.as_completed(pending):
            done += job.result()
            if on_progress:
                on_progress(done)
    return size


def _mux_worker(vid: str, max_h: int, path: str, aoffset: float = 0.0) -> None:
    tmp = path + ".part"
    try:
        info = resolve(vid, max_h, False)
    except ResolveError as exc:
        with MUX_LOCK:
            MUX_STATE[path] = {"state": "error", "error": str(exc)[:200]}
        return

    video, audio = info.get("video"), info.get("audio")
    if info.get("muxed"):
        video, audio = info["muxed"], None
    if not video:
        with MUX_LOCK:
            MUX_STATE[path] = {"state": "error", "error": "no video stream"}
        return

    total = (video.get("filesize") or 0) + ((audio or {}).get("filesize") or 0)
    vpath, apath = path + ".vsrc", path + ".asrc"
    got = {"bytes": 0, "total": total}

    def progress(done_for_stream, stream_total=0):
        got["bytes"] = max(got["bytes"], done_for_stream)
        span = total or (stream_total or 1)
        with MUX_LOCK:
            state = MUX_STATE.get(path)
            if state is not None:
                state["percent"] = max(0, min(97, int(100 * got["bytes"] / span)))

    print(f"  ~ downloading {vid} ({max_h}p{'' if not aoffset else f', audio {aoffset * 1000:+.0f}ms'})")
    sys.stdout.flush()
    try:
        download_stream(video, vpath, lambda n: progress(n))
        if audio:
            video_bytes = os.path.getsize(vpath)
            download_stream(audio, apath, lambda n: progress(video_bytes + n))
    except Exception as exc:                        # noqa: BLE001
        with MUX_LOCK:
            MUX_STATE[path] = {"state": "error", "error": f"download failed: {exc}"[:200]}
        for leftover in (vpath, apath):
            try:
                os.remove(leftover)
            except OSError:
                pass
        return

    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", vpath]
    if audio:
        cmd += ["-i", apath]
    cmd += ["-map", "0:v:0"]
    if audio:
        cmd += ["-map", "1:a:0"]
    elif info.get("muxed"):
        cmd += ["-map", "0:a:0?"]      # one file that already carries its audio
    if audio and aoffset:
        # OBS can add a fixed audio delay; shift the audio inside the file to cancel it.
        # Positive = audio ahead of the picture (file), negative = audio later.
        if aoffset > 0:
            cmd += ["-af", f"atrim=start={aoffset:.3f},asetpts=PTS-STARTPTS"]
        else:
            cmd += ["-af", f"adelay={int(round(-aoffset * 1000))}:all=1"]
        cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-c", "copy"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", tmp, "-progress", "pipe:1", "-nostats"]

    print(f"  ~ muxing {vid} ({max_h}p{'' if not aoffset else f', audio {aoffset * 1000:+.0f}ms'})"
          f" -> {os.path.basename(path)}")
    sys.stdout.flush()

    duration = float(info.get("duration") or 0)
    err_path = tmp + ".err"
    err_fh = None
    try:
        err_fh = open(err_path, "wb")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_fh,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
    except OSError as exc:
        if err_fh is not None:
            try:
                err_fh.close()
            except OSError:
                pass
        with MUX_LOCK:
            MUX_STATE[path] = {"state": "error", "error": f"ffmpeg failed: {exc}"}
        return

    # -progress reports the real position, so the dock gets a percentage even when
    # googlevideo does not tell us the file size
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith(("out_time_us=", "out_time_ms=")):
            continue
        try:
            micros = int(line.split("=", 1)[1])
        except ValueError:
            continue
        pct = 97 + int(2 * (micros / 1e6) / duration) if duration > 0 else 98
        with MUX_LOCK:
            state = MUX_STATE.get(path)
            if state is not None:
                state["percent"] = max(97, min(99, pct))

    try:
        proc.wait(timeout=3600)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    try:
        err_fh.close()
    except OSError:
        pass

    if proc.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 20000:
        os.replace(tmp, path)
        with MUX_LOCK:
            MUX_STATE[path] = {"state": "ready", "bytes": os.path.getsize(path),
                               "total": total or os.path.getsize(path), "percent": 100}
        print(f"  ~ muxed  {os.path.basename(path)}  ({os.path.getsize(path) / 1e6:.1f} MB)")
    else:
        try:
            with open(err_path, "r", encoding="utf-8", errors="replace") as fh:
                detail = fh.read().strip().splitlines()
        except OSError:
            detail = []
        with MUX_LOCK:
            MUX_STATE[path] = {"state": "error", "error": (detail[-1] if detail else "ffmpeg failed")[:200]}
        print(f"  ! mux failed for {vid}: {(detail[-1] if detail else 'ffmpeg failed')[:120]}")
    for leftover in (err_path, vpath, apath):
        try:
            os.remove(leftover)
        except OSError:
            pass
    sys.stdout.flush()


def start_mux(vid: str, max_h: int, aoffset: float = 0.0) -> dict:
    """Start the mux for this file unless one is running or the result is already there.

    The status check and the 'running' claim happen in one MUX_LOCK block. Doing the check
    outside it let simultaneous callers (a reloading source, a second source, the dock)
    each start a worker on the same .part file, where they interleave writes and any of
    them can move a half-written file into the cache.
    """
    path = _mux_path(vid, max_h, aoffset)
    claimed = False
    with MUX_LOCK:
        state = MUX_STATE.get(path) or {}
        if state.get("state") in ("running", "ready"):
            pass
        elif not state and os.path.isfile(path) and os.path.getsize(path) > 20000:
            size = os.path.getsize(path)
            MUX_STATE[path] = {"state": "ready", "bytes": size, "total": size, "percent": 100}
        else:
            MUX_STATE[path] = {"state": "running", "bytes": 0, "total": 0}
            claimed = True
    if claimed:
        threading.Thread(target=_mux_worker, args=(vid, max_h, path, aoffset), daemon=True).start()
    return _mux_status(path)


def watch_build(interval: float = 2.0) -> None:
    """Push a build event when a served file changes.

    Pages used to poll /health on a timer, which CEF throttles hard in OBS docks and
    hidden sources - the reload then never happened. The event stream is not throttled,
    so this is what makes an open dock/source pick up edits within a couple of seconds.
    """
    last = build_id()
    while True:
        time.sleep(interval)
        try:
            current = build_id()
        except OSError:
            continue
        if current != last:
            last = current
            with SUB_LOCK:
                listeners = len(SUBS)
            publish("build", {"build": current})
            print(f"  ! files changed -> build {current}  ({listeners} page(s) notified)")
            sys.stdout.flush()


def cleanup_mux(max_age_hours: float = 12.0, max_bytes: float = 4e9) -> None:
    """Keep the mux cache bounded: old files first, then oldest until under the cap."""
    try:
        files = [(os.path.join(MUX_DIR, f), os.path.getmtime(os.path.join(MUX_DIR, f)))
                 for f in os.listdir(MUX_DIR)]
    except OSError:
        return
    now = time.time()
    for path, mtime in files:
        if now - mtime > max_age_hours * 3600:
            try:
                os.remove(path)
            except OSError:
                pass
    try:
        files = sorted([(os.path.join(MUX_DIR, f), os.path.getmtime(os.path.join(MUX_DIR, f)))
                        for f in os.listdir(MUX_DIR)], key=lambda x: x[1])
    except OSError:
        return
    total = sum(os.path.getsize(p) for p, _ in files if os.path.isfile(p))
    for path, _ in files:
        if total <= max_bytes:
            break
        try:
            size = os.path.getsize(path)
            os.remove(path)
            total -= size
        except OSError:
            pass
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_PATTERNS = (
    re.compile(r"youtube\.com/watch\?(?:.*&)?v=([A-Za-z0-9_-]{11})"),
    re.compile(r"youtu\.be/([A-Za-z0-9_-]{11})"),
    re.compile(r"youtube(?:-nocookie)?\.com/(?:embed|shorts|live|v)/([A-Za-z0-9_-]{11})"),
)
# a bare id sitting inside a longer string, e.g. "!queue dQw4w9WgXcQ" from chat
_BARE_TOKEN = re.compile(r"(?:^|[\s\"'<>(\[])([A-Za-z0-9_-]{11})(?:$|[\s\"'>)\],.])")


def normalize_video_id(raw: str) -> str:
    """Accept a bare id, a watch/short/share URL, or a chat message containing either."""
    raw = (raw or "").strip().strip("\"'<>()[] ")
    if VIDEO_ID_RE.match(raw):
        return raw
    for pat in _YT_PATTERNS:
        found = pat.search(raw)
        if found:
            return found.group(1)
    found = _BARE_TOKEN.search(raw)
    if found:
        return found.group(1)
    return ""
CHUNK = 128 * 1024

MIME = {
    ("video", "mp4"): "video/mp4",
    ("video", "webm"): "video/webm",
    ("audio", "m4a"): "audio/mp4",
    ("audio", "mp4"): "audio/mp4",
    ("audio", "webm"): "audio/webm",
}

def _query_hint(rel: str) -> str:
    """'/player.html&fade=500' is a path, not a query - name the URL that was meant."""
    if "&" not in rel:
        return ""
    base, _, rest = rel.partition("&")
    return f" - URL parameters start with '?': /{base}?{rest}"


# --------------------------------------------------------------------------- #
# yt-dlp location
# --------------------------------------------------------------------------- #
def find_ytdlp() -> list[str]:
    """The command that runs yt-dlp, as a prefix - [] when there is none."""
    exe = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
    for cand in (
        os.path.join(HERE, ".venv", "Scripts" if os.name == "nt" else "bin", exe),
        os.path.join(HERE, ".venv", "bin", "yt-dlp"),
        os.path.join(HERE, exe),
        HERE,
    ):
        if os.path.isfile(cand):
            return [cand]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    # the package can be installed without its console script; then run it as a module
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except Exception:                                   # noqa: BLE001
        return []


YTDLP = find_ytdlp()


def ytdlp_label_for(cmd: list[str]) -> str:
    if not cmd:
        return "NOT FOUND"
    if len(cmd) == 1:
        return os.path.basename(cmd[0])
    return "python -m yt_dlp"


def ytdlp_label() -> str:
    return ytdlp_label_for(YTDLP)


# --------------------------------------------------------------------------- #
# resolve + cache
# --------------------------------------------------------------------------- #
_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()

# ---- remote control (dock page <-> player pages) --------------------------- #
# OBS docks and browser sources live in separate browser contexts, so the two pages
# cannot talk directly. Both poll this server instead: the player posts its state and
# polls for commands, the dock reads state and posts commands.
PLAYERS: dict[str, dict] = {}
CMDS: list[dict] = []
STATE_LOCK = threading.Lock()
SEQ = 0
PLAYER_TTL = 8.0                     # a player that has not reported for this long is gone
CMD_ACTIONS = {"play", "pause", "toggle", "seek", "seekrel", "restart", "vol", "mute",
               "music", "musicplay", "musicpause", "musictoggle"}   # "music" carries a uid

# ---- play queue ----------------------------------------------------------- #
# The browser source no longer takes a video id in its URL: it follows this queue.
# Everything waits for an explicit play; dismissing the current item promotes the next.
QUEUE: list[dict] = []
QUEUE_LOCK = threading.Lock()
QUEUE_VERSION = 0
AUTOPLAY = False          # when on, a finished/dismissed video hands over to the next one
MUSIC_VOLUME = 0.67       # gain for the background music channel
MUSIC_MUTED = False
THUMB_CACHE: dict[str, bytes] = {}
THUMB_PRIORITY = ("hq720", "mqdefault", "hqdefault")


def _bump_queue() -> int:
    global QUEUE_VERSION
    with QUEUE_LOCK:
        QUEUE_VERSION += 1
        version = QUEUE_VERSION
    publish("queue", _queue_snapshot())          # push, outside the lock
    return version


# ---- push channel (SSE) ---------------------------------------------------- #
# The dock and the player each hold ONE long-lived connection instead of polling,
# so the console stays quiet and updates land immediately.
SUBS: list[dict] = []
SUB_LOCK = threading.Lock()


def publish(event: str, data: dict, role: str | None = None, pid: str | None = None) -> None:
    payload = json.dumps(data)
    with SUB_LOCK:
        targets = [s for s in SUBS
                   if (role is None or s["role"] == role)
                   and (not pid or not s["pid"] or s["pid"] == pid)]
    for sub in targets:
        try:
            sub["q"].put_nowait((event, payload))
        except queue_mod.Full:
            pass


_STALE_WARNED = False

# A command pressed while no source is listening (hidden/inactive scene, page reloading)
# is kept briefly and handed to the next source that connects.
PENDING_CMD: dict | None = None
PENDING_TTL = 60.0


def _remember_pending(entry: dict) -> None:
    global PENDING_CMD
    PENDING_CMD = dict(entry, expires=time.time() + PENDING_TTL)


def _take_pending() -> dict | None:
    global PENDING_CMD
    pending, PENDING_CMD = PENDING_CMD, None
    if not pending or time.time() > pending.get("expires", 0):
        return None
    print(f"  > delivering queued '{pending['action']}' to the newly connected source")
    sys.stdout.flush()
    return {k: v for k, v in pending.items() if k != "expires"}


def _warn_stale_client(pid: str) -> None:
    """A page that still polls for commands is an old build - say so once, with the fix."""
    global _STALE_WARNED
    if _STALE_WARNED:
        return
    _STALE_WARNED = True
    print(f"  ! page '{pid}' is an OLD build (it still polls for commands).")
    print("    Reload it: right-click the browser source -> Refresh,")
    print("    and re-add the dock in View -> Docks -> Custom Browser Docks (or restart OBS).")
    sys.stdout.flush()


def _players_snapshot() -> list[dict]:
    now = time.time()
    with STATE_LOCK:
        for pid in [p for p, v in PLAYERS.items() if now - v.get("ts", 0) > PLAYER_TTL]:
            PLAYERS.pop(pid, None)
        return [dict(v, age=round(now - v.get("ts", now), 2)) for v in PLAYERS.values()]


_QUEUE_UID = itertools.count(1)


def _queue_item(vid: str, autoplay: bool = False, by: str | None = None) -> dict:
    who = (by or "").strip()[:60]
    return {
        "uid": f"{vid[:8]}-{next(_QUEUE_UID)}",     # per-entry identity, so two requests
        "id": vid,                                   # for the same video stay separate

        "title": None,
        "duration": None,
        "by": who or None,            # who suggested it (shown in the dock)
        "state": "pending",          # pending -> ready | error
        "error": None,
        "autoplay": bool(autoplay),
        "music": False,               # music mode: audio only, plays quieter
        "volume": 1.0,
        "added": round(time.time(), 2),
        "thumb": f"/thumb?id={vid}",
    }


def set_autoplay(on: bool) -> bool:
    global AUTOPLAY
    with QUEUE_LOCK:
        changed = AUTOPLAY != bool(on)
        AUTOPLAY = bool(on)
    if changed:
        _bump_queue()
        print(f"  autoplay {'on' if AUTOPLAY else 'off'}")
        sys.stdout.flush()
    return AUTOPLAY


def _queue_snapshot() -> dict:
    with QUEUE_LOCK:
        items = [dict(i) for i in QUEUE]
        version = QUEUE_VERSION
        autoplay = AUTOPLAY
        music_volume = MUSIC_VOLUME
        music_muted = MUSIC_MUTED
    # the video channel plays the first entry that is not pinned to music; the music
    # channel plays the pinned ones in order, once
    video_items = [i for i in items if not i.get("music")]
    return {
        "autoplay": autoplay,
        "musicVolume": music_volume,
        "musicMuted": music_muted,
        "version": version,
        "count": len(items),
        "current": video_items[0] if video_items else None,
        "music": [i for i in items if i.get("music")],
        "items": items,
    }


def queue_add(vid: str, autoplay: bool = False, by: str | None = None) -> dict:
    item = _queue_item(vid, autoplay, by)
    with QUEUE_LOCK:
        QUEUE.append(item)
        depth = len(QUEUE)
    _bump_queue()
    who = f" (by {item['by']})" if item["by"] else ""
    print(f"  queue + {vid}{who}  (now {depth} item(s))")
    sys.stdout.flush()
    threading.Thread(target=_queue_warm, args=(vid,), daemon=True).start()
    return item


def set_music_volume(volume: float | None = None, muted: bool | None = None) -> dict:
    global MUSIC_VOLUME, MUSIC_MUTED
    with QUEUE_LOCK:
        if volume is not None:
            MUSIC_VOLUME = max(0.0, min(1.0, round(float(volume), 3)))
        if muted is not None:
            MUSIC_MUTED = bool(muted)
        state = {"musicVolume": MUSIC_VOLUME, "musicMuted": MUSIC_MUTED}
    _bump_queue()
    print(f"  music {int(state['musicVolume'] * 100)}%{' (muted)' if MUSIC_MUTED else ''}")
    sys.stdout.flush()
    return state


def queue_dismiss() -> dict | None:
    """Drop the video currently on screen (music entries are removed from their own box)."""
    removed = None
    with QUEUE_LOCK:
        for idx, candidate in enumerate(QUEUE):
            if not candidate.get("music"):
                removed = QUEUE.pop(idx)
                break
        left = len(QUEUE)
    if removed:
        _bump_queue()
        print(f"  queue - {removed['id']}  ({left} left)")
        sys.stdout.flush()
    return removed


def queue_set_music(uid: str, on: bool) -> dict | None:
    """Pin an entry to the background music channel, or send it back to the video queue."""
    found = None
    with QUEUE_LOCK:
        for item in QUEUE:
            if item.get("uid") == uid:
                item["music"] = bool(on)
                item["volume"] = 1.0        # the channel has one gain (musicVolume)
                found = dict(item)
                break
    if found:
        _bump_queue()
        print(f"  queue ~ {found['id']} music {'on' if on else 'off'}")
        sys.stdout.flush()
    return found


def queue_remove(vid: str | None = None, uid: str | None = None) -> dict | None:
    """Drop one item by uid (or video id). Removing the current item behaves like dismiss()."""
    removed = None
    with QUEUE_LOCK:
        for idx, item in enumerate(QUEUE):
            if (uid and item.get("uid") == uid) or (not uid and vid and item["id"] == vid):
                removed = QUEUE.pop(idx)
                break
        left = len(QUEUE)
    if removed:
        _bump_queue()
        print(f"  queue - {removed['id']}  ({left} left)")
        sys.stdout.flush()
    return removed


def queue_select(vid: str | None = None, uid: str | None = None) -> dict | None:
    """Move an item to the front so it becomes the current one (play this now).

    The previously current item stays in the queue, right behind it, so pressing
    play on card 3 does not silently drop card 1.
    """
    with QUEUE_LOCK:
        idx = next((i for i, it in enumerate(QUEUE)
                    if (uid and it.get("uid") == uid) or (not uid and it["id"] == vid)), None)
        if idx is None:
            return None
        item = QUEUE.pop(idx)
        QUEUE.insert(0, item)
    _bump_queue()
    print(f"  queue > {item['id']} moved to the front")
    sys.stdout.flush()
    return item


def queue_clear() -> int:
    with QUEUE_LOCK:
        n = len(QUEUE)
        QUEUE.clear()
    if n:
        _bump_queue()
    return n


def _queue_warm(vid: str) -> None:
    """Resolve the video in the background so the dock gets a title and play is instant."""
    title = duration = None
    state, error = "error", "could not resolve this video"
    try:
        info = _run_ytdlp(vid)
        title = info.get("title")
        duration = info.get("duration")
        try:
            picked = pick_streams(info, 1080, False)
            with _cache_lock:
                _cache[(vid, 1080, False)] = (time.time(), picked)
        except ResolveError:
            pass
        state, error = "ready", None
    except ResolveError as exc:
        error = str(exc)[:200]
    with QUEUE_LOCK:
        for item in QUEUE:
            if item["id"] == vid and item["state"] == "pending":
                item.update(title=title, duration=duration, state=state, error=error)
    _bump_queue()


def fetch_thumb(vid: str) -> bytes | None:
    with QUEUE_LOCK:
        hit = THUMB_CACHE.get(vid)
    if hit:
        return hit
    for name in THUMB_PRIORITY:
        url = f"https://i.ytimg.com/vi/{vid}/{name}.jpg"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
            if data and len(data) > 2000:
                with QUEUE_LOCK:
                    if len(THUMB_CACHE) > 120:
                        THUMB_CACHE.clear()
                    THUMB_CACHE[vid] = data
                return data
        except Exception:
            continue
    return None



def _next_seq() -> int:
    global SEQ
    with STATE_LOCK:
        SEQ += 1
        return SEQ


class ResolveError(Exception):
    pass


def _run_ytdlp(video_id: str) -> dict:
    if not YTDLP:
        raise ResolveError(
            "yt-dlp is not available, so nothing can be looked up or played. Run doctor.bat "
            "in the resolver folder for the details, or put yt-dlp.exe next to resolver.py."
        )
    cmd = [
        *YTDLP,
        "--no-warnings",
        "--no-playlist",
        "--no-call-home",
        "--socket-timeout", "20",
    ]
    # optional: a cookies.txt exported from your browser unlocks age-restricted videos
    cookies = os.path.join(HERE, "cookies.txt")
    if os.path.isfile(cookies):
        cmd += ["--cookies", cookies]
    cmd += ["-J", f"https://www.youtube.com/watch?v={video_id}"]
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        raise ResolveError("yt-dlp timed out talking to YouTube (try again).")
    except OSError as exc:
        raise ResolveError(f"could not start yt-dlp: {exc}")

    if proc.returncode != 0 or not proc.stdout.strip():
        err = (proc.stderr or "").strip().splitlines()
        msg = err[-1] if err else "yt-dlp failed with no message"
        raise ResolveError(msg[:400])
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ResolveError(f"yt-dlp returned unreadable JSON: {exc}")


def _fnum(fmt: dict, key: str, default=0.0) -> float:
    val = fmt.get(key)
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _http(fmt: dict) -> bool:
    return str(fmt.get("protocol", "")).startswith("http")


def _slim(fmt: dict) -> dict:
    return {
        "format_id": str(fmt.get("format_id")),
        "url": fmt["url"],
        "http_headers": fmt.get("http_headers") or {},
        "ext": fmt.get("ext") or "mp4",
        "width": fmt.get("width"),
        "height": fmt.get("height"),
        "fps": fmt.get("fps"),
        "vcodec": fmt.get("vcodec"),
        "acodec": fmt.get("acodec"),
        "tbr": fmt.get("tbr"),
        "channels": fmt.get("audio_channels"),
        "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
        "dynamic_range": fmt.get("dynamic_range"),
    }


def pick_streams(info: dict, max_h: int, want_mux: bool) -> dict:
    formats = [f for f in (info.get("formats") or []) if f.get("url") and _http(f)]

    def is_video(f):
        return (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") == "none"

    def is_audio(f):
        return (f.get("acodec") or "none") != "none" and (f.get("vcodec") or "none") == "none"

    def is_muxed(f):
        return (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") != "none"

    videos = [f for f in formats if is_video(f)]
    audios = [f for f in formats if is_audio(f)]
    muxed = [f for f in formats if is_muxed(f)]

    def pick_video(cands):
        if not cands:
            return None
        capped = [f for f in cands if (_fnum(f, "height") or 1e9) <= max_h] or cands
        best_h = max(_fnum(f, "height") for f in capped)
        same_h = [f for f in capped if _fnum(f, "height") == best_h]

        def score(f):
            # h264/mp4 first (best CEF + hardware decode), then fps, then bitrate
            ext_ok = 1 if f.get("ext") == "mp4" else 0
            avc = 1 if str(f.get("vcodec", "")).startswith("avc1") else 0
            return (avc, ext_ok, _fnum(f, "fps"), _fnum(f, "tbr"))

        return _slim(max(same_h, key=score))

    def pick_audio(cands):
        if not cands:
            return None

        def score(f):
            aac = 1 if str(f.get("acodec", "")).startswith("mp4a") else 0
            stereo = 1 if (_fnum(f, "audio_channels", 2) or 2) <= 2 else 0
            return (aac, stereo, _fnum(f, "tbr"))

        return _slim(max(cands, key=score))

    chosen_mux = pick_video(muxed) if (want_mux or not videos) else None
    result = {
        "id": info.get("id"),
        "title": info.get("title"),
        "duration": info.get("duration"),
        "is_live": bool(info.get("is_live")),
        "video": None if chosen_mux else pick_video(videos),
        "muxed": chosen_mux,
        "audio": None if chosen_mux else pick_audio(audios),
    }
    if not (result["video"] or result["muxed"]):
        raise ResolveError("no playable video stream found for this video")
    return result


def resolve(video_id: str, max_h: int, want_mux: bool) -> dict:
    if not VIDEO_ID_RE.match(video_id or ""):
        raise ResolveError("that does not look like an id (11 chars, A-Z 0-9 _ -)")
    key = (video_id, max_h, want_mux)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]

    info = _run_ytdlp(video_id)
    if info.get("is_live"):
        raise ResolveError("live streams are not supported (only normal videos)")
    picked = pick_streams(info, max_h, want_mux)
    with _cache_lock:
        _cache[key] = (time.time(), picked)
    return picked


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class _V6Server(ThreadingHTTPServer):
    """Same handler, IPv6 loopback - so http://localhost:PORT works on Windows."""
    address_family = socket.AF_INET6


class Handler(BaseHTTPRequestHandler):
    server_version = "Request-Queue/1.0"
    protocol_version = "HTTP/1.0"   # close per response: simple + safe for long media streams

    # ---- helpers ---------------------------------------------------------- #
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        ctype = "application/json; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, msg, status=500):
        self._json({"ok": False, "error": msg}, status)

    def log_message(self, fmt, *args):   # keep the console readable
        sys.stdout.write("  %s\n" % (fmt % args))
        sys.stdout.flush()

    # The console is an event log, not an access log: page heartbeats, snapshots and
    # stream reads are silent; only user actions and anything >= 400 gets a line.
    QUIET_PATHS = ("/api/status", "/api/state", "/health", "/api/events", "/thumb",
                   "/favicon.ico", "/resolve")
    QUIET_EXT = (".html", ".htm", ".css", ".js", ".png", ".jpg", ".jpeg", ".ico", ".svg", ".woff2")

    def _logworthy(self) -> bool:
        path, _, query = self.path.partition("?")
        if path in self.QUIET_PATHS:
            return False
        if path.startswith("/media") and not os.environ.get("YTRQ_LOG_MEDIA"):
            return False                      # stream reads; set YTRQ_LOG_MEDIA=1 to see them
        if path.endswith(self.QUIET_EXT):
            return False
        if path == "/api/cmd" and "since=" in query:
            return False                      # a page's command cursor, not a user action
        if path == "/api/queue" and "v=" not in query:
            return False                      # queue snapshot read
        return True

    def log_request(self, code="-", size="-"):
        try:
            numeric = int(code)
        except (TypeError, ValueError):
            numeric = 0
        if 0 < numeric < 400 and not self._logworthy():
            return
        super().log_request(code, size)

    # ---- routing ---------------------------------------------------------- #
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        route = parsed.path.rstrip("/") or "/"

        try:
            if route == "/health":
                return self._json({"ok": True, "port": self.server.server_address[1], "build": build_id(),
                                   "ffmpeg": bool(FFMPEG), "root": HERE,
                                   "ytdlp": ytdlp_label() if YTDLP else None})
            if route == "/resolve":
                return self._resolve(qs)
            if route == "/mux":
                return self._mux(qs)
            if route == "/mux/state":
                return self._mux_state(qs)
            if route == "/media":
                return self._media(qs)
            if route == "/api/state":
                return self._api_state(qs)
            if route == "/api/cmd":
                return self._api_poll_cmd(qs)          # POST variant lives in do_POST
            if route == "/api/events":
                return self._sse(qs)
            if route == "/api/queue":
                # GET /api/queue?v=ID&by=name queues (Streamer.bot can only do GET);
                # GET /api/queue with no v just returns the snapshot
                adding = any((qs.get(k) or [""])[0].strip() for k in self.QUEUE_KEYS)
                return self._api_queue_add(qs) if adding else self._api_queue_get(qs)
            if route in ("/api/queue/add", "/api/queue/push"):     # GET form: curl/Streamer.bot
                return self._api_queue_add(qs)
            if route == "/api/queue/dismiss":
                return self._json({"ok": True, "removed": queue_dismiss(), **_queue_snapshot()})
            if route == "/api/queue/select":
                uid = (qs.get("uid") or [""])[0].strip()
                vid = normalize_video_id((qs.get("v") or qs.get("id") or [""])[0])
                item = queue_select(vid, uid) if (vid or uid) else None
                if not item:
                    return self._err("that video is not in the queue", 404)
                return self._json({"ok": True, "current": item, **_queue_snapshot()})
            if route == "/api/queue/remove":
                uid = (qs.get("uid") or [""])[0].strip()
                vid = normalize_video_id((qs.get("v") or qs.get("id") or [""])[0])
                removed = queue_remove(vid, uid) if (vid or uid) else None
                if not removed:
                    return self._err("that video is not in the queue", 404)
                return self._json({"ok": True, "removed": removed, **_queue_snapshot()})
            if route == "/api/queue/music":
                uid = (qs.get("uid") or [""])[0].strip()
                raw = (qs.get("on") or [""])[0].strip().lower()
                on = raw not in ("0", "false", "off", "no")
                item = queue_set_music(uid, on) if uid else None
                if not item:
                    return self._err("that video is not in the queue", 404)
                return self._json({"ok": True, "item": item, **_queue_snapshot()})
            if route == "/api/music/volume":
                raw = (qs.get("vol") or qs.get("volume") or qs.get("v") or [""])[0].strip()
                mute_raw = (qs.get("mute") or [""])[0].strip().lower()
                vol = None
                if raw:
                    try:
                        vol = float(raw)
                    except ValueError:
                        return self._err("vol must be 0-1", 400)
                muted = None if not mute_raw else mute_raw in ("1", "true", "on", "yes")
                if vol is None and muted is None:
                    return self._json({"ok": True, "musicVolume": MUSIC_VOLUME,
                                       "musicMuted": MUSIC_MUTED})
                return self._json({"ok": True, **set_music_volume(vol, muted)})
            if route == "/api/autoplay":
                raw = (qs.get("on") or qs.get("v") or ["toggle"])[0].strip().lower()
                if raw in ("1", "true", "on", "yes"):
                    want = True
                elif raw in ("0", "false", "off", "no"):
                    want = False
                else:
                    with QUEUE_LOCK:
                        want = not AUTOPLAY
                return self._json({"ok": True, "autoplay": set_autoplay(want)})
            if route == "/api/queue/clear":
                n = queue_clear()
                return self._json({"ok": True, "cleared": n, **_queue_snapshot()})
            if route == "/api/cmd/send":                           # GET command form
                return self._api_cmd_send(qs)
            if route == "/api/refresh":
                # a hook for anything outside the pages - a launcher after a deploy, a bot
                # action, or you from a browser tab - to make every open source reload
                role = (qs.get("role") or [""])[0] or None
                with SUB_LOCK:
                    listeners = len([s for s in SUBS if not role or s["role"] == role])
                publish("refresh", {"build": build_id(), "at": time.time()}, role=role)
                print(f"  refresh -> {listeners} page(s)" + (f" (role={role})" if role else ""))
                sys.stdout.flush()
                return self._json({"ok": True, "notified": listeners, "build": build_id()})
            if route in ("/api/play", "/api/pause", "/api/toggle", "/api/restart"):
                action = route[len("/api/"):]
                return self._api_post_cmd({"action": action,
                                           "target": (qs.get("target") or ["all"])[0]})
            if route == "/thumb":
                return self._thumb(qs)
            if route.startswith("/api/"):
                return self._err("unknown api route " + route, 404)
            # ---- the pages, and nothing else: www/ is the web root --------------- #
            if route in ("/", "/player.html"):
                return self._page(PAGE)                    # a source URL with no arguments
            if route == "/dock":
                return self._page(DOCK)
            if route in ("/sync", "/sync-test", "/sync-test.html"):
                return self._page(SYNC_PAGE)
            # legacy URL from before the rename, so an existing OBS source keeps working
            if route in ("/yt-obs.html", "/yt-obs-dock.html"):
                return self._page(DOCK if route.endswith("-dock.html") else PAGE)
            return self._err(f"not found: {route}" + _query_hint(route.lstrip("/")), 404)
        except ResolveError as exc:
            self._err(str(exc), 400)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:                                  # noqa: BLE001
            try:
                self._err(f"{type(exc).__name__}: {exc}", 500)
            except OSError:
                pass

    # ---- remote control (dock <-> player) --------------------------------- #
    def _api_state(self, qs):
        self._json({"ok": True, "seq": SEQ, "players": _players_snapshot()})

    def _api_poll_cmd(self, qs):
        pid = (qs.get("pid") or [""])[0]
        _warn_stale_client(pid)
        try:
            since = int((qs.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        with STATE_LOCK:
            cur = SEQ
            # since < 0 means "first contact": hand over the sequence, never replay old clicks.
            # since == 0 is a real cursor (server may have restarted and reset SEQ).
            cmds = [c for c in CMDS
                    if since >= 0 and c["seq"] > since and c["target"] in ("", "all", pid)]
        self._json({"ok": True, "seq": cur, "cmds": cmds})

    def _api_post_status(self, body):
        pid = str(body.get("pid") or "")[:48] or "player"
        body["pid"] = pid
        body["ts"] = time.time()
        with STATE_LOCK:
            PLAYERS[pid] = body
        # the build rides the heartbeat as well: a page that misses the one-off 'build'
        # event still notices within one beat
        publish("state", {"players": _players_snapshot(), "build": build_id()})
        self._json({"ok": True, "seq": SEQ})

    def _api_post_cmd(self, body):
        action = str(body.get("action") or "")
        if action not in CMD_ACTIONS:
            return self._err(f"unknown action {action!r}", 400)
        entry = {
            "seq": _next_seq(),
            "action": action,
            "value": body.get("value"),
            "target": str(body.get("target") or "all")[:48],
            "ts": round(time.time(), 3),
        }
        with STATE_LOCK:
            CMDS.append(entry)
            del CMDS[:-300]
        target = entry["target"]
        # "all" is not a pid: publish() already treats it as broadcast, and the listener
        # count has to do the same or every broadcast looks like nobody is listening
        pid_target = None if target in ("", "all") else target
        publish("cmd", entry, role="player", pid=pid_target)
        with SUB_LOCK:
            listeners = [s for s in SUBS if s["role"] == "player"
                         and (pid_target is None or not s["pid"] or s["pid"] == pid_target)]
        if not listeners:
            _remember_pending(entry)      # nobody listening: hand it to the next source
        shown = entry["value"] if entry["value"] is not None else ""
        reached = f"{len(listeners)} source(s)" if listeners else "NO SOURCE - held for the next one"
        print(f"  cmd #{entry['seq']} {action} {shown} -> {entry['target']}  ({reached})")
        sys.stdout.flush()
        self._json({"ok": True, "seq": entry["seq"]})

    # ---- push channel ------------------------------------------------------ #
    def _sse(self, qs):
        """text/event-stream: dock gets queue/state/notice, a player gets its cmds."""
        role = (qs.get("role") or ["dock"])[0]
        pid = (qs.get("pid") or [""])[0]
        sub = {"q": queue_mod.Queue(maxsize=256), "role": role, "pid": pid}

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()
        self.close_connection = True

        with SUB_LOCK:
            SUBS.append(sub)
        who = f"{role}" + (f" '{pid}'" if pid else "")
        print(f"  + {who} connected   (build {build_id()})")
        if role == "dock":
            with STATE_LOCK:
                live = len(PLAYERS)
            if not live:
                print("    no browser source is reporting yet - is the source in the active scene?")
                print("    (a source on an old build shows nothing here - right-click it -> Refresh)")
        sys.stdout.flush()
        try:
            self._emit("hello", {"role": role, "seq": SEQ, "version": QUEUE_VERSION})
            self._emit("queue", _queue_snapshot())
            if role == "dock":
                self._emit("state", {"players": _players_snapshot(), "build": build_id()})
            else:
                pending = _take_pending()      # a play pressed while we were away
                if pending:
                    self._emit("cmd", pending)
            while True:
                try:
                    event, payload = sub["q"].get(timeout=10)
                except queue_mod.Empty:
                    # a real event, not an SSE comment: pages cannot see comments, and a
                    # silent socket is exactly how an OBS dock stops updating without
                    # ever firing onerror
                    self._emit("ping", {"build": build_id()})   # json, so pages can read it
                    continue
                self._write_event(event, payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        except Exception as exc:                                  # noqa: BLE001
            print(f"  ! sse error: {type(exc).__name__}: {exc}")
        finally:
            with SUB_LOCK:
                if sub in SUBS:
                    SUBS.remove(sub)
            print(f"  - {who} disconnected")
            sys.stdout.flush()

    def _emit(self, event, data):
        self._write_event(event, json.dumps(data))

    def _write_event(self, event, payload):
        self.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _api_cmd_send(self, qs):
        """GET /api/cmd/send?action=toggle&value=&target=all — for GET-only clients."""
        action = ((qs.get("action") or [""])[0] or "").strip()
        body = {"action": action, "target": (qs.get("target") or ["all"])[0]}
        raw = (qs.get("value") or qs.get("v") or [None])[0]
        if raw is not None:
            try:
                body["value"] = float(raw)
            except (TypeError, ValueError):
                body["value"] = raw
        return self._api_post_cmd(body)

    def _api_queue_get(self, qs):
        self._json({"ok": True, **_queue_snapshot()})

    QUEUE_KEYS = ("v", "id", "url", "video", "link", "vid")

    def _first_param(self, qs, body):
        for key in self.QUEUE_KEYS:
            if body.get(key):
                return str(body[key])
        for key in self.QUEUE_KEYS:
            vals = qs.get(key) or []
            if vals and vals[0].strip():
                return vals[0]
        return ""

    def _api_queue_add(self, qs, body=None):
        qs = qs or {}
        body = body or {}
        raw = self._first_param(qs, body)
        vid = normalize_video_id(raw)
        if not vid:
            shown = (raw or "").strip()[:70]
            text = (f"no video id in '{shown or '(empty)'}' — "
                    "send ?v=<11-char id>")
            print(f"  ! queue rejected: {shown or '(empty)'!r}")
            sys.stdout.flush()
            # tell the dock too, so a bad bot/Streamer.bot call is impossible to miss
            publish("notice", {"level": "error", "text": text})
            return self._err(text, 400)
        who = (body.get("by") or body.get("user") or body.get("username")
               or body.get("suggested_by") or (qs.get("by") or [""])[0])
        autoplay = bool(body.get("autoplay")) or (qs.get("play") or ["0"])[0] in ("1", "true", "yes")
        item = queue_add(vid, autoplay, str(who or ""))
        self._json({"ok": True, "added": item, **_queue_snapshot()})

    def _thumb(self, qs):
        vid = normalize_video_id((qs.get("id") or qs.get("v") or [""])[0])
        if not vid:
            return self._err("bad thumbnail id", 400)
        data = fetch_thumb(vid)
        if not data:
            return self._err("thumbnail not available", 404)
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_POST(self):
        route = urlparse(self.path).path.rstrip("/") or "/"
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except Exception:
            return self._err("body must be a JSON object", 400)
        try:
            if route == "/api/status":
                return self._api_post_status(body)
            if route == "/api/cmd":
                return self._api_post_cmd(body)
            if route in ("/api/queue", "/api/queue/add"):
                return self._api_queue_add(None, body)
            if route == "/api/queue/dismiss":
                return self._json({"ok": True, "removed": queue_dismiss(), **_queue_snapshot()})
            if route == "/api/queue/clear":
                return self._json({"ok": True, "cleared": queue_clear(), **_queue_snapshot()})
            self._err("unknown route " + route, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:                                  # noqa: BLE001
            try:
                self._err(f"{type(exc).__name__}: {exc}", 500)
            except OSError:
                pass

    # ---- endpoints -------------------------------------------------------- #
    def _page(self, path=PAGE):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._err(f"{os.path.basename(path)} is missing from www/ ({path})", 500)
        body = inject_build(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _resolve(self, qs):
        vid = (qs.get("v") or [""])[0].strip()
        max_h = _parse_max((qs.get("max") or qs.get("q") or ["1080"])[0])
        mux = (qs.get("mux") or ["0"])[0] in ("1", "true", "yes")
        info = resolve(vid, max_h, mux)
        self._json({"ok": True, **info})

    # ---- muxed single-file playback ---------------------------------------- #
    def _mux_state(self, qs):
        vid = normalize_video_id((qs.get("v") or qs.get("id") or [""])[0])
        if not vid:
            return self._err("bad video id", 400)
        max_h = _parse_max((qs.get("max") or ["1080"])[0])
        aoffset = parse_aoffset((qs.get("aoffset") or qs.get("audio-offset") or [""])[0])
        state = start_mux(vid, max_h, aoffset)   # starts it if idle, otherwise reports progress
        state.update(ok=True, ffmpeg=bool(FFMPEG), video=vid, max=max_h, aoffset=aoffset,
                     src=f"/mux?v={vid}&max={max_h}" + (f"&aoffset={aoffset}" if aoffset else ""))
        self._json(state)

    def _mux(self, qs):
        vid = normalize_video_id((qs.get("v") or qs.get("id") or [""])[0])
        if not vid:
            return self._err("bad video id", 400)
        max_h = _parse_max((qs.get("max") or ["1080"])[0])
        aoffset = parse_aoffset((qs.get("aoffset") or qs.get("audio-offset") or [""])[0])
        path = _mux_path(vid, max_h, aoffset)
        state = _mux_status(path)
        if state.get("state") != "ready":
            if state.get("state") == "idle":
                start_mux(vid, max_h, aoffset)
            return self._err(f"not ready ({state.get('state')})", 409)
        self._serve_file(path, "video/mp4")

    def _serve_file(self, path, ctype="application/octet-stream"):
        """Local file with Range support, so the player can seek and loop normally."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return self._err("file is gone", 404)

        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            first, _, last = spec.partition("-")
            try:
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:                                  # "bytes=-500" -> tail
                    start = max(0, size - int(last))
            except ValueError:
                start, end = 0, size - 1
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "max-age=300")
        self._cors()
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _media(self, qs):
        vid = (qs.get("v") or [""])[0].strip()
        kind = (qs.get("k") or ["video"])[0]
        if kind not in ("video", "audio", "mux"):
            return self._err("k must be video, audio or mux", 400)
        max_h = _parse_max((qs.get("max") or qs.get("q") or ["1080"])[0])
        mux = (qs.get("mux") or ["0"])[0] in ("1", "true", "yes")
        info = resolve(vid, max_h, mux)
        stream = info.get("muxed") if (kind == "mux" or not info.get("video")) else info.get(kind)
        if not stream:
            return self._err(f"no {kind} stream for this video", 404)
        self._stream(stream, kind if kind in ("video", "audio") else "video")

    def _stream(self, stream: dict, kind: str):
        headers = {"User-Agent": stream["http_headers"].get("User-Agent", "Mozilla/5.0"),
                   "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
                   "Accept-Encoding": "identity"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        req = urllib.request.Request(stream["url"], headers=headers)
        started = time.time()
        try:
            upstream = urllib.request.urlopen(req, timeout=45)
        except urllib.error.HTTPError as exc:
            return self._err(f"upstream {exc.code} {exc.reason} (stream URL may have expired, reload)", 502)
        except Exception as exc:                                   # noqa: BLE001
            return self._err(f"upstream unreachable: {exc}", 502)

        with upstream:
            status = upstream.status
            self.send_response(status if status in (200, 206) else 200)
            self.send_header("Content-Type", MIME.get((kind, stream.get("ext")), "application/octet-stream"))
            for hdr in ("Content-Length", "Content-Range", "Accept-Ranges"):
                val = upstream.headers.get(hdr)
                if val:
                    self.send_header(hdr, val)
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()

            if self.command == "HEAD":
                return

            sent = 0
            try:
                while True:
                    chunk = upstream.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass   # player seeked away / closed the socket - normal
            except Exception as exc:                              # noqa: BLE001
                print(f"  ! media stream broke after {sent} bytes: {type(exc).__name__}: {exc}")
                sys.stdout.flush()
            if not sent and self.command != "HEAD":
                print(f"  ! media sent 0 bytes for {kind} (upstream {status}, "
                      f"len {upstream.headers.get('Content-Length')})")
                sys.stdout.flush()


def _parse_max(raw: str) -> int:
    raw = (raw or "").lower().strip()
    if raw in ("best", "max", "source", "0", ""):
        return 100000
    raw = re.sub(r"p.*$", "", raw)      # "1080p60" is a height + frame rate, not 108060
    try:
        val = int(float(raw))
    except ValueError:
        return 1080
    return val if val > 0 else 1080


def main(argv):
    port = 8765
    host = "127.0.0.1"
    args = argv[1:]
    for i, arg in enumerate(args):
        if arg == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
        elif arg.startswith("--port="):
            port = int(arg.split("=", 1)[1])
        elif arg == "--host" and i + 1 < len(args):
            host = args[i + 1]

    print("=" * 62)
    print(" Request-Queue resolver")
    print("=" * 62)
    print(f" yt-dlp : {ytdlp_label()}")
    print(f" ffmpeg : {FFMPEG or 'NOT FOUND (single-stream mux disabled, A/V runs as two tracks)'}")
    print(f" page   : {PAGE} ({'found' if os.path.isfile(PAGE) else 'MISSING'})")
    if not YTDLP:
        print()
        print(" [!] yt-dlp is missing, so no entry can be looked up or played.")
        print("     Fix it one of two ways:")
        print("       - run start-resolver.bat again with a working internet connection, or")
        print("       - put yt-dlp.exe (from its github releases) next to resolver.py.")
        print("     doctor.bat in this folder prints what is missing.")
    try:
        os.makedirs(MUX_DIR, exist_ok=True)
        cleanup_mux()
    except OSError:
        pass

    httpd = None
    for candidate in range(port, port + 12):
        try:
            httpd = ThreadingHTTPServer((host, candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if httpd is None:
        print(f" [!] no free port in {port}-{port + 11}. Close the other resolver and retry.")
        return 1

    httpd.daemon_threads = True
    servers = [httpd]

    # Windows resolves "localhost" to ::1 first, so also listen on IPv6 loopback -
    # otherwise http://localhost:8765/ from Streamer.bot or a browser just fails.
    if host in ("127.0.0.1", "localhost"):
        try:
            v6 = _V6Server(("::1", port), Handler)
            v6.daemon_threads = True
            servers.append(v6)
        except OSError:
            pass

    threading.Thread(target=watch_build, daemon=True).start()
    print(f" listening on http://{host}:{port}" + (f"  and  http://localhost:{port}" if len(servers) > 1 else ""))
    print(f" serving      : {HERE}")
    print(f" build        : {build_id()}")
    print(f" OBS source   : http://{host}:{port}/player.html")
    print(f" OBS dock     : http://{host}:{port}/dock")
    print(" console shows your API calls and errors only - page heartbeats are silent.")
    print(" keep this window open while streaming. Ctrl+C to stop.")
    print("=" * 62)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n stopped.")
    finally:
        for srv in servers:
            srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
