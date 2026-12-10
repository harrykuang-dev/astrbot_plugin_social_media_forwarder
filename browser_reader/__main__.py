"""Expose the browser's post lookup to AstrBot over its shared data mount."""
import argparse
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import socketserver
import json
import os
import re
import socket
import stat

from .session import Browser, INSTAGRAM_PATH, INSTAGRAM_SHARE


POST_PATH = re.compile(r'/posts/([0-9]{1,20})')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def do_GET(self):
        if self.path == '/health':
            self.respond(200, {'ready': True})
            return
        if self.path.startswith('/instagram/'):
            path = self.path.removeprefix('/instagram')
            if not INSTAGRAM_PATH.fullmatch(path) and not INSTAGRAM_SHARE.fullmatch(path):
                self.respond(404, {})
                return
            try:
                post = self.server.browser.instagram(path)
            except Exception as exc:
                print('Instagram lookup failed:', type(exc).__name__, flush=True)
                self.respond(503, {})
                return
            self.respond(200 if post else 404, post or {})
            return
        matched = POST_PATH.fullmatch(self.path)
        if not matched:
            self.respond(404, {})
            return
        try:
            post = self.server.browser.post(matched[1])
        except Exception as exc:
            print('X lookup failed:', type(exc).__name__, flush=True)
            self.respond(503, {})
            return
        self.respond(200 if post else 404, post or {})


def main():
    parser = argparse.ArgumentParser(description='Serve public media lookups over a Unix-domain socket')
    parser.add_argument('--socket', type=Path, required=True)
    parser.add_argument('--webdriver', default='http://127.0.0.1:4444')
    args = parser.parse_args()
    unix_server = getattr(socketserver, 'UnixStreamServer', None)
    if unix_server is None:
        parser.error('The optional browser reader requires Unix-domain socket support.')

    class ReaderServer(unix_server):
        def __init__(self, path: Path, browser: Browser):
            self.browser = browser
            super().__init__(str(path), Handler)

        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(35)
            return connection, address

    socket_path = args.socket
    os.umask(0o077)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(socket_path):
        if not stat.S_ISSOCK(socket_path.lstat().st_mode):
            raise RuntimeError('Unexpected file where reader socket is configured')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            try:
                client.connect(str(socket_path))
            except ConnectionRefusedError:
                socket_path.unlink()
            else:
                raise RuntimeError('Media reader already running')
    browser = Browser(args.webdriver)
    with ReaderServer(socket_path, browser) as server:
        try:
            server.serve_forever()
        finally:
            browser.close()
            socket_path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
