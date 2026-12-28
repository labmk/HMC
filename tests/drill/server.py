"""hmc-drill: the smallest app the S6 live drill can update and roll back.

DRILL_MODE (baked in at build): good = /healthz 200, sick = /healthz 500,
noboot = exits 1 at start (podman restarts it forever: a crash loop).
"""
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

MODE = os.environ.get("DRILL_MODE", "good")
if MODE == "noboot":
    sys.exit(1)
# PID 1 gets no default SIGTERM action; without this every stop waits 10 s for SIGKILL.
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        code = 200 if MODE == "good" and self.path == "/healthz" else 500
        if self.path != "/healthz":
            code = 404
        body = f"{MODE}\n".encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


HTTPServer(("0.0.0.0", 8080), H).serve_forever()
