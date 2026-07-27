"""One-shot localhost receiver for browser-extracted data.

The HSReplay deck data lives in a page that will not hand it over through the
tool boundary intact -- output truncation silently drops slices. This accepts a
single POST from the page and writes it to disk, which keeps the transfer local
and lossless. Nothing is downloaded and nothing leaves the machine.

    python -m sim._receiver <out.json>
"""

from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PORT = 8731


class Handler(BaseHTTPRequestHandler):
    target: Path

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)

        # A browser on an https page cannot fetch() http://127.0.0.1 -- mixed
        # content blocks it. A form submission is a top-level navigation and is
        # allowed, so accept form encoding too and unwrap the payload field.
        if self.headers.get("Content-Type", "").startswith(
            "application/x-www-form-urlencoded"
        ):
            from urllib.parse import parse_qs

            fields = parse_qs(body.decode("utf-8", "replace"))
            body = fields.get("payload", [""])[0].encode("utf-8")

        Handler.target.write_bytes(body)
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")
        print(f"received {len(body):,} bytes -> {Handler.target}")
        # One payload is all we want; shutting down avoids leaving a port open.
        import threading

        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def log_message(self, *args) -> None:
        pass


def main() -> int:
    Handler.target = Path(sys.argv[1] if len(sys.argv) > 1 else "data/_incoming.json")
    Handler.target.parent.mkdir(parents=True, exist_ok=True)
    server = HTTPServer(("127.0.0.1", PORT), Handler)
    server.timeout = 120
    print(f"listening on http://127.0.0.1:{PORT} for one POST")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
