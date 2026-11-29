#!/usr/bin/env python3
"""Local-only HTTP server for the running dashboard.

    GET  /                  → index.html (freshly built, Cache-Control: no-store)
    GET  /data              → runs_data.json (no-store; add ?t=... to cache-bust)
    GET  /archive/YYYY.html → frozen year snapshots
    POST /sync              → runs run_sync.sh incremental and returns the
                              freshly built data in the response

Bookmark http://localhost:5050/ for an always-fresh view that avoids the
HTTPS → http://localhost mixed-content problem of the GitHub Pages copy.

Binds to 127.0.0.1 only and rejects any request whose client address isn't
loopback. POST /sync additionally requires an allowed Origin (when the
browser sends one) and a custom header, so other websites can't trigger it.
"""

import json
import re
import subprocess
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HOST = "127.0.0.1"
PORT = 5050
PROJECT_DIR = Path("/Users/davidjesse/running-dashboard")
RUN_SYNC = PROJECT_DIR / "run_sync.sh"
DATA_FILE = PROJECT_DIR / "runs_data.json"
INDEX_FILE = PROJECT_DIR / "index.html"
ARCHIVE_DIR = PROJECT_DIR / "archive"
LOG_FILE = Path.home() / "running-dashboard-sync.log"
SYNC_TIMEOUT_SECONDS = 300

LOOPBACK_ADDRESSES = {"127.0.0.1", "::1"}
ALLOWED_ORIGINS = {
    "https://emaildavidjesse-blip.github.io",   # GitHub Pages copy
    f"http://localhost:{PORT}",
    f"http://127.0.0.1:{PORT}",
}
# run_sync.sh exit codes
EXIT_OK, EXIT_PUSH_FAILED, EXIT_BUSY = 0, 3, 4

_sync_lock = threading.Lock()


def log(message: str) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LOG_FILE.open("a") as f:
        f.write(f"[{timestamp}] {message}\n")


def latest_run(data: dict):
    runs = [r for k, v in data.items() if k.isdigit() for r in v if r.get("date")]
    if not runs:
        return None
    best = max(runs, key=lambda r: r["date"])
    return {"date": best["date"], "miles": best["miles"]}


class SyncHandler(BaseHTTPRequestHandler):
    server_version = "RunningDashboardSyncServer/2.0"

    # ── helpers ──────────────────────────────────────────────
    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _reject_non_loopback(self) -> bool:
        if self.client_address[0] not in LOOPBACK_ADDRESSES:
            log(f"REJECTED non-loopback request from {self.client_address[0]}")
            self._send_json(403, {"success": False, "message": "Forbidden: localhost only"})
            return True
        return False

    # ── routes ───────────────────────────────────────────────
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Dashboard-Sync")
        # Chrome Private Network Access: public HTTPS page → localhost
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self):
        if self._reject_non_loopback():
            return
        path = urlsplit(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._send(200, INDEX_FILE.read_bytes(), "text/html; charset=utf-8")
            elif path in ("/data", "/runs_data.json"):
                self._send(200, DATA_FILE.read_bytes(), "application/json")
            elif re.fullmatch(r"/archive/\d{4}\.html", path):
                f = ARCHIVE_DIR / path.rsplit("/", 1)[1]
                if f.is_file():
                    self._send(200, f.read_bytes(), "text/html; charset=utf-8")
                else:
                    self._send_json(404, {"message": "No such archive"})
            else:
                self._send_json(404, {"message": "Not found"})
        except OSError as exc:
            self._send_json(500, {"message": str(exc)})

    def do_POST(self):
        if self._reject_non_loopback():
            return
        if urlsplit(self.path).path != "/sync":
            self._send_json(404, {"success": False, "message": "Not found"})
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            log(f"REJECTED /sync from disallowed origin {origin}")
            self._send_json(403, {"success": False, "message": f"Origin {origin} not allowed"})
            return
        if self.headers.get("X-Dashboard-Sync") != "1" and origin is not None:
            self._send_json(403, {"success": False, "message": "Missing X-Dashboard-Sync header"})
            return

        if not _sync_lock.acquire(blocking=False):
            self._send_json(409, {"success": False, "message": "A sync is already running — try again shortly"})
            return
        try:
            self._run_sync()
        finally:
            _sync_lock.release()

    def _run_sync(self):
        log(f"Refresh button triggered local sync (origin {self.headers.get('Origin') or 'none'})")
        try:
            result = subprocess.run(
                ["/bin/bash", str(RUN_SYNC), "incremental"],
                cwd=str(PROJECT_DIR), capture_output=True, text=True,
                timeout=SYNC_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            log(f"Local sync trigger TIMED OUT after {SYNC_TIMEOUT_SECONDS}s")
            self._send_json(500, {"success": False, "message": "Sync timed out"})
            return
        except Exception as exc:
            log(f"Local sync trigger ERROR: {exc}")
            self._send_json(500, {"success": False, "message": str(exc)})
            return

        rc = result.returncode
        if rc == EXIT_BUSY:
            log("Local sync trigger: another sync already running")
            self._send_json(409, {"success": False, "message": "Another sync (e.g. the daily 6am one) is running — try again shortly"})
            return
        if rc not in (EXIT_OK, EXIT_PUSH_FAILED):
            log(f"Local sync trigger finished: FAILED (exit {rc})")
            self._send_json(500, {"success": False,
                                  "message": f"Sync failed (run_sync.sh exit {rc}) — see ~/running-dashboard-sync.log"})
            return

        try:
            data = json.loads(DATA_FILE.read_text())
        except Exception as exc:
            log(f"Local sync trigger: could not read {DATA_FILE.name}: {exc}")
            self._send_json(500, {"success": False, "message": f"Synced but could not read data: {exc}"})
            return

        push_failed = rc == EXIT_PUSH_FAILED
        log(f"Local sync trigger finished: {'success' if not push_failed else 'data synced, git push FAILED'} (exit {rc})")
        self._send_json(200 if not push_failed else 502, {
            "success": not push_failed,
            "pushFailed": push_failed,
            "message": "Sync completed" if not push_failed else "Data synced locally but git push failed",
            "latestRun": latest_run(data),
            "data": data,
        })

    def log_message(self, format, *args):
        # Suppress default stderr access logging; trigger logging happens above.
        pass


def main():
    server = ThreadingHTTPServer((HOST, PORT), SyncHandler)
    print(f"sync_server.py listening on http://{HOST}:{PORT} (GET /, GET /data, POST /sync)")
    log(f"sync_server.py started, listening on {HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        log("sync_server.py stopped")
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
