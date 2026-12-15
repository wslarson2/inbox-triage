"""Hello-world app for the ala-wai pipeline. Standard library only."""
import html
import json
import os
import socket
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = os.environ.get("APP_VERSION", "dev")
STARTED = datetime.now(timezone.utc)
HITS = 0

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hello · Ala Wai</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center;
         font:16px/1.5 ui-sans-serif,-apple-system,sans-serif;
         background:linear-gradient(160deg,#0e7c74,#0f2a2e); color:#f4f1ea; }}
  .card {{ padding:28px 30px; max-width:420px; margin:20px;
          background:rgba(255,255,255,.08); border:1px solid rgba(255,255,255,.18);
          border-radius:18px; }}
  h1 {{ font:600 30px/1.1 ui-serif,Georgia,serif; margin:0 0 6px; }}
  dl {{ display:grid; grid-template-columns:auto 1fr; gap:4px 14px; margin:18px 0 0; font-size:14px; }}
  dt {{ opacity:.7; }} dd {{ margin:0; font-family:ui-monospace,Menlo,monospace; }}
</style></head>
<body><div class="card">
  <h1>Aloha 🌊</h1>
  <div>The Ala Wai pipeline is working: Claude pushed this, the server built and deployed it.</div>
  <dl>
    <dt>version</dt><dd>{version}</dd>
    <dt>host</dt><dd>{host}</dd>
    <dt>up since</dt><dd>{started}</dd>
    <dt>visits</dt><dd>{hits}</dd>
    <dt>path prefix</dt><dd>{prefix}</dd>
  </dl>
</div></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        global HITS
        if self.path in ("/healthz", "/healthz/"):
            return self._send(200, "application/json", json.dumps({"ok": True, "version": VERSION}))
        if self.path.split("?")[0] != "/":
            return self._send(404, "text/plain", "not found")
        HITS += 1
        body = PAGE.format(
            version=html.escape(VERSION[:7]),
            host=html.escape(socket.gethostname()),
            started=STARTED.strftime("%Y-%m-%d %H:%M UTC"),
            hits=HITS,
            prefix=html.escape(self.headers.get("X-Forwarded-Prefix", "(none)")),
        )
        self._send(200, "text/html; charset=utf-8", body)

    def _send(self, code, ctype, body):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        if not self.path.startswith("/healthz"):
            super().log_message(fmt, *args)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"hello-ala-wai {VERSION} listening on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
