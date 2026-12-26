import argparse
import http.client
import json
import os
import secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import kvspace

from agent_loop import Project
from memory import encode, parse_signature, require
from model import Model


SITE = Path(__file__).parent / "site"
ASSETS = {"/": ("index.html", "text/html"), "/panel.css": ("panel.css", "text/css"),
          "/panel.js": ("panel.js", "text/javascript")}


class Panel(BaseHTTPRequestHandler):
    def send(self, status, content, media="application/json", session=False):
        self.send_response(status)
        self.send_header("Content-Type", media + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        if session:
            self.send_header("Set-Cookie", f"canopy_{self.server.server_port}={self.server.session}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(content)

    def allowed(self, write):
        address = f"127.0.0.1:{self.server.server_port}"
        require(self.headers.get("Host") == address, "Invalid host")
        if write:
            require(self.headers.get("Origin") == "http://" + address and
                    self.headers.get_content_type() == "application/json", "Invalid origin")
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get(f"canopy_{self.server.server_port}")
        return cookie and secrets.compare_digest(cookie.value, self.server.session)

    def handle_request(self, write):
        location = urlsplit(self.path)
        try:
            authorized = self.allowed(write)
            if not write and location.path in ASSETS:
                name, media = ASSETS[location.path]
                return self.send(200, (SITE / name).read_bytes(), media, location.path == "/")
            if not authorized:
                return self.send(403, b'{"error":"Session required"}')
            project = self.server.project
            if write:
                size = int(self.headers["Content-Length"])
                require(0 < size <= (65536 if location.path == "/configuration" else 16384), "Request too large")
                data = json.loads(self.rfile.read(size))
            if write and location.path == "/signature":
                result = parse_signature(data["signature"])
            elif location.path == "/configuration":
                result = project.configure(data) if write else project.configuration.public()
            elif write and location.path == "/test-model":
                model = Model(data["name"], project.configuration.resolve(data["settings"]))
                try:
                    result = model.test()
                except (OSError, http.client.HTTPException):
                    return self.send(502, encode(dict(error="连接失败，请检查接口地址和网络")).encode())
            elif write and location.path == "/command":
                project.command(**data)
                result = project.snapshot()
            elif not write and location.path == "/snapshot":
                result = project.snapshot()
            elif not write and location.path == "/node":
                query = parse_qs(location.query, strict_parsing=True)
                result = project.node(int(query["brain"][0]), query["path"][0])
            else:
                return self.send(404, b'{"error":"Unknown resource"}')
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            return self.send(400, encode(dict(error=str(error))).encode())
        except OSError:
            return self.send(500, encode(dict(error="无法读写项目目录")).encode())
        self.send(200, encode(result).encode())

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)


def serve(project, port):
    server = ThreadingHTTPServer(("127.0.0.1", port), Panel)
    server.project = project
    server.session = secrets.token_urlsafe(32)
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.home() / ".canopy" / "project")
    parser.add_argument("--port", type=int, default=8796)
    parser.add_argument("--parallel", type=int, choices=range(1, 9), default=3)
    options = parser.parse_args()
    kvspace.configure(os.environ["KVSPACE_LIBRARY_DIR"])
    project = Project(options.root, options.parallel)
    try:
        with serve(project, options.port) as server:
            print(f"Canopy http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    finally:
        project.close()


if __name__ == "__main__":
    main()
