"""Behaviour tests for update.py — a local fake github, no network, no git.

The updater is driven as a subprocess inside a throwaway folder, because it works relative
to its own location.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "update.py")


def make_tarball(files: dict[str, str], root: str = "owner-repo-abc1234") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(f"{root}/{name}")
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeGitHub:
    """Answers /repos/<slug>/releases/latest and one download URL."""

    def __init__(self):
        self.release: dict | None = None
        self.payload: bytes = b""
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.endswith("/releases/latest"):
                    if fake.release is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    body = json.dumps(fake.release).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/dl/"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(fake.payload)))
                    self.end_headers()
                    self.wfile.write(fake.payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, fmt, *args):   # keep the test output quiet
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def publish(self, tag: str, files: dict[str, str]) -> None:
        self.payload = make_tarball(files)
        self.release = {"tag_name": tag,
                        "tarball_url": f"{self.api}/dl/{tag}.tar.gz",
                        "assets": []}

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class Update(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.addCleanup(self.gh.close)
        self.dir = tempfile.mkdtemp(prefix="rq-update-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        shutil.copy(SCRIPT, os.path.join(self.dir, "update.py"))

    # -- helpers ---------------------------------------------------------
    def run_update(self):
        env = {**os.environ, "RQ_UPDATE_API": self.gh.api, "RQ_REPO": "owner/repo"}
        env.pop("RQ_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        return subprocess.run([sys.executable, os.path.join(self.dir, "update.py")],
                              cwd=self.dir, capture_output=True, text=True, env=env, timeout=120)

    def read(self, rel):
        with open(os.path.join(self.dir, rel), encoding="utf-8") as fh:
            return fh.read()

    def write(self, rel, text):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path) or self.dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    # -- cases -----------------------------------------------------------
    def test_a_first_run_installs_the_release(self):
        self.gh.publish("v2.0.0", {"resolver.py": "# new\n", "www/dock.html": "<html>\n"})
        out = self.run_update()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("first install -> v2.0.0", out.stdout)
        self.assertEqual(self.read("resolver.py"), "# new\n")
        self.assertEqual(self.read("www/dock.html"), "<html>\n")
        state = json.loads(self.read("update.state"))
        self.assertEqual(state["tag"], "v2.0.0")

    def test_the_same_release_is_not_downloaded_twice(self):
        self.gh.publish("v2.0.0", {"resolver.py": "# new\n"})
        self.run_update()
        out = self.run_update()
        self.assertEqual(out.returncode, 0)
        self.assertIn("already current", out.stdout)

    def test_a_newer_release_replaces_the_files(self):
        self.gh.publish("v2.0.0", {"resolver.py": "# one\n"})
        self.run_update()
        self.gh.publish("v2.1.0", {"resolver.py": "# two\n"})
        out = self.run_update()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("v2.0.0 -> v2.1.0", out.stdout)
        self.assertEqual(self.read("resolver.py"), "# two\n")

    def test_a_local_edit_stops_the_launch(self):
        self.gh.publish("v2.0.0", {"resolver.py": "# one\n", "www/dock.html": "<html>\n"})
        self.run_update()
        self.write("www/dock.html", "<!-- mine -->")
        self.gh.publish("v2.1.0", {"resolver.py": "# two\n", "www/dock.html": "<html>2\n"})

        out = self.run_update()
        self.assertEqual(out.returncode, 2)
        self.assertIn("local edits", out.stderr)
        self.assertIn("www/dock.html", out.stderr)
        self.assertEqual(self.read("www/dock.html"), "<!-- mine -->", "must not overwrite")
        self.assertEqual(self.read("resolver.py"), "# one\n", "must not half-update")

    def test_deleting_the_state_accepts_the_files_on_disk(self):
        self.gh.publish("v2.0.0", {"resolver.py": "# one\n"})
        self.run_update()
        self.write("resolver.py", "# mine\n")
        os.remove(os.path.join(self.dir, "update.state"))
        out = self.run_update()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("first install", out.stdout)

    def test_local_folders_are_left_alone(self):
        self.gh.publish("v2.0.0", {".venv/marker": "keep", "resolver.py": "# new\n"})
        os.makedirs(os.path.join(self.dir, ".venv"))
        self.write(".venv/marker", "keep")
        out = self.run_update()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.read(".venv/marker"), "keep")

    def test_no_release_yet_is_not_an_error(self):
        out = self.run_update()          # the fake answers 404
        self.assertEqual(out.returncode, 0)
        self.assertIn("no release published", out.stdout)

    def test_a_release_without_the_project_is_refused(self):
        self.gh.publish("v9.9.9", {"something-else.txt": "nope\n"})
        out = self.run_update()
        self.assertEqual(out.returncode, 0)
        self.assertIn("did not look like this project", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "something-else.txt")))

    def test_an_unreachable_api_still_starts(self):
        env = {**os.environ, "RQ_UPDATE_API": "http://127.0.0.1:9", "RQ_REPO": "owner/repo"}
        out = subprocess.run([sys.executable, os.path.join(self.dir, "update.py")],
                             cwd=self.dir, capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(out.returncode, 0)
        self.assertIn("cannot reach github", out.stdout)


if __name__ == "__main__":
    unittest.main()
