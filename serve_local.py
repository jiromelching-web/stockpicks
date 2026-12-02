#!/usr/bin/env python3
"""Run StockPicks locally. python3 serve_local.py -> http://localhost:8766
POST /api/refresh runs scripts/refresh.py (takes a few minutes)."""
import http.server, subprocess, sys, os, functools
ROOT = os.path.dirname(os.path.abspath(__file__)); DOCS = os.path.join(ROOT, "docs")
class H(http.server.SimpleHTTPRequestHandler):
    def do_POST(self):
        if self.path.rstrip("/").endswith("/api/refresh"):
            p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "refresh.py"), "--out", os.path.join(DOCS, "data")], capture_output=True, text=True)
            b = (p.stdout + p.stderr).encode(); self.send_response(200 if p.returncode == 0 else 502)
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        else: self.send_error(404)
    def end_headers(self):
        self.send_header("Cache-Control", "no-store"); super().end_headers()
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8766))
    print(f"StockPicks at http://localhost:{port}")
    http.server.ThreadingHTTPServer(("0.0.0.0", port), functools.partial(H, directory=DOCS)).serve_forever()
