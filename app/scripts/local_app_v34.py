"""Authenticated loopback service for the dedicated Windows drop window."""
import argparse
import hmac
import json
import secrets
import threading
from urllib.parse import parse_qs, urlsplit

import local_app_v33 as previous
from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, require
from local_app_v3 import ThreadingHTTPServer
from local_app_v32 import native_picker
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions, VERSION


class LocalServer(previous.LocalServer):
    version = VERSION

    def __init__(self, workspace, *, port=0, picker=None, token=None):
        self.sessions = Sessions(workspace)
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        self.drops = Drops(self.sessions)
        self.reports = Reports(self.sessions)
        self.pick = picker or native_picker
        self.picker = lambda: self.pick('images')
        self.token = token or secrets.token_hex(32)
        self.picker_lock = threading.Lock()
        ThreadingHTTPServer.__init__(self, ('127.0.0.1', port), Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'


class Handler(previous.Handler):
    def do_GET(self):
        url = urlsplit(self.path)
        assets = {'/assets/addons-v34.js': 'text/javascript', '/assets/layout-v34.css': 'text/css'}
        if url.path not in {'/', '/api/health'} and url.path not in assets:
            return super().do_GET()
        try:
            if url.path == '/':
                require(self.headers.get('Host') == self.server.origin.removeprefix('http://'), '请求主机不合法')
                if not hmac.compare_digest(parse_qs(url.query).get('key', [''])[0], self.server.token):
                    self.authenticate()
                template = (previous.ASSETS / 'image-orderer-v34.html').read_text(encoding='utf-8')
                boot = json.dumps(dict(token=self.server.token, version=VERSION)).replace('<', '\\u003c')
                tag = '<script nonce="' + self.server.token + '">window.BOOT=' + boot + ';</script>'
                self.send_data(template.replace('<!--BOOT-->', tag), content_type='text/html; charset=utf-8', cookie=True)
            else:
                self.authenticate()
                if url.path in assets:
                    self.send_data((previous.ASSETS / url.path.split('/')[-1]).read_bytes(),
                                   content_type=assets[url.path] + '; charset=utf-8')
                else:
                    self.send_data(dict(version=VERSION, workspace=str(self.server.sessions.workspace), status='ok'))
        except (InputError, ValueError, OSError) as exc:
            self.send_data({'error': str(exc)}, 400)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in {'/api/drop/preview', '/api/drop/apply'}:
            return super().do_POST()
        try:
            self.authenticate(write=True)
            data = self.body()
            result = (self.server.drops.preview(data['paths'], data.get('session_id')) if path.endswith('/preview')
                      else self.server.drops.apply(data['preview_id'], data.get('choice')))
            self.send_data(result)
        except (InputError, ValueError, KeyError, TypeError, OSError) as exc:
            self.send_data({'error': str(exc)}, 400)


def serve(workspace, *, port=0, runtime=None):
    return previous.serve(workspace, port=port, runtime=runtime, server_type=LocalServer)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--runtime')
    args = parser.parse_args()
    serve(args.workspace, port=args.port, runtime=args.runtime)
