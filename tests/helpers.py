"""Shared test helpers: synthetic log zips and a fake probe server.

Test data is generated here, never taken from real downloads: real logs can
hold customer data that must not be committed.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
SORTER = os.path.join(SRC, "log_bucket_sorter.py")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

TS = "2026-03-19_11:20:{:02d}.344"


def make_log_zip(path: str, root: str = "TJS11120000135982 - RCA", extra: dict | None = None) -> str:
    """A small zip with one log of each kind (Java, JS Node, supplier XML)."""
    entries = {
        f"{root}/API Response-fms/v1/review/:599963:{TS.format(11)}.txt": '{"status": "ok"}',
        f"{root}/API Request-fms/v1/review/:599963:{TS.format(11)}.txt": '{"id": 1}',
        f"{root}/Review-LH-NDC-378-Request-LH-NDC-378:{TS.format(12)}.txt": '{"op": "review"}',
        f"{root}/LH offerPriceRQ:{TS.format(13)}.txt": json.dumps({
            "generationTime": "2026-03-19T11:20:13.000", "logData": "<a><b>x</b></a>",
            "isXML": True, "isJSON": False, "sourceName": "LH", "type": "offerPriceRQ-Req"}),
    }
    entries.update(extra or {})
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in entries.items():
            zf.writestr(name, body)
    return path


class FakeProbeServer:
    """Serves /jsp/probe/downloadAll/<KEY>/false.

    routes: key -> (status, content_type, body[, headers]). Unlisted keys get ZIP_BODY.
    queue:  key -> list of such responses, used up (one per request) before routes.
    Requests without "Authorization: Bearer <good_token>" get 401.
    """

    def __init__(self, zip_body: bytes, good_token: str):
        self.zip_body, self.good_token = zip_body, good_token
        self.routes: dict = {}
        self.queue: dict = {}
        self.hits: list = []
        # Login endpoint (POST /xms/v1/backend): accepts this username/password
        # and answers with login_token, like the real login API.
        self.login_user, self.login_password = "user@example.com", "p@ss w0rd:\"'"
        self.login_token = good_token
        self.logins: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                outer.logins.append({"path": self.path, "body": body,
                                     "channelType": self.headers.get("channelType")})
                if (body.get("apiName") == "login" and body.get("username") == outer.login_user
                        and body.get("password") == outer.login_password):
                    status, data = 200, {"payload": {"user": {"id": 1},
                                                     "accessToken": outer.login_token},
                                         "status": {"success": True}}
                else:
                    status, data = 400, {"status": {"success": False, "httpStatus": 400},
                                         "errors": [{"message": "Invalid username or password"}]}
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                key = self.path.split("/")[4]
                outer.hits.append(key)
                if self.headers.get("Authorization") != "Bearer " + outer.good_token:
                    self.send_response(401)
                    self.end_headers()
                    return
                if outer.queue.get(key):
                    resp = outer.queue[key].pop(0)
                else:
                    resp = outer.routes.get(key, (200, "application/zip", outer.zip_body))
                status, ctype, body = resp[:3]
                self.send_response(status)
                for name, value in (resp[3] if len(resp) > 3 else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
