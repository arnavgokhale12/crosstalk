"""`crosstalk web`: the same timeline in a browser tab, served on 127.0.0.1 only."""
import json
import re
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from . import feed


def serve(port=8765, hours=36, open_browser=True):
    page = files('crosstalk').joinpath('index.html').read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith('/feed'):
                m = re.search(r'limit=(\d+)', self.path)
                body, ctype = json.dumps(feed.timeline(hours=hours, limit=int(m.group(1)) if m else 1500)).encode(), 'application/json'
            elif self.path in ('/', '/index.html'):
                body, ctype = page, 'text/html; charset=utf-8'
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    url = f'http://127.0.0.1:{port}/'
    print(f'crosstalk web: {url}  (this computer only · Ctrl-C to stop)')
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
