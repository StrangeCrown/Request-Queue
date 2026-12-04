"""Behaviour tests for resolver.py - stdlib only, no network, no yt-dlp.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import resolver  # noqa: E402


class _Stub:
    """A googlevideo stand-in that can lie about how much of a range it sent."""

    def __init__(self, size: int, short: bool = False):
        self.size = size
        self.short = short
        self.server = None

    def __enter__(self):
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                rng = self.headers.get("Range", "")
                if rng == "bytes=0-0":                       # the size probe
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 0-0/{stub.size}")
                    self.send_header("Content-Length", "1")
                    self.end_headers()
                    self.wfile.write(b"\x00")
                    return
                start, end = (int(x) for x in rng.split("=")[1].split("-"))
                want = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{stub.size}")
                self.send_header("Content-Length", str(want))
                self.end_headers()
                # a dying connection: headers promise the whole range, the body stops early
                self.wfile.write(b"\xAB" * (want // 10 if stub.short else want))
                self.close_connection = True

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/stream"
        return self

    def __exit__(self, *exc):
        assert self.server is not None
        self.server.shutdown()
        self.server.server_close()
        return False


class RangeIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = os.path.join(self.tmp.name, "stream.bin")

    def tearDown(self):
        self.tmp.cleanup()

    def test_complete_ranges_produce_the_whole_file(self):
        with _Stub(64 * 1024) as stub:
            got = resolver.download_stream({"url": stub.url, "http_headers": {}}, self.dest)
        self.assertEqual(got, 64 * 1024)
        with open(self.dest, "rb") as fh:
            data = fh.read()
        self.assertEqual(len(data), 64 * 1024)
        self.assertEqual(set(data), {0xAB})

    def test_a_truncated_range_raises_instead_of_zero_filling(self):
        # the old code returned the advertised size here and left 90% zeros in the file
        with _Stub(1_048_576, short=True) as stub:
            with self.assertRaises(Exception):
                resolver.download_stream({"url": stub.url, "http_headers": {}}, self.dest)


class MuxClaim(unittest.TestCase):
    """start_mux must hand exactly one worker per file, however many callers arrive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._dir = resolver.MUX_DIR
        self._worker = resolver._mux_worker
        self._state = dict(resolver.MUX_STATE)
        resolver.MUX_DIR = self.tmp.name
        resolver.MUX_STATE.clear()
        self.launches = []

        def fake_worker(vid, max_h, path, aoffset=0.0):
            self.launches.append(path)
            time.sleep(0.3)

        resolver._mux_worker = fake_worker

    def tearDown(self):
        resolver.MUX_DIR = self._dir
        resolver._mux_worker = self._worker
        resolver.MUX_STATE.clear()
        resolver.MUX_STATE.update(self._state)
        self.tmp.cleanup()

    def test_concurrent_callers_claim_one_worker(self):
        barrier = threading.Barrier(6)
        results: list[dict] = []

        def hit():
            barrier.wait()
            results.append(resolver.start_mux("dQw4w9WgXcQ", 1080, 0.0))

        threads = [threading.Thread(target=hit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.launches), 1, "one video must never get two mux workers")
        self.assertTrue(all(s.get("state") in ("running", "ready") for s in results))

    def test_a_finished_file_is_not_rebuilt(self):
        path = resolver._mux_path("dQw4w9WgXcQ", 1080, 0.0)
        with open(path, "wb") as fh:
            fh.write(b"x" * 40000)
        state = resolver.start_mux("dQw4w9WgXcQ", 1080, 0.0)
        self.assertEqual(state["state"], "ready")
        self.assertEqual(self.launches, [])


class Parsing(unittest.TestCase):
    def test_max_accepts_a_frame_rate_suffix(self):
        self.assertEqual(resolver._parse_max("1080p60"), 1080)
        self.assertEqual(resolver._parse_max("720p"), 720)
        self.assertEqual(resolver._parse_max("1440"), 1440)
        self.assertEqual(resolver._parse_max("best"), 100000)
        self.assertEqual(resolver._parse_max("nonsense"), 1080)

    def test_aoffset_units_and_clamping(self):
        self.assertEqual(resolver.parse_aoffset("0.2"), 0.2)
        self.assertEqual(resolver.parse_aoffset("-0.15"), -0.15)
        self.assertEqual(resolver.parse_aoffset("200ms"), 0.2)
        self.assertEqual(resolver.parse_aoffset("banana"), 0.0)
        self.assertEqual(resolver.parse_aoffset("9"), 2.0)          # clamped

    def test_video_ids_from_chat_messages(self):
        self.assertEqual(resolver.normalize_video_id("dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(resolver.normalize_video_id("https://youtu.be/dQw4w9WgXcQ?t=4"), "dQw4w9WgXcQ")
        self.assertEqual(resolver.normalize_video_id("!queue https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                         "dQw4w9WgXcQ")
        self.assertEqual(resolver.normalize_video_id("!queue nope"), "")


MUX_PAYLOAD = b"MUXTEST01" + bytes(range(256)) * 156 + b"-tail-"      # ~39 KB, > the 20 KB floor


class _Server(unittest.TestCase):
    """A temp project dir (www/ + cache) behind the real handler, on a real socket."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.www = os.path.join(self.tmp.name, "www")
        self.muxdir = os.path.join(self.tmp.name, "mux")
        os.makedirs(self.www)
        os.makedirs(self.muxdir)
        for name in ("player.html", "dock.html", "sync-test.html"):
            self._write(os.path.join(self.www, name), f"<html>{name} {{{{BUILD}}}}</html>")
        # secrets and source outside the web root; a non-page dropped inside it
        for rel in ("resolver.py", "cookies.txt", "start-resolver.bat"):
            self._write(os.path.join(self.tmp.name, rel), "secret")
        self._write(os.path.join(self.www, "notes.txt"), "secret")
        with open(os.path.join(self.muxdir, "dQw4w9WgXcQ-1080.mp4"), "wb") as fh:
            fh.write(MUX_PAYLOAD)

        self._saved = (resolver.WWW, resolver.PAGE, resolver.DOCK, resolver.SYNC_PAGE,
                       resolver.MUX_DIR, dict(resolver.MUX_STATE),
                       resolver._mux_worker, resolver.__dict__.get("print"))
        # never let a test start a real download: yt-dlp is importable next to this module
        resolver._mux_worker = lambda *a, **k: None
        resolver.print = lambda *a, **k: None          # the server logs to stdout
        resolver.WWW = self.www
        resolver.PAGE = os.path.join(self.www, "player.html")
        resolver.DOCK = os.path.join(self.www, "dock.html")
        resolver.SYNC_PAGE = os.path.join(self.www, "sync-test.html")
        resolver.MUX_DIR = self.muxdir
        resolver.MUX_STATE.clear()
        with resolver.SUB_LOCK:              # subscribers are module state: start each test clean
            resolver.SUBS.clear()

        class QuietHandler(resolver.Handler):
            def log_message(self, fmt, *args):
                pass

        self.httpd = resolver.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        (resolver.WWW, resolver.PAGE, resolver.DOCK, resolver.SYNC_PAGE,
         resolver.MUX_DIR, state, resolver._mux_worker, saved_print) = self._saved
        resolver.MUX_STATE.clear()
        resolver.MUX_STATE.update(state)
        if saved_print is None:
            del resolver.print
        else:
            resolver.print = saved_print
        with resolver.SUB_LOCK:
            resolver.SUBS.clear()
        self.tmp.cleanup()

    def get_full(self, path, range_header=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if range_header:
            req.add_header("Range", range_header)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read(), dict(exc.headers)

    def get(self, path):
        status, body, _ = self.get_full(path)
        return status, body


class ServedPages(_Server):
    """www/ is the web root: the three pages and nothing else, from anywhere."""

    def test_the_pages_are_served_with_a_build_stamp(self):
        for route, expected in (("/", b"player.html"), ("/player.html", b"player.html"),
                                ("/dock", b"dock.html"), ("/sync-test.html", b"sync-test.html")):
            status, body = self.get(route)
            self.assertEqual(status, 200, route)
            self.assertIn(expected, body, route)
            self.assertNotIn(b"{{BUILD}}", body, route)

    def test_the_legacy_obs_urls_still_open_the_pages(self):
        self.assertEqual(self.get("/yt-obs.html")[0], 200)
        self.assertEqual(self.get("/yt-obs-dock.html")[0], 200)

    def test_nothing_outside_www_is_reachable(self):
        for route in ("/cookies.txt", "/resolver.py", "/start-resolver.bat",
                      "/mux/dQw4w9WgXcQ-1080.mp4", "/files", "/formats", "/v/dQw4w9WgXcQ"):
            self.assertEqual(self.get(route)[0], 404, route)

    def test_a_non_page_inside_www_is_not_served_either(self):
        self.assertEqual(self.get("/notes.txt")[0], 404)


class PlaybackRoute(_Server):
    """/mux?v=... is how a video reaches the page: bytes and Range must keep working."""

    def test_the_mux_is_served_whole(self):
        status, body = self.get("/mux?v=dQw4w9WgXcQ&max=1080")
        self.assertEqual(status, 200)
        self.assertEqual(body, MUX_PAYLOAD)

    def test_the_mux_is_served_by_range(self):
        status, body, headers = self.get_full("/mux?v=dQw4w9WgXcQ&max=1080",
                                              range_header="bytes=100-1099")
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(headers.get("Content-Range"), f"bytes 100-1099/{len(MUX_PAYLOAD)}")
        self.assertEqual(body, MUX_PAYLOAD[100:1100])

    def test_a_tail_range_is_served(self):
        status, body, headers = self.get_full("/mux?v=dQw4w9WgXcQ&max=1080",
                                              range_header="bytes=-64")
        self.assertEqual(status, 206)
        self.assertEqual(body, MUX_PAYLOAD[-64:])
        self.assertEqual(headers.get("Content-Range"),
                         f"bytes {len(MUX_PAYLOAD) - 64}-{len(MUX_PAYLOAD) - 1}/{len(MUX_PAYLOAD)}")

    def test_an_unprepared_video_is_not_served(self):
        self.assertEqual(self.get("/mux?v=tAoME_aMm1w&max=1080")[0], 409)


class RouteContract(_Server):
    """The documented API stays, the routes the audit removed stay gone."""

    def test_documented_endpoints_answer(self):
        status, body = self.get("/api/queue?v=dQw4w9WgXcQ&by=chat")
        self.assertEqual(status, 200)
        uid = json.loads(body)["items"][0]["uid"]
        for route in ("/health", "/api/state", "/api/queue",
                      f"/api/queue/select?uid={uid}", f"/api/queue/music?uid={uid}&on=1",
                      f"/api/queue/music?uid={uid}&on=0", f"/api/queue/remove?uid={uid}",
                      "/api/music/volume?vol=0.5", "/api/autoplay?on=0",
                      "/api/cmd/send?action=mute&value=0", "/api/play", "/api/pause",
                      "/api/toggle", "/api/restart", "/api/cmd?since=0&pid=test", "/api/queue/clear"):
            status, _ = self.get(route)
            self.assertEqual(status, 200, route)

    def test_mutating_posts_answer(self):
        for path, payload in (("/api/status", {"pid": "probe", "state": "ready"}),
                              ("/api/cmd", {"action": "play"}),
                              ("/api/queue/add", {"v": "dQw4w9WgXcQ"})):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                         data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "text/plain"})
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(r.status, 200, path)

    def test_removed_routes_stay_removed(self):
        for route in ("/formats?v=dQw4w9WgXcQ", "/files", "/v/dQw4w9WgXcQ", "/index.html",
                      "/api/queue/play?uid=x", "/api/queue/drop?uid=x",
                      "/api/queue/pin?uid=x", "/api/music?vol=0.5"):
            self.assertEqual(self.get(route)[0], 404, route)

    def test_json_is_never_wrapped(self):
        status, body, headers = self.get_full("/api/queue?callback=alert")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Content-Type", "").startswith("application/json"))
        self.assertTrue(body.startswith(b"{"), body[:40])
        self.assertNotIn(b"alert(", body)


if __name__ == "__main__":
    unittest.main()


class Downloader(unittest.TestCase):
    """Where yt-dlp is looked for - the thing that made a fresh copy look broken."""

    def test_a_venv_console_script_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = os.path.join(tmp, ".venv", "Scripts" if os.name == "nt" else "bin")
            os.makedirs(scripts)
            exe = os.path.join(scripts, "yt-dlp.exe" if os.name == "nt" else "yt-dlp")
            open(exe, "wb").close()
            saved = resolver.HERE
            resolver.HERE = tmp
            try:
                self.assertEqual(resolver.find_ytdlp(), [exe])
            finally:
                resolver.HERE = saved

    def test_an_exe_beside_the_resolver_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "yt-dlp.exe" if os.name == "nt" else "yt-dlp")
            open(exe, "wb").close()
            saved = resolver.HERE
            resolver.HERE = tmp
            try:
                self.assertEqual(resolver.find_ytdlp(), [exe])
            finally:
                resolver.HERE = saved

    def test_the_label_says_how_it_runs(self):
        self.assertEqual(resolver.ytdlp_label_for([]), "NOT FOUND")
        self.assertEqual(resolver.ytdlp_label_for([r"C:\x\yt-dlp.exe"]), "yt-dlp.exe")
        self.assertEqual(resolver.ytdlp_label_for([sys.executable, "-m", "yt_dlp"]),
                         "python -m yt_dlp")

    def test_a_missing_downloader_says_what_to_do(self):
        saved = resolver.YTDLP
        resolver.YTDLP = []
        try:
            with self.assertRaises(resolver.ResolveError) as caught:
                resolver._run_ytdlp("dQw4w9WgXcQ")
        finally:
            resolver.YTDLP = saved
        self.assertIn("doctor.bat", str(caught.exception))
        self.assertIn("yt-dlp.exe", str(caught.exception))


class RefreshHook(_Server):
    """/api/refresh: one GET makes every open page reload itself."""

    def _listen(self, role):
        stream = urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/api/events?role={role}", timeout=10)
        seen = []

        def reader():
            try:
                for raw in stream:
                    line = raw.decode("utf-8", "replace").strip()
                    if line.startswith("event:"):
                        seen.append(line.split(":", 1)[1].strip())
                        if seen[-1] == "refresh":
                            return
            except Exception:                    # noqa: BLE001 - the stream is closed by tearDown
                pass

        threading.Thread(target=reader, daemon=True).start()
        time.sleep(0.4)                          # let the subscription register
        return stream, seen

    def test_an_open_page_is_told_to_reload(self):
        stream, seen = self._listen("dock")
        try:
            status, body = self.get("/api/refresh")
            self.assertEqual(status, 200)
            reply = json.loads(body)
            self.assertTrue(reply["ok"])
            self.assertGreaterEqual(reply["notified"], 1)
            self.assertTrue(str(reply["build"]))
            for _ in range(50):
                if "refresh" in seen:
                    break
                time.sleep(0.1)
            self.assertIn("refresh", seen)
        finally:
            stream.close()

    def test_it_is_a_plain_get_so_a_bot_can_call_it(self):
        status, body = self.get("/api/refresh")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["notified"], 0)   # nothing listening, still fine

    def test_a_role_only_reaches_that_role(self):
        dock, seen = self._listen("dock")
        try:
            reply = json.loads(self.get("/api/refresh?role=player")[1])
            self.assertEqual(reply["notified"], 0)
            time.sleep(0.6)
            self.assertNotIn("refresh", seen)
        finally:
            dock.close()
