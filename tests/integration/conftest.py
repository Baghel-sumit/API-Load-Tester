"""Shared fixtures for the integration tests."""
import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.pods = itertools.cycle(["pod-a", "pod-b"])
        self.bodies: list[dict] = []
        self.auth: set[str] = set()


@pytest.fixture
def server():
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, code, pod=None):
            self.send_response(code)
            if pod:
                self.send_header("X-Pod-Name", pod)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_GET(self):
            if urlsplit(self.path).path == "/ok":
                with state.lock:
                    pod = next(state.pods)
                self._send(200, pod)
            else:
                self._send(500)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            with state.lock:
                state.bodies.append(body)
                state.auth.add(self.headers.get("Authorization", ""))
            self._send(200)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", state
    httpd.shutdown()
