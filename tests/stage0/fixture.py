"""Loopback-only synthetic site. The browser cannot reset or read the counters."""

import re
import secrets
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Site:
    def __init__(self):
        self.counts = Counter()
        self.lock = threading.Lock()
        self.runs = {}
        self.servers = [
            ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)
        ]
        self.origin, self.other = [
            f"http://127.0.0.1:{s.server_port}" for s in self.servers
        ]

    def __enter__(self):
        for server in self.servers:
            server.site = self
            threading.Thread(target=server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *args):
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def new(self, alias):
        assert alias in ("A", "B")
        run = alias + secrets.token_hex(8)
        self.runs[run] = secrets.token_hex(6)
        return run

    def snapshot(self):
        with self.lock:
            return self.counts.copy()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, html="", location=None):
        data = html.encode()
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if location:
            self.send_header("Location", location)
        if self.path.endswith("/download-file"):
            self.send_header(
                "Content-Disposition", 'attachment; filename="fixture.txt"'
            )
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        site = self.server.site
        match = re.fullmatch(r"/([AB][0-9a-f]{16})/([a-z0-9-]+)", self.path)
        if not match or match[1] not in site.runs:
            return self.send(404)
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            return self.send(400)
        run, page = match.groups()
        if (self.command == "POST") != (page == "submit"):
            return self.send(405)
        with site.lock:
            site.counts[run, page] += 1
        if page == "submit":
            return self.send(303, location=f"/{run}/receipt")
        if page == "hop":
            return self.send(302, location=f"{site.origin}/{run}/receipt")
        if page == "empty" or re.fullmatch(r"effect-[0-9]{1,2}", page):
            return self.send(204)
        pages = {
            "guard": "Foreground",
            "start": '<a href="receipt">Continue</a>',
            "receipt": "Receipt",
            "post": '<form method="post" action="submit"><button>Submit</button></form>',
            "overlay": '<button>Go</button><div style="position:fixed;inset:0"></div>',
            "download": '<a href="download-file">Download</a>',
            "download-file": "Fixture file",
            "no-content": '<a href="empty">No content</a>',
            "redirect": f'<a href="{site.other}/{run}/hop">Redirect</a>',
            "cross": f'<a href="{site.other}/{run}/back">Cross</a>',
            "back": f'<a href="{site.origin}/{run}/receipt">Return</a>',
            # The child is a short-lived notification. The worker never owns it.
            "child": "<p>Closing in five seconds.</p><script>setTimeout(()=>window.close(),5000)</script>",
            "blank": '<a target="_blank" href="child">New tab</a>',
            "popup": """<button onclick="window.open('child','_blank','popup')">Popup</button>""",
            "beforeunload": """<button onclick="onbeforeunload=()=>true">Arm</button>""",
            "spa": """<button onclick="history.pushState({},'', 'route');this.textContent='Receipt'">Go</button>""",
            "script": """<button onclick="location.href='receipt'">Go</button>""",
            "controls": "".join(
                f"""<button onclick="if(event.isTrusted) fetch('effect-{n}')">Control {n}</button>"""
                for n in range(100)
            ),
        }
        if page in ("alert", "confirm", "prompt"):
            pages[page] = f"""<button onclick="{page}('Fixture')">Show</button>"""
        if page not in pages:
            return self.send(404)
        if page == "receipt":
            # Encode the same unique marker in pixels, independent of fonts and OCR.
            bits = f"10{int(site.runs[run], 16):048b}01"
            strip = "".join(
                f'<i style="flex:1;background:{"black" if bit == "1" else "white"}"></i>'
                for bit in bits
            )
            pages[page] += (
                '<div aria-hidden="true" style="position:fixed;inset:0 0 auto;'
                f'height:16px;display:flex">{strip}</div>'
            )
        marker = f"{run} {site.runs[run]}"
        self.send(
            200,
            f"""<!doctype html><title>heliumctl {run}</title>
            <style>body,button,a{{font:24px system-ui}} body{{margin:40px}}</style>
            <h1>{marker}</h1>{pages[page]}""",
        )
