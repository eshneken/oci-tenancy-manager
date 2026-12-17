"""Serve only fixed qualification responses without request logging or filesystem access."""

import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


# Return a fixed marker for the known health, query and static routes.
class Probe(BaseHTTPRequestHandler):
    timeout = 5

    # Deliberately discard access and error details including tokens in URLs.
    def log_message(self, *args):
        pass

    # Drop unknown methods without reflecting client input or server version details.
    def send_error(self, code, message=None, explain=None):
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.close_connection = True

    # HEAD follows the same routing and status checks as a GET.
    def do_GET(self):
        known = self.path in {
            "/",
            "/health/ready",
            "/assets/probe.txt",
            "/api/probe?check=1",
        }
        content = ("OTM staging ingress " + sys.argv[1] + "\n").encode() if known else b""
        self.send_response_only(200 if known else 404)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    do_HEAD = do_GET


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Probe).serve_forever()
