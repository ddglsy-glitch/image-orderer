"""Authenticated loopback service for the dedicated Windows drop window."""
import argparse
from functools import partial
import hmac
import json
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import local_app_v33 as previous
from catalog_data import color_spelling
from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, color_key, require
from launch_support import SAFE_EXIT_PROTOCOL, desktop_window_directory, source_fingerprint
from local_app_v3 import ThreadingHTTPServer
from local_app_v32 import ZipDownloadStatus, native_picker
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions, VERSION


def color_keys(labels):
    unique = dict.fromkeys(label for label in labels if isinstance(label, str) and label)
    return [(label, color_spelling(label), color_key(label)) for label in unique]


def session_color_keys(state):
    return color_keys([
        *(row['color'] for row in state['files']), *state['extra_colors'], state['active_color'],
        *state.get('scope', {}).get('colors', []),
    ])


class LocalServer(previous.LocalServer):
    version = VERSION
    # The inherited exit route and batch admission share the pipeline guard.
    shutdown_protocol = SAFE_EXIT_PROTOCOL

    def __init__(self, workspace, *, port=0, picker=None, token=None, runtime_directory=None):
        self.source_fingerprint = source_fingerprint()
        self.sessions = Sessions(workspace)
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        self.drops = Drops(self.sessions, pending_job=self.pipeline.pending_job)
        self.reports = Reports(self.sessions)
        self.pick = picker or native_picker
        self.picker = lambda: self.pick('images')
        self.token = token or secrets.token_hex(32)
        self.desktop_windows = desktop_window_directory(runtime_directory, self.token) if runtime_directory else None
        self.desktop_exit_guard = threading.Lock()
        self.picker_lock = threading.Lock()
        self.zip_downloads = ZipDownloadStatus()
        ThreadingHTTPServer.__init__(self, ('127.0.0.1', port), Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'


class Handler(previous.Handler):
    def send_data(self, value, code=200, content_type='application/json; charset=utf-8', *, filename=None, cookie=False):
        # Transport-only keys: keep saved drafts, batch signatures and exported manifests unchanged.
        if code == 200 and isinstance(value, dict) and filename is None:
            path = urlsplit(self.path).path
            if path == '/api/catalog':
                labels = [*value['all_colors'], *(row[0] for row in value['basic_colors'])]
                value = {**value, 'color_keys': color_keys(labels)}
            elif 'session_id' in value and 'files' in value and 'extra_colors' in value:
                if path.startswith('/api/session/') or path in {
                    '/api/open-path', '/api/open-folder', '/api/import', '/api/catalog-switch/apply',
                }:
                    value = self.server.sessions.present_product(value)
                value = {**value, 'color_keys': session_color_keys(value)}
                value.pop('product_proof', None)
            elif path == '/api/drop/apply':
                state = self.server.sessions.present_product(value['session'])
                value = {**value, 'session': {**state, 'color_keys': session_color_keys(state)}}
                value['session'].pop('product_proof', None)
            elif path == '/api/slot-from-order':
                value = {**value, 'color_keys': color_keys(value['colors'])}
        return super().send_data(value, code, content_type, filename=filename, cookie=cookie)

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
                boot = json.dumps(dict(token=self.server.token, version=VERSION, colorKeys=True)).replace('<', '\\u003c')
                tag = '<script nonce="' + self.server.token + '">window.BOOT=' + boot + ';</script>'
                self.send_data(template.replace('<!--BOOT-->', tag), content_type='text/html; charset=utf-8', cookie=True)
            else:
                self.authenticate()
                if url.path in assets:
                    self.send_data((previous.ASSETS / url.path.split('/')[-1]).read_bytes(),
                                   content_type=assets[url.path] + '; charset=utf-8')
                else:
                    self.send_data(dict(version=VERSION, workspace=str(self.server.sessions.workspace), status='ok',
                                        source_fingerprint=self.server.source_fingerprint, pid=os.getpid(),
                                        shutdown_protocol=self.server.shutdown_protocol))
        except (InputError, ValueError, OSError) as exc:
            self.send_data({'error': str(exc)}, 400)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in {'/api/drop/preview', '/api/drop/apply', '/api/color-key', '/api/window/ready'}:
            return super().do_POST()
        try:
            self.authenticate(write=True)
            data = self.body()
            if path == '/api/window/ready':
                with self.server.desktop_exit_guard:
                    if self.server.stopping:
                        self.send_data({'status': 'stopping', 'error': '本机后台正在退出，请重新双击启动图序。'}, 409)
                        return
                result = {'status': 'ready'}
            elif path == '/api/color-key':
                label = data.get('label')
                require(isinstance(label, str) and label, '请输入颜色名')
                result = {'color_keys': color_keys([label])}
            elif path == '/api/drop/preview':
                result = self.server.drops.preview(data['paths'], data.get('session_id'))
            else:
                result = self.server.accept_operation(self.server.drops.apply, data['preview_id'], data.get('choice'))
            self.send_data(result)
        except (InputError, ValueError, KeyError, TypeError, OSError) as exc:
            self.send_data({'error': str(exc)}, 400)


def serve(workspace, *, port=0, runtime=None):
    server = partial(LocalServer, runtime_directory=Path(runtime).parent) if runtime else LocalServer
    return previous.serve(workspace, port=port, runtime=runtime, server_type=server)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--runtime')
    args = parser.parse_args()
    serve(args.workspace, port=args.port, runtime=args.runtime)
