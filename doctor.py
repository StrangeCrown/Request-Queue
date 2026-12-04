#!/usr/bin/env python3
"""
Print what this copy needs and what it found - run it when entries will not load or play.

    doctor.bat            (double-click; writes doctor.txt next to this file)

Every line is [ok] or [!!]; the last block says what to do about the [!!] ones. Nothing is
installed and nothing is changed.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("RQ_PORT") or 8765)
PROBE_ID = "dQw4w9WgXcQ"          # a long-lived video, used to see whether a lookup works
lines: list[str] = []


def say(ok: bool | None, text: str) -> None:
    mark = {True: "[ok]", False: "[!!]", None: "[--]"}[ok]
    print(f" {mark} {text}")
    lines.append(f"{mark} {text}")


def run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
        return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()
    except FileNotFoundError:
        return 127, "not found"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except OSError as exc:
        return 126, str(exc)


def first_line(text: str, limit: int = 150) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:limit]
    return "(no output)"


def check_python() -> None:
    say(True, f"python {sys.version.split()[0]}  ({sys.executable})")
    venv = os.path.join(HERE, ".venv")
    say(os.path.isdir(venv), f".venv {'present' if os.path.isdir(venv) else 'missing'}")
    for name in ("www/player.html", "www/dock.html", "resolver.py"):
        path = os.path.join(HERE, *name.split("/"))
        say(os.path.isfile(path), f"{name} {'found' if os.path.isfile(path) else 'MISSING'}")


def check_network() -> None:
    for host in ("www.youtube.com", "pypi.org", "api.github.com"):
        try:
            socket.create_connection((host, 443), 4).close()
            say(True, f"network: {host}:443 reachable")
        except OSError as exc:
            say(False, f"network: {host}:443 unreachable ({exc.__class__.__name__})")


def check_ytdlp() -> None:
    try:
        sys.path.insert(0, HERE)
        import resolver                                       # noqa: PLC0415
        cmd = list(resolver.YTDLP)
        label = resolver.ytdlp_label()
    except Exception as exc:                                  # noqa: BLE001
        say(None, f"could not read resolver.py ({exc.__class__.__name__})")
        cmd, label = [], "unknown"

    if not cmd:
        say(False, "yt-dlp: not found (no .venv copy, none on PATH, no importable yt_dlp)")
        return
    say(True, f"yt-dlp: {label}")

    code, out = run([*cmd, "--version"], timeout=60)
    say(code == 0, f"yt-dlp --version: {first_line(out, 40)}")

    code, out = run([*cmd, "--no-warnings", "--no-playlist", "--skip-download",
                     "--print", "%(title)s", f"https://www.youtube.com/watch?v={PROBE_ID}"],
                    timeout=90)
    if code == 0:
        say(True, f"lookup works: {first_line(out, 80)}")
    else:
        say(False, f"lookup failed: {first_line(out, 200)}")


def check_ffmpeg() -> None:
    try:
        sys.path.insert(0, HERE)
        import resolver                                       # noqa: PLC0415
        ffmpeg = resolver.FFMPEG
    except Exception:                                         # noqa: BLE001
        ffmpeg = shutil.which("ffmpeg") or ""

    if not ffmpeg:
        say(False, "ffmpeg: not found (video and audio play as two tracks instead of one file)")
        return
    code, out = run([ffmpeg, "-version"], timeout=30)
    say(code == 0, f"ffmpeg: {first_line(out, 60)}")


def check_resolver() -> None:
    url = f"http://127.0.0.1:{PORT}/health"
    try:
        with urllib.request.urlopen(url, timeout=4) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        say(False, f"resolver not answering on {PORT} ({exc.reason}) - start it first")
        return
    try:
        health = json.loads(body)
    except ValueError:
        say(False, f"something answers on {PORT} but it is not this resolver: {body[:120]}")
        return
    root = str(health.get("root") or "")
    same = os.path.normcase(os.path.normpath(root)) == os.path.normcase(os.path.normpath(HERE))
    say(True, f"resolver answers on {PORT} (build {health.get('build')}, "
              f"yt-dlp {health.get('ytdlp')}, ffmpeg {health.get('ffmpeg')})")
    say(same, f"it is serving {'this folder' if same else 'a different folder: ' + root}")


def main() -> int:
    print(" Request-Queue doctor")
    print("=" * 62)
    check_python()
    check_network()
    check_ytdlp()
    check_ffmpeg()
    check_resolver()

    bad = [line for line in lines if line.startswith("[!!]")]
    print()
    if not bad:
        print(" Everything this copy needs is here.")
    else:
        print(" What to do:")
        if any("yt-dlp: not found" in line or "lookup failed" in line or "yt-dlp --version" in line
               for line in bad):
            print("   - run start-resolver.bat with a working internet connection (it installs")
            print("     yt-dlp into .venv), or drop yt-dlp.exe next to resolver.py")
        if any("unreachable" in line for line in bad):
            print("   - this machine cannot reach the internet; entries cannot be looked up")
            print("     until it can (check the VM's network / DNS / proxy)")
        if any("ffmpeg: not found" in line for line in bad):
            print("   - optional: put ffmpeg.exe next to resolver.py for single-file playback")
        if any("not answering" in line for line in bad):
            print("   - the resolver is not running: double-click start-resolver.bat")

    try:
        with open(os.path.join(HERE, "doctor.txt"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        print("\n (saved to doctor.txt in this folder)")
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
