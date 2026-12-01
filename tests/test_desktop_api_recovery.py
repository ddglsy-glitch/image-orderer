"""Synthetic loopback regressions for desktop operations and recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import struct
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote
from zipfile import ZipFile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app' / 'scripts'))

import drops_v34
from image_zip import load_json
from local_app_v3 import copy_verified_snapshot, open_image_source
from local_app_v34 import Handler, LocalServer
from rename_files import durable_json
from session_v34 import Sessions


class DesktopApiRecoveryTests(unittest.TestCase):
    def setUp(self):
        base = self.enterContext(TemporaryDirectory(prefix='image-orderer-api-recovery-'))
        self.base = Path(base).resolve()
        self.server = LocalServer(self.base / 'workspace', runtime_directory=self.base / 'runtime')
        worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        worker.start()

        def close_server():
            if worker.is_alive():
                self.server.shutdown()
                worker.join(timeout=5)
            self.server.server_close()

        self.addCleanup(close_server)

    def request(self, endpoint, data=None):
        status, _, body = self.response(endpoint, data)
        return status, json.loads(body)

    def response(self, endpoint, data=None, *, server=None):
        server = self.server if server is None else server
        with_connection = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        try:
            with_connection.request('POST' if data is not None else 'GET', endpoint,
                                    body=data if data is None or isinstance(data, bytes) else json.dumps(data),
                                    headers={'X-Glassbox-Token': server.token, 'Content-Type': 'application/json'})
            response = with_connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            with_connection.close()

    def photo(self, directory, name, color='red'):
        folder = self.base / directory
        folder.mkdir(exist_ok=True)
        photo = folder / name
        Image.new('RGB', (2, 2), color).save(photo)
        return photo

    def test_import_checks_the_open_windows_revision_for_v3_v4_and_v6(self):
        sessions = self.server.sessions
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'restore-locks')))
        for version in (3, 4, 6):
            with self.subTest(version=version):
                photo = self.photo(f'Restore-v{version}', 'Red-1.png')
                options = {'paths': [photo], 'session_id': 'sel-' + 'b' * 32} if version == 6 else {}
                draft = sessions.open_root(photo.parent, **options)
                sid = draft['session_id']
                if version == 4:
                    sessions.update(sid, {'revision': draft['revision'], 'layout': draft['files'],
                                          'scope': {'mode': 'colors', 'colors': ['Red']}})
                endpoint = f'/api/session/{sid}'
                _, window_a = self.request(endpoint)
                _, window_b = self.request(endpoint)
                status, _, original = self.response('/api/export', {'session_id': sid})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(original)['format_version'], version)
                self.assertEqual(json.loads(original)['files'][0]['file_id'], window_a['files'][0]['file_id'])

                file_row, = window_b['files']
                status, updated = self.request('/api/save', {'session_id': sid, 'revision': window_b['revision'],
                                              'layout': [{'id': file_row['id'], 'color': 'Red', 'position': 2}]})
                self.assertEqual(status, 200, updated)
                self.assertEqual(updated['files'][0]['position'], 2)
                saved = sessions.file(sid).read_bytes()

                def restore(revision):
                    metadata = json.dumps({'session_id': sid, 'revision': revision}).encode('utf8')
                    return self.request('/api/import', metadata[:-1] + b',"order":' + original + b'}')

                status, refusal = restore(window_a['revision'])
                self.assertEqual(status, 400, refusal)
                self.assertIn('请重新载入任务', refusal['error'])
                self.assertEqual(sessions.file(sid).read_bytes(), saved)
                invalid_status, _ = self.request('/api/import', {'session_id': sid, 'order': json.loads(original)})
                self.assertEqual(invalid_status, 400)

                _, reloaded = self.request(endpoint)
                status, restored = restore(reloaded['revision'])
                self.assertEqual(status, 200, restored)
                self.assertEqual((restored['revision'], restored['files'][0]['position']), (updated['revision'] + 1, 1))
                self.assertEqual(restored['files'][0]['file_id'], file_row['file_id'])

    def test_import_does_not_use_another_drafts_newer_revision(self):
        sessions = self.server.sessions
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'restore-locks')))
        for version in (3, 6):
            with self.subTest(version=version):
                photo = self.photo(f'Redirect-v{version}', 'Red-1.png')
                origin_options = {'paths': [photo], 'session_id': 'sel-' + 'c' * 32} if version == 6 else {}
                origin = sessions.open_root(photo.parent, **origin_options)
                alternate = sessions.open_root(photo.parent)
                sid = origin['session_id']
                current = {'session_id': alternate['session_id'], 'revision': alternate['revision'],
                           'order': sessions.export(origin)}
                status, restored = self.request('/api/import', current)
                self.assertEqual(status, 200, restored)
                self.assertEqual(restored['session_id'], sid)
                saved = sessions.file(sid).read_bytes()

                status, refused = self.request('/api/import', current)
                self.assertEqual(status, 400, refused)
                self.assertIn('清单对应的草稿', refused['error'])
                self.assertEqual(sessions.file(sid).read_bytes(), saved)

    def test_image_preview_rejects_same_size_edits_in_place_and_serves_restored_bytes(self):
        photo = self.photo('Synthetic', 'Red-1.bmp')
        draft = self.server.sessions.open_root(photo.parent)
        row, = draft['files']
        self.assertTrue(row['supported'])
        endpoint = f"/api/image/{draft['session_id']}/{row['id']}?v={row['sha256']}"
        original = photo.read_bytes()
        replacement = BytesIO()
        Image.new('RGB', (2, 2), 'blue').save(replacement, format='BMP')
        edited = replacement.getvalue()
        self.assertEqual(len(original), len(edited))
        self.assertNotEqual(original, edited)
        reads = []

        def track_open(path):
            reads.append(path)
            return open_image_source(path)

        with (patch('local_app_v3.open_image_source', track_open),
              patch('session_v34.rebind_shared_paths', side_effect=AssertionError('image GET must not rebind drafts'))):
            status, headers, body = self.response(endpoint)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('Content-Type'), 'image/bmp')
        self.assertEqual(headers.get('Cache-Control'), 'no-store')
        self.assertEqual(body, original)
        self.assertEqual(reads, [photo])

        identity = (photo.stat().st_dev, photo.stat().st_ino)
        photo.write_bytes(edited)
        self.assertEqual(identity, (photo.stat().st_dev, photo.stat().st_ino))
        status, error = self.request(endpoint)
        self.assertEqual(status, 403)
        self.assertIn('图片内容已变化', error['error'])
        photo.write_bytes(original)
        self.assertEqual(self.response(endpoint)[2], original)
        self.assertEqual(self.server.sessions.load(draft['session_id'])['revision'], draft['revision'])

    def test_image_response_uses_verified_snapshot_even_if_source_changes_before_sending(self):
        photo = self.photo('Synthetic', 'Red-1.bmp')
        draft = self.server.sessions.open_root(photo.parent)
        endpoint = f"/api/image/{draft['session_id']}/{draft['files'][0]['id']}"
        original = photo.read_bytes()
        send = Handler.send_stream

        def edit_before_sending(handler, stream, size, content_type, **kwargs):
            Image.new('RGB', (2, 2), 'blue').save(photo)
            return send(handler, stream, size, content_type, **kwargs)

        with (patch('local_app_v3.SNAPSHOT_MEMORY_BYTES', 1),
              patch.object(Handler, 'send_stream', edit_before_sending)):
            status, _, body = self.response(endpoint)
        self.assertEqual(status, 200)
        self.assertEqual(body, original)
        self.assertNotEqual(photo.read_bytes(), original)
        self.assertEqual(self.response(endpoint)[0], 403)

    @unittest.skipUnless(os.name == 'nt', 'Windows rename sharing')
    def test_ordinary_rename_succeeds_while_an_image_snapshot_has_the_original_open(self):
        photo = self.photo('Original', 'Red 20.bmp')
        original = photo.read_bytes()
        draft = self.server.sessions.open_root(photo.parent)
        plan = self.server.pipeline.prepare(draft['session_id'], 'organize')
        row, = draft['files']
        endpoint = f"/api/image/{draft['session_id']}/{row['id']}"

        copying = threading.Event()
        finish_copy = threading.Event()
        read = Handler.read_image_snapshot

        def pause_before_copying(path, row, snapshot):
            write = snapshot.write

            def pause(data):
                copying.set()
                if not finish_copy.wait(5):
                    raise OSError('synthetic snapshot timed out')
                return write(data)

            snapshot.write = pause
            return read(path, row, snapshot)

        with (patch.object(Handler, 'read_image_snapshot', staticmethod(pause_before_copying)),
              ThreadPoolExecutor(max_workers=1) as threads):
            request = threads.submit(self.response, endpoint)
            try:
                self.assertTrue(copying.wait(3))
                result = self.server.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(result['status'], 'organized', result)
            finally:
                finish_copy.set()
            status, _, body = request.result(timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(body, original)
        self.assertFalse(photo.exists())
        self.assertEqual((photo.parent / 'Red-1.bmp').read_bytes(), original)

    def test_image_requests_reuse_the_draft_index_until_a_separate_writer_saves(self):
        photos = [self.photo('Original', f'Red-{position}.bmp') for position in range(1, 9)]
        draft = self.server.sessions.open_root(photos[0].parent)
        sid = draft['session_id']
        saved = self.server.sessions.file(sid)

        with patch('session_v3.load_json', wraps=load_json) as read:
            for row in draft['files']:
                status, _, body = self.response(f"/api/image/{sid}/{row['id']}")
                self.assertEqual(status, 200)
                self.assertEqual(body, Path(row['source_path']).read_bytes())
            self.assertEqual(sum(call.args == (saved,) for call in read.call_args_list), 1)

        separate = Sessions(self.server.sessions.workspace)
        added = self.photo('External', 'Red-9.bmp', 'blue')
        drops = drops_v34.Drops(separate)
        preview = drops.preview([str(added)], sid)
        updated = drops.apply(preview['preview_id'])['session']
        row = next(row for row in updated['files'] if row['id'] not in {old['id'] for old in draft['files']})
        with patch('session_v3.load_json', wraps=load_json) as read:
            for _ in range(2):
                status, _, body = self.response(f"/api/image/{sid}/{row['id']}")
                self.assertEqual(status, 200)
                self.assertEqual(body, added.read_bytes())
            self.assertEqual(sum(call.args == (saved,) for call in read.call_args_list), 1)

    def test_exit_is_refused_during_a_confirmed_drop_and_stopping_refuses_new_drops(self):
        first = self.photo('Original', 'Red-1.png')
        second = self.photo('Another', 'Red-1.png')
        addition = self.photo('External', 'Red-2.png', 'pink')
        other_addition = self.photo('External', 'Red-3.png', 'purple')
        first_draft = self.server.sessions.open_root(first.parent)
        second_draft = self.server.sessions.open_root(second.parent)
        st, plan = self.request('/api/drop/preview', {'paths': [str(addition)], 'session_id': first_draft['session_id']})
        self.assertEqual(st, 200, plan)
        self.assertEqual(plan['base_revision'], first_draft['revision'])
        st, next_plan = self.request('/api/drop/preview', {'paths': [str(other_addition)], 'session_id': second_draft['session_id']})
        self.assertEqual(st, 200, next_plan)

        copying = threading.Event()
        shutdown_started = threading.Event()
        finish_copy = threading.Event()
        finish_shutdown = threading.Event()
        copy_verified = drops_v34.copy_verified
        real_shutdown = self.server.shutdown

        def pause_copy(*args, **kwargs):
            copying.set()
            if not finish_copy.wait(5):
                raise OSError('synthetic copy barrier timed out')
            return copy_verified(*args, **kwargs)

        def pause_shutdown():
            shutdown_started.set()
            finish_shutdown.wait(5)
            real_shutdown()

        with (ThreadPoolExecutor(max_workers=2) as threads,
              patch.object(drops_v34, 'copy_verified', side_effect=pause_copy),
              patch.object(self.server, 'shutdown', side_effect=pause_shutdown)):
            try:
                drop = threads.submit(self.request, '/api/drop/apply', {'preview_id': plan['preview_id']})
                self.assertTrue(copying.wait(3))
                stop = threads.submit(self.request, '/api/exit', {})
                self.assertEqual(stop.result(timeout=2), (400, {'error': '任务正在运行，结束后再退出'}))
                self.assertFalse(shutdown_started.is_set())
                self.assertFalse(self.server.stopping)

                finish_copy.set()
                st, result = drop.result(timeout=4)
                self.assertEqual(st, 200, result)
                self.assertEqual(result['added_count'], 1)
                self.assertIn(addition.read_bytes(), [Path(item['source_path']).read_bytes()
                                                       for item in result['session']['files']])
                self.assertEqual(self.request('/api/exit', {}), (200, {'status': 'stopping'}))
                self.assertTrue(shutdown_started.wait(3))
                self.assertTrue(self.server.stopping)

                st, refused = self.request('/api/drop/apply', {'preview_id': next_plan['preview_id']})
                self.assertEqual(st, 400, refused)
                self.assertIn('本机服务正在退出', refused['error'])
                self.assertFalse(Path(next_plan['copy_to']).exists())
                self.assertEqual(len(self.server.sessions.load(second_draft['session_id'])['files']), 1)
            finally:
                finish_copy.set()
                finish_shutdown.set()

    def test_exit_preserves_another_windows_save_and_its_receipt(self):
        photo = self.photo('Original', 'Red-1.png')
        draft = self.server.sessions.open_root(photo.parent)
        payload = {'session_id': draft['session_id'], 'revision': draft['revision'], 'layout': [
            {'id': draft['files'][0]['id'], 'color': 'Red', 'position': 2},
        ]}
        writing, committing = threading.Event(), threading.Event()
        replying, finish_reply = threading.Event(), threading.Event()
        stopping, finish_shutdown = threading.Event(), threading.Event()
        update = self.server.sessions.update
        send_data = Handler.send_data
        shutdown = self.server.shutdown

        def pause_write(*args):
            writing.set()
            if not committing.wait(5):
                raise TimeoutError('synthetic save barrier timed out')
            return update(*args)

        def pause_receipt(handler, value, code=200, *args, **kwargs):
            if handler.path == '/api/save' and code == 200:
                replying.set()
                if not finish_reply.wait(5):
                    raise TimeoutError('synthetic save response barrier timed out')
            return send_data(handler, value, code, *args, **kwargs)

        def pause_shutdown():
            stopping.set()
            finish_shutdown.wait(5)
            shutdown()

        with (ThreadPoolExecutor(max_workers=1) as threads,
              patch.object(self.server.sessions, 'update', side_effect=pause_write),
              patch.object(Handler, 'send_data', pause_receipt),
              patch.object(self.server, 'shutdown', side_effect=pause_shutdown)):
            try:
                save = threads.submit(self.request, '/api/save', payload)
                self.assertTrue(writing.wait(3))
                busy = (400, {'error': '任务正在运行，结束后再退出'})
                self.assertEqual(self.request('/api/exit', {}), busy)
                committing.set()
                self.assertTrue(replying.wait(3))
                self.assertEqual(self.request('/api/exit', {}), busy)
                finish_reply.set()
                status, saved = save.result(timeout=4)
                self.assertEqual(status, 200, saved)
                self.assertEqual(saved['files'][0]['position'], 2)
                self.assertGreater(saved['revision'], draft['revision'])

                deadline = time.monotonic() + 3
                while self.server.active_requests and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(self.request('/api/exit', {}), (200, {'status': 'stopping'}))
                self.assertTrue(stopping.wait(3))
                payload['revision'] = saved['revision']
                payload['layout'][0]['position'] = 3
                status, refused = self.request('/api/save', payload)
                self.assertEqual(status, 400, refused)
                self.assertIn('本机服务正在退出', refused['error'])
                self.assertEqual(self.server.sessions.load(draft['session_id'])['files'][0]['position'], 2)
            finally:
                committing.set()
                finish_reply.set()
                finish_shutdown.set()

    @unittest.skipUnless(os.name == 'nt', 'Windows native window registration uses file sharing')
    def test_live_other_window_blocks_service_exit_until_it_can_save_and_leaves(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        directory = self.server.desktop_windows
        directory.mkdir(parents=True)

        @contextmanager
        def open_window(window_id):
            handle = create(str(directory / (window_id + '.lock')), 0x40000000, 0, None, 1, 0x80, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                kernel.CloseHandle(handle)

        a, b = 'a' * 32, 'b' * 32
        photo = self.photo('Synthetic', 'Red-1.png')
        draft = self.server.sessions.open_root(photo.parent)
        payload = {'session_id': draft['session_id'], 'revision': draft['revision'], 'layout': [
            {'id': draft['files'][0]['id'], 'color': 'Red', 'position': 2},
        ]}
        with open_window(a):
            with open_window(b):
                status, response = self.request('/api/exit', {'window_id': a})
                self.assertEqual(status, 400)
                self.assertIn('可从标题栏关闭当前窗口', response['error'])
                self.assertFalse(self.server.stopping)
                status, saved = self.request('/api/save', payload)
                self.assertEqual(status, 200, saved)
                self.assertEqual(saved['files'][0]['position'], 2)
            self.assertTrue((directory / (b + '.lock')).is_file(), 'stale file from closing B without cleanup')
            status, response = self.request('/api/exit', {})
            self.assertEqual(status, 400)
            self.assertIn('其他图序窗口', response['error'])
            self.assertEqual(self.request('/api/exit', {'window_id': a}), (200, {'status':'stopping'}))
        self.assertEqual(self.server.sessions.load(draft['session_id'])['files'][0]['position'], 2)

    def test_recent_preparation_skips_bad_records_and_keeps_suffix_recovery(self):
        photo = self.photo('Original', 'Red-1.png')
        draft = self.server.sessions.open_root(photo.parent)
        prep = self.server.preparation
        plan = prep.prepare('suffix', root=photo.parent)
        renamed = prep.start(plan['preview_id'], background=False)
        renamed_path = photo.with_name('Red-1-.png')
        self.assertTrue(renamed_path.exists())
        task_path = prep.task_dir(renamed['task_id']) / 'task.json'
        record_path = task_path.with_name('rename-record.json')
        record = json.loads(record_path.read_text(encoding='utf-8'))
        # Simulate interruption after moving the original but before recording completion.
        durable_json(record_path, {**record, 'status': 'moving'})
        durable_json(task_path, {**renamed, 'status': 'running', 'worker_pid': 0})

        invalid_task = 'prep-' + 'a' * 24
        invalid_task_dir = prep.task_dir(invalid_task)
        invalid_task_dir.mkdir()
        (invalid_task_dir / 'task.json').write_text('{synthetic broken task', encoding='utf-8')
        invalid_record = 'prep-' + 'b' * 24
        invalid_record_dir = prep.task_dir(invalid_record)
        invalid_record_dir.mkdir()
        durable_json(invalid_record_dir / 'task.json', {
            'task_id': invalid_record, 'mode': 'suffix', 'status': 'running', 'worker_pid': 0,
        })
        (invalid_record_dir / 'rename-record.json').write_text('{synthetic broken commit', encoding='utf-8')

        st, recent = self.request('/api/prep-recent?details=1')
        self.assertEqual(st, 200, recent)
        self.assertCountEqual(recent['warnings'], [invalid_task, invalid_record])
        self.assertEqual([task['task_id'] for task in recent['tasks']], [renamed['task_id']])
        self.assertEqual(recent['tasks'][0]['recovery_status'], 'needs-recovery')
        self.assertEqual(self.request('/api/prep-recent'), (200, recent['tasks']))

        st, restored = self.request('/api/prep-undo', {'job_id': renamed['task_id']})
        self.assertEqual(st, 200, restored)
        self.assertEqual(restored['status'], 'undone')
        self.assertTrue(photo.exists())
        self.assertFalse(renamed_path.exists())
        self.assertEqual(self.server.sessions.load(draft['session_id'])['files'][0]['source_path'], str(photo))

    def test_slot_manifest_preview_keeps_its_approved_mapping_action_and_output_path(self):
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        self.server.reports.apply(self.server.reports.preview(report)['preview_id'])
        photo = self.photo('ME42 Photos', 'Red-1.png')
        draft = self.server.sessions.open_root(photo.parent)
        approved, new_default = self.base / 'approved', self.base / 'default'
        approved.mkdir()
        new_default.mkdir()
        self.server.sessions.set_output(new_default)
        alternate = {'Red': ['B000000002']}
        mapping = self.base / 'alternate.json'
        mapping.write_text(json.dumps(alternate), encoding='utf-8')
        exports = self.server.pipeline.exports
        original = exports.prepare(draft['session_id'], 'images', colors=['Red'], slots=['MAIN'],
                                   output_root=approved, mapping_override=alternate, mapping_path=mapping)
        st, preview = self.request('/api/slot-from-order', {'order': exports.manifest(original)})
        self.assertEqual(st, 200, preview)
        self.assertEqual(preview['action'], 'images')
        self.assertEqual(Path(preview['delivery_root']).parent, approved)
        self.assertEqual([item['target'] for item in preview['entries']], ['B000000002.MAIN.png'])
        self.assertFalse(Path(preview['delivery_root']).exists())

        st, task = self.request('/api/run', {'preview_id': preview['preview_id']})
        self.assertEqual(st, 200, task)
        deadline = time.monotonic() + 5
        while task['status'] in {'queued', 'running'} and time.monotonic() < deadline:
            time.sleep(.02)
            st, task = self.request('/api/task/' + task['task_id'])
            self.assertEqual(st, 200, task)
        self.assertEqual(task['status'], 'images-ready', task)
        self.assertEqual(Path(task['images_dir']).parent, Path(preview['delivery_root']))
        result, = Path(task['images_dir']).iterdir()
        self.assertEqual(result.name, 'B000000002.MAIN.png')
        self.assertEqual(result.read_bytes(), photo.read_bytes())
        self.assertFalse(any(new_default.iterdir()))

    def test_long_folder_exports_bound_both_archive_and_download_names(self):
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        self.server.reports.apply(self.server.reports.preview(report)['preview_id'])
        tail = '\U0001f9f5' * 6 if os.name == 'nt' else 'x' * 12
        photo = self.photo('ME42-' + 'x' * 235 + tail, 'Red-1.png')
        draft = self.server.sessions.open_root(photo.parent)
        sid = draft['session_id']
        export_directory = self.server.sessions.file(sid).parent / 'exports'
        output = self.base / 'approved'
        output.mkdir()

        def component_length(name):
            return len(name.encode('utf-16-le')) // 2 if os.name == 'nt' else len(os.fsencode(name))

        st, ordinary = self.request('/api/preview', {'session_id':sid, 'action':'organize'})
        self.assertEqual(st, 200, ordinary)
        st, scoped = self.request('/api/preview', {'session_id':sid, 'action':'organize',
                                                   'scope':{'mode':'colors', 'colors':['Red']}})
        self.assertEqual(st, 200, scoped)
        slot = self.server.pipeline.exports.prepare(sid, 'images', output_root=output)
        cases = [
            ('/api/export', {'session_id':sid, 'kind':'draft'}, '草稿', 3),
            ('/api/export', {'session_id':sid, 'kind':'confirmed', 'preview_id':ordinary['preview_id']}, '确认清单', 3),
            ('/api/export', {'session_id':sid, 'kind':'confirmed', 'preview_id':scoped['preview_id']}, '确认清单', 4),
            ('/api/slot-manifest', {'preview_id':slot['preview_id']}, '按位置确认单-v5', 5),
        ]
        for route, payload, label, version in cases:
            with self.subTest(label=label, version=version):
                existing = set(export_directory.glob('*.json'))
                status, headers, content = self.response(route, payload)
                self.assertEqual(status, 200, content)
                order = json.loads(content)
                self.assertEqual(order['format_version'], version)
                suggested = unquote(headers['Content-Disposition'].split("filename*=UTF-8''", 1)[1])
                self.assertTrue(suggested.endswith(f'-{label}.json'))
                self.assertLessEqual(component_length(suggested), 255)
                written, = set(export_directory.glob('*.json')) - existing
                self.assertRegex(written.name, rf'-{label}-[0-9a-f]{{8}}\.json$')
                self.assertLessEqual(component_length(written.name), 255)
                self.assertEqual(load_json(written), order)

    def packaged_zip(self):
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        self.server.reports.apply(self.server.reports.preview(report)['preview_id'])
        photo = self.photo('ME42 Photos', 'Red-1.png')
        draft = self.server.sessions.open_root(photo.parent)
        output = self.base / 'output'
        output.mkdir()
        plan = self.server.pipeline.exports.prepare(draft['session_id'], 'package', output_root=output)
        task = self.server.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'packaged', task)
        archive = Path(task['zip_files'][0])
        endpoint = '/api/download/' + task['task_id'] + '/0'
        return archive, endpoint, draft

    def test_native_zip_download_streams_once_and_reports_changed_file_without_navigation(self):
        archive, endpoint, draft = self.packaged_zip()
        old_bytes = archive.read_bytes()
        first = 'a' * 32
        self.assertEqual(self.request('/api/download-status/' + first), (200, {'status': 'pending'}))
        with patch('local_app_v3.copy_verified_snapshot', wraps=copy_verified_snapshot) as verify:
            status, headers, content = self.response(endpoint + '?request=' + first)
        self.assertEqual(status, 200)
        self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
        self.assertEqual(content, old_bytes)
        verify.assert_called_once()
        self.assertEqual(self.request('/api/download-status/' + first), (200, {'status': 'started'}))

        archive.write_bytes(bytes([old_bytes[0] ^ 1]) + old_bytes[1:])
        second = 'b' * 32
        status, headers, content = self.response(endpoint + '?request=' + second)
        self.assertEqual(status, 204)
        self.assertEqual(content, b'')
        self.assertIsNone(headers.get('Content-Disposition'))
        self.assertEqual(self.request('/api/download-status/' + second), (200, {
            'status': 'failed', 'error': 'ZIP 已变化，请核对本批成果或重新打包',
        }))
        self.assertEqual(self.request(endpoint), (400, {'error': 'ZIP 已变化，请核对本批成果或重新打包'}))
        self.assertEqual(self.server.sessions.load(draft['session_id'])['revision'], draft['revision'])

    def test_native_zip_sends_the_verified_bytes_if_the_original_changes_before_the_response(self):
        archive, endpoint, _ = self.packaged_zip()
        original = archive.read_bytes()
        changed = bytes([original[0] ^ 1]) + original[1:]
        identity = archive.stat().st_ino
        send = Handler.send_stream

        def edit_before_sending(handler, stream, size, content_type, **kwargs):
            self.assertTrue(stream._rolled)
            with archive.open('r+b') as writable:
                writable.write(changed)
            self.assertEqual(archive.stat().st_ino, identity)
            return send(handler, stream, size, content_type, **kwargs)

        first = 'e' * 32
        with (patch('local_app_v3.SNAPSHOT_MEMORY_BYTES', 1),
              patch.object(Handler, 'send_stream', edit_before_sending)):
            status, headers, body = self.response(endpoint + '?request=' + first)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Length'], str(len(original)))
        self.assertEqual(body, original)
        self.assertEqual(archive.read_bytes(), changed)
        self.assertEqual(self.request('/api/download-status/' + first), (200, {'status': 'started'}))

        second = 'f' * 32
        status, headers, body = self.response(endpoint + '?request=' + second)
        self.assertEqual((status, headers.get('Content-Disposition'), body), (204, None, b''))
        self.assertEqual(self.request('/api/download-status/' + second), (200, {
            'status': 'failed', 'error': 'ZIP 已变化，请核对本批成果或重新打包',
        }))

    def test_legacy_zip_download_without_a_receipt_still_streams_directly(self):
        from local_app_v3 import LocalServer as LegacyV3
        from local_app_v31 import LocalServer as LegacyV31

        for server_type in (LegacyV3, LegacyV31):
            with self.subTest(version=server_type.__module__), server_type(self.base / server_type.__module__) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    task_id = 'v3-' + 'f' * 24
                    job = server.pipeline.task_path(task_id)
                    job.mkdir()
                    path = job / 'legacy.zip'
                    with ZipFile(path, 'w') as archive:
                        archive.writestr('test.txt', 'legacy ZIP')
                    task = {'task_id': task_id, 'status': 'packaged', 'zip_files': [str(path)]}
                    with (patch.object(server.pipeline, 'task', return_value=task),
                          patch('local_app_v3.SpooledTemporaryFile') as snapshot):
                        status, headers, body = self.response(f'/api/download/{task_id}/0', server=server)
                    self.assertEqual((status, body), (200, path.read_bytes()))
                    self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
                    snapshot.assert_not_called()
                finally:
                    server.shutdown()
                    worker.join(timeout=5)

    def check_download_shutdown(self, *, disconnect):
        archive, untracked, _ = self.packaged_zip()
        tracked = 'c' * 32
        endpoint = untracked if disconnect else untracked + '?request=' + tracked
        checking_zip, release_check = threading.Event(), threading.Event()
        headers_sent, release_body = threading.Event(), threading.Event()
        stopping, finish_shutdown = threading.Event(), threading.Event()
        zip_package = Handler.zip_package
        end_headers = Handler.end_headers
        shutdown = self.server.shutdown

        def pause_zip_check(*args):
            checking_zip.set()
            if not release_check.wait(5):
                raise TimeoutError('synthetic ZIP check barrier timed out')
            return zip_package(*args)

        def pause_zip_body(handler):
            end_headers(handler)
            if handler.path == endpoint and not headers_sent.is_set():
                headers_sent.set()
                if not release_body.wait(5):
                    raise TimeoutError('synthetic ZIP stream barrier timed out')

        def pause_shutdown():
            stopping.set()
            finish_shutdown.wait(5)
            shutdown()

        client = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        self.addCleanup(client.close)
        client.connect()
        # Keep a duplicate active socket handle after HTTP/1.0 hands ownership to the response.
        with (ThreadPoolExecutor(max_workers=1) as pool,
              client.sock.dup() as connection,
              patch.object(Handler, 'zip_package', staticmethod(pause_zip_check)),
              patch.object(Handler, 'end_headers', pause_zip_body),
              patch.object(self.server, 'shutdown', side_effect=pause_shutdown)):
            try:
                client.request('GET', endpoint, headers={'X-Glassbox-Token': self.server.token})
                response = pool.submit(client.getresponse)
                self.assertTrue(checking_zip.wait(3))
                busy = (400, {'error': '任务正在运行，结束后再退出'})
                self.assertEqual(self.request('/api/exit', {}), busy)
                release_check.set()
                with response.result(timeout=3) as download:
                    self.assertEqual(download.status, 200)
                    self.assertTrue(download.getheader('Content-Disposition').startswith('attachment;'))
                    self.assertTrue(headers_sent.wait(3))
                    self.assertEqual(self.request('/api/exit', {}), busy)
                    self.assertFalse(self.server.stopping)
                    if disconnect:
                        linger = struct.pack('hh' if os.name == 'nt' else 'ii', 1, 0)
                        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                        download.close()
                        connection.close()
                    release_body.set()
                    if not disconnect:
                        self.assertEqual(download.read(), archive.read_bytes())
                deadline = time.monotonic() + 3
                while self.server.active_requests and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(self.request('/api/exit', {}), (200, {'status': 'stopping'}))
                self.assertTrue(stopping.wait(3))
                rejected = 'd' * 32
                self.assertEqual(self.response(untracked + '?request=' + rejected)[0], 204)
                status, receipt = self.request('/api/download-status/' + rejected)
                self.assertEqual(status, 200)
                self.assertEqual(receipt['status'], 'failed')
                self.assertIn('本机服务正在退出', receipt['error'])
            finally:
                release_check.set()
                release_body.set()
                finish_shutdown.set()

    def test_exit_waits_for_a_native_zip_stream_to_send_its_last_byte(self):
        self.check_download_shutdown(disconnect=False)

    def test_an_unticketed_zip_client_disconnect_releases_exit_protection(self):
        self.check_download_shutdown(disconnect=True)


if __name__ == '__main__':
    unittest.main()
