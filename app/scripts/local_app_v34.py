"""Authenticated loopback service for the dedicated Windows drop window."""
import argparse
from collections import OrderedDict
from functools import partial
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import liquidation
import sku_review
import task_journal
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
from session_v3 import read_draft_record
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
        self.next_desktop_check = None
        self.picker_lock = threading.Lock()
        self.zip_downloads = ZipDownloadStatus()
        self.liquidation_thumbnails = OrderedDict()
        self.liquidation_thumbnail_lock = threading.Lock()
        ThreadingHTTPServer.__init__(self, ('127.0.0.1', port), Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'

    def track_desktop_lifetime(self):
        # The launcher reserves the lock before starting WebView2. A direct
        # native host can instead register when opening the page. A headless
        # server stays alive until explicitly stopped.
        if self.next_desktop_check is None and self.desktop_windows is not None:
            try:
                if self.other_desktop_window_open(None):
                    self.next_desktop_check = time.monotonic() + .5
            except InputError:
                pass  # Retry at page load if the registry was unavailable.

    def service_actions(self):
        # Use the existing server loop. The native lock is released at FormClosed,
        # after save, download handling and any opportunity to cancel closing.
        if self.next_desktop_check is None or self.stopping or time.monotonic() < self.next_desktop_check:
            return
        self.next_desktop_check = time.monotonic() + .5
        if not self.pipeline.guard.acquire(blocking=False):
            return
        try:
            with self.desktop_exit_guard:
                if self.stopping or self.has_active_work() or self.other_desktop_window_open(None):
                    return
                self.stopping = True
        except InputError:
            return  # An unreadable window registry is not proof that all windows closed.
        finally:
            self.pipeline.guard.release()
        # shutdown() waits for serve_forever, so it cannot run on this thread.
        threading.Thread(target=self.shutdown, daemon=True).start()


class Handler(previous.Handler):
    def _draft_status(self, row):
        try:
            state = row if 'files' in row else read_draft_record(self.server.sessions.file(row['session_id']))
            tasks = []
            for job_id in {state.get('last_output_job'), state.get('last_job')} - {None}:
                path = self.server.pipeline.task_path(job_id) / 'task.json'
                if path.is_file():
                    task = task_journal.read_task(path)
                    if task['session_id'] == state['session_id']:
                        tasks.append(task)
            result = {}
            if tasks:
                latest = max(tasks, key=self.server.pipeline.output_started_at)
                result['last_status'] = latest['status']
            for task in tasks:
                if task['task_id'] != state.get('last_output_job') or not task.get('pending_count'):
                    continue
                # A recovered supplement may have finished after this draft was
                # read, or the delivery may have outlived a failed draft write.
                completed = sku_review.latest_delivery(self.server.pipeline, state)
                if completed:
                    if 'files' in row:
                        result['last_output_job'] = completed['task_id']
                    if self.server.pipeline.output_started_at(completed) > self.server.pipeline.output_started_at(latest):
                        result['last_status'] = completed['status']
                    if (completed.get('pending_count') and completed['product'] == state['product']
                            and completed['catalog_version'] == state['catalog_version']):
                        result.update(pending_count=completed['pending_count'], pending_sku_task=completed['task_id'])
                break
            return result
        except (OSError, ValueError, TypeError, KeyError):
            return {}

    def preview_draft(self, data, prepare, **options):
        if data.get('review_id'):
            require(data.get('action') in ('images', 'package') and data.get('operation', 'organize') == 'organize',
                    'ASIN 核对仅适用于生成图片或 ZIP')
            with self.server.sessions.lock:
                sku_review.reviewed_output(self.server.pipeline, data, options)
        return super().preview_draft(data, prepare, **options)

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
            elif path == '/api/recent' and 'drafts' in value:
                value = {**value, 'drafts': [{**row, **self._draft_status(row)} for row in value['drafts']]}
            elif 'session_id' in value and 'files' in value and 'extra_colors' in value:
                if path.startswith('/api/session/') or path in {
                    '/api/open-path', '/api/open-folder', '/api/import', '/api/catalog-switch/apply',
                }:
                    value = self.server.sessions.present_product(value)
                value = {**value, 'color_keys': session_color_keys(value), **self._draft_status(value)}
                value.pop('product_proof', None)
            elif path == '/api/drop/apply' and 'session' in value:
                state = self.server.sessions.present_product(value['session'])
                value = {**value, 'session': {**state, 'color_keys': session_color_keys(state), **self._draft_status(state)}}
                value['session'].pop('product_proof', None)
            elif path == '/api/slot-from-order':
                value = {**value, 'color_keys': color_keys(value['colors'])}
        return super().send_data(value, code, content_type, filename=filename, cookie=cookie, script_nonce=script_nonce)

    def do_GET(self):
        url = urlsplit(self.path)
        assets = {'/assets/addons-v34.js': 'text/javascript', '/assets/layout-v34.css': 'text/css',
                  '/assets/reorder-review.js': 'text/javascript', '/assets/liquidation.js': 'text/javascript',
                  '/assets/sku-review.js': 'text/javascript'}
        thumbnail_prefix = '/api/liquidation/thumbnail/'
        if url.path not in {'/', '/api/health'} and url.path not in assets and not url.path.startswith(thumbnail_prefix):
            return super().do_GET()
        try:
            if url.path == '/':
                template = (previous.ASSETS / 'image-orderer-v34.html').read_text(encoding='utf-8')
                self.server.track_desktop_lifetime()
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
        if path not in {'/api/drop/preview', '/api/drop/apply', '/api/color-key', '/api/window/ready',
                        '/api/sku-review', '/api/sku-choose', '/api/sku-resume'}:
            return super().do_POST()
        try:
            self.authenticate(write=True)
            data = self.body()
            if path == '/api/sku-review':
                result = sku_review.inspect(self.server.pipeline, data)
            elif path == '/api/sku-choose':
                return self.send_persistent(sku_review.choose, self.server.pipeline, data)
            elif path == '/api/sku-resume':
                result = previous.export_public(sku_review.resume_preview(self.server.pipeline, data))
            elif path == '/api/window/ready':
                with self.server.desktop_exit_guard:
                    if self.server.stopping:
                        self.send_data({'status': 'stopping', 'error': '本机后台正在退出，请重新双击启动图序。'}, 409)
                        return
                    self.server.track_desktop_lifetime()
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
                require('slots' not in data or data['slots'] is not None, '请选择至少一个清算位置')
                result = liquidation.preview(workspace, mode=data['mode'], values=data['values'],
                                             template=data.get('template'), output_root=data.get('output_root'),
                                             confirm_asins=data.get('confirm_asins', False), slots=data.get('slots'))
                if result.get('preview_id'):
                    result['template'] = self.liquidation_template(
                        *liquidation.thumbnail(workspace, preview_id=result['preview_id']))
            elif action == 'run':
                require('slots' not in data, '清算位置已在预览中确认，修改位置请重新预览')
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
