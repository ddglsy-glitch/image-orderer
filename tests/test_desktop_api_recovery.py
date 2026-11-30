"""Synthetic loopback regressions for desktop operations and recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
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

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app' / 'scripts'))

import drops_v34
from local_app_v3 import file_digest
from local_app_v34 import Handler, LocalServer
from rename_files import durable_json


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

    def response(self, endpoint, data=None):
        with_connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            with_connection.request('POST' if data is not None else 'GET', endpoint,
                                    body=None if data is None else json.dumps(data),
                                    headers={'X-Glassbox-Token': self.server.token, 'Content-Type': 'application/json'})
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

    def test_exit_is_refused_during_a_confirmed_drop_and_stopping_refuses_new_drops(self):
        first = self.photo('Original', 'Red-1.png')
        second = self.photo('Another', 'Red-1.png')
        addition = self.photo('External', 'Red-2.png', 'pink')
        other_addition = self.photo('External', 'Red-3.png', 'purple')
        first_draft = self.server.sessions.open_root(first.parent)
        second_draft = self.server.sessions.open_root(second.parent)
        st, plan = self.request('/api/drop/preview', {'paths': [str(addition)], 'session_id': first_draft['session_id']})
        self.assertEqual(st, 200, plan)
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
        with patch('local_app_v3.file_digest', wraps=file_digest) as verify:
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
