"""3.3 loopback-only bridge for independent preparation and read-only slot outputs."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import local_app_v3 as legacy
import local_app_v32 as previous
from catalog_v31 import Reports
from image_zip import InputError, load_json, require
from pipeline_v33 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v33 import Sessions, VERSION

ASSETS = Path(__file__).resolve().parent.parent / 'assets'


class LocalServer(previous.LocalServer):
    version = VERSION

    def __init__(self, workspace, *, port=0, picker=None, token=None):
        self.sessions = Sessions(workspace)
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        self.reports = Reports(self.sessions)
        self.pick = picker or previous.native_picker
        self.picker = lambda: self.pick('images')
        self.token = token or secrets.token_hex(32)
        self.picker_lock = threading.Lock()
        self.zip_downloads = previous.ZipDownloadStatus()
        legacy.ThreadingHTTPServer.__init__(self, ('127.0.0.1', port), Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'


def export_public(plan):
    return {k: plan[k] for k in ('preview_id', 'job_id', 'session_id', 'operation', 'root', 'colors', 'slots',
                                 'action', 'output_mode', 'missing', 'source_files', 'entries', 'output_count', 'asin_count', 'delivery_root')}


def preparation_history(preparation):
    tasks, warnings, dated = [], [], []
    for path in preparation.tasks.glob('*/task.json'):
        try:
            dated.append((path.stat().st_mtime_ns, path))
        except OSError:
            warnings.append(path.parent.name)
    for _, path in sorted(dated, reverse=True):
        task_id = path.parent.name
        try:
            task = preparation.task(task_id)
            require(task['task_id'] == task_id and task['mode'] in {'merge', 'suffix'}
                    and isinstance(task['status'], str), '本机准备批次记录不完整')
        except (OSError, ValueError, KeyError, TypeError):
            warnings.append(task_id)
            continue
        tasks.append(task)
        if len(tasks) == 15:
            break
    return tasks, warnings


class Handler(previous.Handler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path not in {'/', '/api/health', '/assets/addons-v33.js', '/api/prep-recent'} and not url.path.startswith('/api/prep-task/'):
            return super().do_GET()
        try:
            if url.path == '/':
                require(self.headers.get('Host') == self.server.origin.removeprefix('http://'), '请求主机不合法')
                key = parse_qs(url.query).get('key', [''])[0]
                if not hmac.compare_digest(key, self.server.token):
                    self.authenticate()
                template = (ASSETS / 'image-orderer-v33.html').read_text(encoding='utf-8')
                boot = json.dumps({'token': self.server.token, 'version': VERSION}).replace('<', '\\u003c')
                template = template.replace('<!--BOOT-->', '<script nonce="' + self.server.token + '">window.BOOT=' + boot + ';</script>')
                self.send_data(template, content_type='text/html; charset=utf-8', cookie=True)
                return
            self.authenticate()
            if url.path == '/api/health':
                self.send_data({'version': VERSION, 'workspace': str(self.server.sessions.workspace), 'status': 'ok'})
            elif url.path == '/assets/addons-v33.js':
                self.send_data((ASSETS / 'addons-v33.js').read_bytes(), content_type='text/javascript; charset=utf-8')
            elif url.path == '/api/prep-recent':
                tasks, warnings = preparation_history(self.server.preparation)
                details = parse_qs(url.query).get('details') == ['1']
                self.send_data({'tasks': tasks, 'warnings': warnings} if details else tasks)
            else:
                self.send_data(self.server.preparation.task(url.path.split('/')[-1]))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
            self.send_data({'error': str(exc)}, 400)

    def do_POST(self):
        path = urlsplit(self.path).path
        routes = {'/api/prep-preview', '/api/prep-run', '/api/prep-undo', '/api/prep-open',
                  '/api/slot-preview', '/api/slot-manifest', '/api/slot-from-order'}
        if path not in routes:
            return super().do_POST()
        try:
            self.authenticate(write=True)
            data = self.body()
            if path == '/api/prep-preview':
                result = self.server.preparation.prepare(data['mode'], sources=data.get('sources'), root=data.get('root'),
                    output_root=data.get('output_root'), suffix=data.get('suffix', '-'), session_id=data.get('session_id'))
            elif path == '/api/prep-run':
                result = self.server.accept_operation(self.server.preparation.start, data['preview_id'])
            elif path == '/api/prep-undo':
                result = self.server.accept_operation(self.server.preparation.undo, data['job_id'])
            elif path == '/api/prep-open':
                task = self.server.preparation.task(data['job_id'])
                plan = load_json(self.server.preparation.task_dir(task['task_id']) / 'plan.json')
                directory = Path(task['destination']).resolve()
                require(directory == Path(plan['destination']).resolve() and directory.is_dir(), '准备结果目录不存在')
                if os.name == 'nt':
                    os.startfile(str(directory))
                result = {'path': str(directory)}
            elif path == '/api/slot-preview':
                result = export_public(self.server.pipeline.exports.prepare(data['session_id'], data.get('action', 'package'),
                    colors=data.get('colors'), slots=data.get('slots'), output_root=data.get('output_root')))
            elif path == '/api/slot-from-order':
                result = export_public(self.server.pipeline.exports.from_manifest(data['order']))
            else:
                plan = self.server.pipeline.preview(data['preview_id'])
                require(plan.get('operation') == 'export-only', '这不是按位置输出预览')
                self.server.pipeline.exports.validate(plan)
                result = self.server.pipeline.exports.manifest(plan)
                directory = self.server.sessions.file(plan['session_id']).parent / 'exports'
                directory.mkdir(exist_ok=True)
                name = '按位置确认清单-' + secrets.token_hex(4) + '.json'
                durable_json(directory / name, result)
                self.send_data(result, filename=name)
                return
            self.send_data(result)
        except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
            self.send_data({'error': str(exc)}, 400)


def serve(workspace, *, port=0, runtime=None, server_type=LocalServer):
    server = server_type(workspace, port=port)
    if runtime:
        runtime = Path(runtime)
        runtime.parent.mkdir(parents=True, exist_ok=True)
        durable_json(runtime, {'port': server.server_port, 'token': server.token, 'pid': os.getpid(),
                              'workspace': str(server.sessions.workspace), 'version': server.version})
    try:
        server.serve_forever(poll_interval=.2)
    finally:
        server.server_close()
        if runtime and runtime.exists() and load_json(runtime).get('pid') == os.getpid():
            runtime.unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--runtime')
    args = parser.parse_args()
    serve(args.workspace, port=args.port, runtime=args.runtime)
