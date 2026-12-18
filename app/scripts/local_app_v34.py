"""Authenticated loopback service for the dedicated Windows drop window."""
import argparse
from collections import OrderedDict
from functools import partial
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import urlsplit

import liquidation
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
from reorder_review import ReorderRequired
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
    resume_fallbacks = ('3.5', '3.4')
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
        self.liquidation_thumbnails = OrderedDict()
        self.liquidation_thumbnail_lock = threading.Lock()
        ThreadingHTTPServer.__init__(self, ('127.0.0.1', port), Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'


class Handler(previous.Handler):
    def liquidation_template(self, info, png):
        # Only serve a resized, re-encoded image. Thumbnail URLs carry no local paths.
        key = secrets.token_hex(16)
        with self.server.liquidation_thumbnail_lock:
            thumbnails = self.server.liquidation_thumbnails
            thumbnails[key] = png
            if len(thumbnails) > 24:
                thumbnails.popitem(last=False)
        return {**info, 'thumbnail_url': f'/api/liquidation/thumbnail/{key}'}

    def send_data(self, value, code=200, content_type='application/json; charset=utf-8', *, filename=None, cookie=False,
                  script_nonce=None):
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
            elif path == '/api/drop/apply' and 'session' in value:
                state = self.server.sessions.present_product(value['session'])
                value = {**value, 'session': {**state, 'color_keys': session_color_keys(state)}}
                value['session'].pop('product_proof', None)
            elif path == '/api/slot-from-order':
                value = {**value, 'color_keys': color_keys(value['colors'])}
        return super().send_data(value, code, content_type, filename=filename, cookie=cookie, script_nonce=script_nonce)

    def do_GET(self):
        url = urlsplit(self.path)
        assets = {'/assets/addons-v34.js': 'text/javascript', '/assets/layout-v34.css': 'text/css',
                  '/assets/reorder-review.js': 'text/javascript', '/assets/liquidation.js': 'text/javascript'}
        thumbnail_prefix = '/api/liquidation/thumbnail/'
        if url.path not in {'/', '/api/health'} and url.path not in assets and not url.path.startswith(thumbnail_prefix):
            return super().do_GET()
        try:
            if url.path == '/':
                template = (previous.ASSETS / 'image-orderer-v34.html').read_text(encoding='utf-8')
                self.send_page(template, VERSION, colorKeys=True)
            else:
                self.authenticate()
                if url.path in assets:
                    self.send_data((previous.ASSETS / url.path.split('/')[-1]).read_bytes(),
                                   content_type=assets[url.path] + '; charset=utf-8')
                elif url.path.startswith(thumbnail_prefix):
                    with self.server.liquidation_thumbnail_lock:
                        thumbnail = self.server.liquidation_thumbnails.get(url.path.removeprefix(thumbnail_prefix))
                    if thumbnail is None:
                        self.send_data({'error': '图片预览已过期，请重新选择图片。'}, 404)
                    else:
                        self.send_data(thumbnail, content_type='image/png')
                else:
                    self.send_data(dict(version=VERSION, workspace=str(self.server.sessions.workspace), status='ok',
                                        source_fingerprint=self.server.source_fingerprint, pid=os.getpid(),
                                        shutdown_protocol=self.server.shutdown_protocol))
        except (InputError, ValueError, OSError) as exc:
            self.send_data({'error': str(exc)}, 400)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path in {'/api/liquidation/template', '/api/liquidation/select', '/api/liquidation/preview',
                    '/api/liquidation/run', '/api/liquidation/open'}:
            return self.post_liquidation(path.rsplit('/', 1)[-1])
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
                result = self.server.accept_operation(self.server.drops.apply, data['preview_id'], data.get('choice'),
                                                      data.get('review_id'))
            self.send_data(result)
        except ReorderRequired as exc:
            self.send_data({'reorder_review': exc.review})
        except (InputError, ValueError, KeyError, TypeError, OSError) as exc:
            self.send_data({'error': str(exc)}, 400)

    def post_liquidation(self, action):
        try:
            self.authenticate(write=True)
            data = self.body()
            workspace = self.server.sessions.workspace
            if action == 'select':
                require(self.server.picker_lock.acquire(blocking=False), '选择窗口已经打开')
                try:
                    result = {'path': self.server.pick('liquidation')}
                finally:
                    self.server.picker_lock.release()
            elif action == 'template':
                result = self.liquidation_template(*liquidation.thumbnail(workspace, template=data.get('template')))
            elif action == 'preview':
                result = liquidation.preview(workspace, mode=data['mode'], values=data['values'],
                                             template=data.get('template'), output_root=data.get('output_root'))
                if result.get('preview_id'):
                    result['template'] = self.liquidation_template(
                        *liquidation.thumbnail(workspace, preview_id=result['preview_id']))
            elif action == 'run':
                return self.send_persistent(liquidation.run, workspace, data['preview_id'])
            else:
                directory = liquidation.finished_output(workspace, data['preview_id'])
                if os.name == 'nt':
                    os.startfile(str(directory))
                result = {'path': str(directory)}
            self.send_data(result)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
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
