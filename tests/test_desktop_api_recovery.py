"""Synthetic loopback regressions for desktop operations and recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from http.cookiejar import CookieJar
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
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener
from zipfile import ZipFile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app' / 'scripts'))

import drops_v34
from export_v33 import SLOT_WORKER
from image_zip import load_json
from local_app_v3 import copy_verified_snapshot, open_image_source
from local_app_v34 import Handler, LocalServer
from rename_files import durable_json
from session_v34 import Sessions
from task_journal import worker_active


class DesktopApiRecoveryTests(unittest.TestCase):
    def setUp(self):
        base = self.enterContext(TemporaryDirectory(prefix='image-orderer-api-recovery-'))
        self.base = Path(base).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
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

    def test_desktop_remembers_an_open_draft_across_ports_and_clears_only_that_selection(self):
        import re

        photo = self.photo('ME42 last draft', 'Red.png')
        sessions = self.server.sessions
        a, b = (sessions.open_root(photo.parent)['session_id'] for _ in range(2))

        def boot(server):
            status, _, page = self.response('/', server=server)
            self.assertEqual(status, 200)
            self.assertIn(b'/assets/desktop-session.js', page)
            return json.loads(re.search(rb'window\.BOOT=(.*?);</script>', page).group(1))

        self.assertNotIn('lastSession', boot(self.server))
        self.assertEqual(self.request('/api/desktop-session', {'session_id': a}), (200, {'lastSession': a}))
        with LocalServer(sessions.workspace, runtime_directory=self.base / 'second runtime') as restarted:
            self.assertNotEqual(restarted.server_port, self.server.server_port)
            thread = threading.Thread(target=restarted.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            thread.start()
            try:
                self.assertEqual(boot(restarted)['lastSession'], a)
                status, _, _ = self.response('/api/desktop-session', {'session_id': b}, server=restarted)
                self.assertEqual(status, 200)
                self.assertEqual(self.request('/api/desktop-session', {'session_id': a, 'end': True}),
                                 (200, {'lastSession': b}))
                self.assertEqual(boot(self.server)['lastSession'], b)
                self.assertEqual(self.response('/api/desktop-session', {'session_id': b, 'end': True},
                                               server=restarted)[0], 200)
                self.assertIsNone(boot(self.server)['lastSession'])
                self.assertTrue(sessions.file(b).is_file())
            finally:
                restarted.shutdown()
                thread.join(timeout=5)

    def test_draft_export_rejects_a_revision_the_window_never_loaded(self):
        photo = self.photo('DEMO42', 'Red-1.png')
        state = self.server.sessions.open_root(photo.parent)
        sid, before = state['session_id'], state['revision']
        status, saved = self.request('/api/save', {
            'session_id': sid, 'revision': before,
            'layout': [{**row, 'position': 3} for row in state['files']],
        })
        self.assertEqual(status, 200, saved)
        self.assertGreater(saved['revision'], before)
        for stale in (before, True, None):
            with self.subTest(stale=stale):
                status, response = self.request('/api/export', {'session_id': sid, 'revision': stale})
                self.assertEqual(status, 400, response)
                self.assertIn('过期', response['error'])
        for payload in ({'revision': saved['revision']}, {}):
            status, order = self.request('/api/export', {'session_id': sid, **payload})
            self.assertEqual(status, 200, order)
            self.assertEqual(order['revision'], saved['revision'])
            self.assertEqual(order['files'][0]['position'], 3)

    def test_missing_catalog_keeps_old_case_variants_readable_and_allows_undo(self):
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'locks')))
        report = self.base / 'products.csv'
        report.write_text('Seller SKU,Child ASIN\nME42-Red-S,B000000091\n', encoding='utf8')
        reports = self.server.reports
        reports.apply(reports.preview(report)['preview_id'])
        first = self.photo('ME42', 'Red (1).png')
        second = self.photo('ME42', 'Red (2).png')
        original = {photo.name: (photo.stat().st_ino, photo.read_bytes()) for photo in (first, second)}
        sessions = self.server.sessions
        state = sessions.open_root(first.parent)
        sid = state['session_id']
        plan = self.server.pipeline.prepare(sid, 'organize')
        job = self.server.pipeline.start(plan['preview_id'], background=False)
        legacy = sessions.load(sid)
        legacy['files'][1]['color'] = 'RED'
        legacy.pop('product_proof', None)
        durable_json(sessions.file(sid), legacy)
        snapshot = sessions.workspace / 'catalogs' / state['catalog_version'] / 'catalog.json'
        moved = snapshot.rename(self.base / 'temporarily-unavailable.json')
        before = sessions.file(sid).read_bytes()

        status, opened = self.request('/api/session/' + sid)
        self.assertEqual(status, 200, opened)
        self.assertEqual([row['color'] for row in opened['files']], [row['color'] for row in legacy['files']])
        self.assertIn('商品数据', opened['product_warning'])
        self.assertEqual(sessions.file(sid).read_bytes(), before)
        status, undo = self.request('/api/undo', {'job_id': job['task_id']})
        self.assertEqual(status, 200, undo)
        self.assertEqual({p.name: (p.stat().st_ino, p.read_bytes()) for p in first.parent.iterdir()}, original)
        moved.rename(snapshot)
        self.assertEqual({row['color'] for row in sessions.load(sid)['files']}, {'Red'})

    def test_one_cookie_jar_can_read_images_from_two_local_service_ports(self):
        from local_app_v3 import LocalServer as LegacyServer

        old_photo = self.photo('old-session', 'Red.png')
        current_photo = self.photo('current-session', 'Blue.png', color='blue')
        with LegacyServer(self.base / 'old-workspace') as old:
            worker = threading.Thread(target=old.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            worker.start()
            try:
                opener = build_opener(HTTPCookieProcessor(CookieJar()))
                images = []
                for server, photo in ((old, old_photo), (self.server, current_photo)):
                    state = server.sessions.open_root(photo.parent)
                    path = f"/api/image/{state['session_id']}/{state['files'][0]['id']}"
                    images.append((server.origin + path, photo.read_bytes()))
                    with opener.open(server.origin + '/?' + urlencode({'key': server.token}), timeout=5) as response:
                        self.assertEqual(response.status, 200)
                        response.read()
                for url, expected in images:
                    with opener.open(url, timeout=5) as response:
                        self.assertEqual(response.read(), expected)
                request = Request(old.origin + '/api/save', data=b'{}', headers={'Content-Type': 'application/json'})
                with self.assertRaises(HTTPError) as rejected:
                    opener.open(request, timeout=5)
                self.assertIn('本机会话已失效', json.loads(rejected.exception.read())['error'])
            finally:
                old.shutdown()
                worker.join(timeout=5)

    def test_expired_session_reply_survives_a_short_delayed_post_body(self):
        from local_app_v3 import Handler as BaseHandler, LocalServer as LegacyServer

        with LegacyServer(self.base / 'old-workspace') as old:
            worker = threading.Thread(target=old.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            worker.start()
            try:
                for server, route in ((old, '/api/save'), (self.server, '/api/color-key')):
                    with self.subTest(route=route), patch.object(BaseHandler, 'body', side_effect=AssertionError('unauthenticated body parsed')):
                        connection = HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                        try:
                            connection.putrequest('POST', route)
                            connection.putheader('Content-Length', '2')
                            connection.putheader('Cookie', f'glassbox_{server.server_port}=expired')
                            connection.endheaders()
                            time.sleep(.05)
                            connection.send(b'{}')
                            response = connection.getresponse()
                            self.assertEqual(response.status, 400)
                            self.assertIn('本机会话已失效', json.loads(response.read())['error'])
                        finally:
                            connection.close()
            finally:
                old.shutdown()
                worker.join(timeout=5)
        status, value = self.request('/api/color-key', {'label':'Red'})
        self.assertEqual((status, value['color_keys'][0][0]), (200, 'Red'))

    def test_scoped_layout_can_save_and_restore_its_last_photo_in_a_color(self):
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'scope-locks')))
        photos = [self.photo('color-move', color + '-1.png', color.lower()) for color in ('Red', 'Blue', 'Green')]
        state = self.server.sessions.open_root(photos[0].parent)
        sid = state['session_id']
        endpoint = f'/api/session/{sid}'
        layout = [{key: row[key] for key in ('id', 'color', 'position')} for row in state['files']]
        scoped = {'mode': 'colors', 'colors': ['Red', 'Blue']}
        whole = {'mode': 'all', 'colors': []}
        moved = [dict(row, color='Blue', position=2) if row['color'] == 'Red' else row for row in layout]

        def save(current, next_layout, scope, expected=200):
            status, result = self.request('/api/save', {'session_id': sid, 'revision': current['revision'],
                                          'layout': next_layout, 'scope': scope, 'extra_colors': []})
            self.assertEqual(status, expected, result)
            return result

        initial = save(state, layout, scoped)
        last_red_moved = save(initial, moved, scoped)
        self.assertEqual(last_red_moved['scope'], scoped)
        self.assertEqual(last_red_moved['extra_colors'], ['Red'])
        status, reopened = self.request(endpoint)
        self.assertEqual(status, 200, reopened)
        self.assertEqual(reopened['scope'], scoped)
        self.assertEqual(reopened['extra_colors'], ['Red'])
        self.assertEqual([{key: row[key] for key in ('id', 'color', 'position')} for row in reopened['files']], moved)

        still_scoped = save(reopened, moved, scoped)
        status, preview = self.request('/api/preview', {'session_id': sid, 'revision': still_scoped['revision'],
                                       'scope': scoped, 'action': 'organize'})
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview['scope'], scoped)
        green = next(row for row in layout if row['color'] == 'Green')
        self.assertEqual(preview['untouched_ids'], [green['id']])
        self.assertEqual(preview['handled_colors'], ['Blue'])

        undone = save(still_scoped, layout, scoped)
        self.assertEqual(undone['extra_colors'], [])
        self.assertEqual([{key: row[key] for key in ('id', 'color', 'position')} for row in undone['files']], layout)
        emptied_again = save(undone, moved, scoped)
        all_colors = save(emptied_again, moved, whole)
        self.assertEqual(all_colors['scope'], whole)
        self.assertEqual(all_colors['extra_colors'], [])
        rejected = save(all_colors, moved, {'mode': 'colors', 'colors': ['Orange']}, expected=400)
        self.assertIn('本任务找不到唯一颜色：Orange', rejected['error'])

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

    def test_import_restores_layout_without_switching_the_confirmed_catalog(self):
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'report-restore-locks')))
        reports = self.base / 'reports'
        reports.mkdir()

        def install(name, asin):
            path = reports / (name + '.csv')
            path.write_text('Seller SKU,Child ASIN\nME42-Red-S,' + asin + '\n', encoding='utf-8')
            status, plan = self.request('/api/report/preview', {'path': str(path)})
            self.assertEqual(status, 200, plan)
            status, report = self.request('/api/report/apply', {'preview_id': plan['preview_id']})
            self.assertEqual(status, 200, report)
            return report['version']

        for version in (3, 4, 6):
            with self.subTest(format_version=version):
                old_report = install('old', 'B000000081')
                folder = self.base / f'format-{version}' / 'ME42'
                folder.mkdir(parents=True)
                photo = folder / 'Red-1.png'
                Image.new('RGB', (3, 3), 'red').save(photo)
                options = {'paths': [photo], 'session_id': 'sel-' + 'd' * 32} if version == 6 else {}
                draft = self.server.sessions.open_root(folder, **options)
                sid = draft['session_id']
                if version == 4:
                    draft = self.server.sessions.update(sid, {'revision': draft['revision'], 'layout': draft['files'],
                                                               'scope': {'mode': 'colors', 'colors': ['Red']}})
                status, order = self.request('/api/export', {'session_id': sid})
                self.assertEqual(status, 200, order)
                self.assertEqual((order['format_version'], order['catalog_version']), (version, old_report))
                row, = draft['files']
                status, changed = self.request('/api/save', {'session_id': sid, 'revision': draft['revision'],
                                               'layout': [{'id': row['id'], 'color': 'Red', 'position': 2}]})
                self.assertEqual(status, 200, changed)
                new_report = install('corrected', 'B000000091')
                status, change = self.request('/api/catalog-switch/preview', {'session_id': sid})
                self.assertEqual(status, 200, change)
                status, switched = self.request('/api/catalog-switch/apply', {'session_id': sid,
                                                'revision': change['revision'], 'version': new_report})
                self.assertEqual(status, 200, switched)
                self.assertEqual(switched['catalog_version'], new_report)
                status, restored = self.request('/api/import', {'session_id': sid, 'revision': switched['revision'], 'order': order})
                self.assertEqual(status, 200, restored)
                self.assertEqual((restored['catalog_version'], restored['files'][0]['position']), (new_report, 1))
                self.assertEqual(restored['revision'], switched['revision'] + 1)
                output = folder.parent / 'deliveries'
                output.mkdir()
                pipeline = self.server.pipeline
                output_plan = pipeline.exports.prepare(sid, 'package', slots=['MAIN'], output_root=output)
                task = pipeline.start(output_plan['preview_id'], background=False)
                self.assertEqual(task['status'], 'packaged', task)
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.png'])
                    self.assertEqual(archive.read('B000000091.MAIN.png'), photo.read_bytes())

    def test_scoped_import_keeps_the_current_layout_of_unselected_colors(self):
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'scope-restore-locks')))
        for version in (4, 6):
            with self.subTest(format_version=version):
                red = self.photo(f'Scoped-{version}', 'Red-1.png')
                blue = self.photo(f'Scoped-{version}', 'Blue-1.png', 'blue')
                extra_blue = self.photo(f'Scoped-{version}', 'Blue-2.png', 'navy')
                options = {'paths': [red, blue, extra_blue], 'session_id': 'sel-' + 'e' * 32} if version == 6 else {}
                draft = self.server.sessions.open_root(red.parent, **options)
                sid = draft['session_id']
                red_scope = {'mode': 'colors', 'colors': ['Red']}
                status, scoped = self.request('/api/save', {'session_id': sid, 'revision': draft['revision'],
                                              'layout': draft['files'], 'scope': red_scope})
                self.assertEqual(status, 200, scoped)
                status, order = self.request('/api/export', {'session_id': sid})
                self.assertEqual(status, 200, order)
                self.assertEqual(order['format_version'], version)

                recent = list(reversed(scoped['files']))
                for index, row in enumerate(recent, 3):
                    row['position'] = index
                status, changed = self.request('/api/save', {'session_id': sid, 'revision': scoped['revision'],
                                               'layout': recent, 'scope': {'mode': 'all'}, 'extra_colors': ['Green']})
                self.assertEqual(status, 200, changed)
                status, restored = self.request('/api/import', {'session_id': sid, 'revision': changed['revision'], 'order': order})
                self.assertEqual(status, 200, restored)
                self.assertEqual(restored['scope'], red_scope)
                self.assertEqual(restored['extra_colors'], ['Green'])
                self.assertEqual([row['position'] for row in restored['files'] if row['color'] == 'Red'], [1])
                self.assertEqual([row for row in restored['files'] if row['color'] == 'Blue'],
                                 [row for row in changed['files'] if row['color'] == 'Blue'])

    def test_retained_desktop_cannot_change_a_product_and_keep_old_confirmation(self):
        from local_app_v3 import LocalServer as ServerV30
        from local_app_v31 import LocalServer as ServerV31
        from local_app_v32 import LocalServer as ServerV32

        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'product-confirmation-locks')))
        report = self.base / 'products.csv'
        report.write_text('Seller SKU,Child ASIN\nA1-Red-S,B000000091\nB2-Red-S,B000000092\n', encoding='utf-8')
        reports = self.server.reports
        reports.apply(reports.preview(report)['preview_id'])
        photo = self.photo('A1', 'Red-1.png')
        sessions = self.server.sessions
        initial = sessions.open_root(photo.parent)
        sid = initial['session_id']
        confirmed = sessions.confirm_product(sid, 'A1')
        self.assertEqual(confirmed['product_proof']['product'], 'A1')
        saved = sessions.file(sid)
        before = saved.read_bytes()
        data = {'session_id': sid, 'revision': confirmed['revision'], 'product': 'B2',
                'confirm_product': True, 'layout': confirmed['files']}

        for Server in (ServerV30, ServerV31, ServerV32):
            with self.subTest(server=Server.__module__), Server(sessions.workspace) as retained:
                worker = threading.Thread(target=retained.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    status, _, response = self.response('/api/save', data, server=retained)
                    self.assertEqual(status, 400, response)
                    self.assertIn('请使用当前版本图序确认款号', json.loads(response)['error'])
                    self.assertEqual(saved.read_bytes(), before)
                finally:
                    retained.shutdown()
                    worker.join(timeout=5)

        status, current = self.request('/api/save', data)
        self.assertEqual(status, 200, current)
        self.assertEqual(current['product'], 'B2')
        self.assertEqual(sessions.load(sid)['product_proof']['product'], 'B2')
        out = self.base / 'out'
        out.mkdir()
        pipeline = self.server.pipeline
        plan = pipeline.exports.prepare(sid, 'package', slots=['MAIN'], output_root=out)
        packaged = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(packaged['status'], 'packaged', packaged)
        with ZipFile(packaged['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000092.MAIN.png'])
            self.assertEqual(archive.read('B000000092.MAIN.png'), photo.read_bytes())

    def test_retained_first_product_choice_binds_the_report_and_can_be_cleared(self):
        from catalog_v31 import Reports
        from local_app_v3 import LocalServer as ServerV30
        from local_app_v31 import LocalServer as ServerV31
        from local_app_v32 import LocalServer as ServerV32

        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'first-product-locks')))
        report = self.base / 'products.csv'
        report.write_text('Seller SKU,Child ASIN\nA1-Red-S,B000000091\n', encoding='utf-8')
        for Server in (ServerV30, ServerV31, ServerV32):
            with self.subTest(server=Server.__module__), Server(self.base / Server.__module__) as retained:
                photo = self.photo('photos-' + Server.__module__, 'Red (7).png')
                original = photo.read_bytes()
                sessions = retained.sessions
                draft = sessions.open_root(photo.parent)
                sid = draft['session_id']
                self.assertEqual((draft['product'], draft['catalog_version']), ('', None))
                reports = Reports(sessions)
                report_version = reports.apply(reports.preview(report)['preview_id'])['version']
                worker = threading.Thread(target=retained.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()

                def save_product(state, choice):
                    command = {'session_id': sid, 'revision': state['revision'], 'product': choice, 'layout': state['files']}
                    status, _, response = self.response('/api/save', command, server=retained)
                    self.assertEqual(status, 200, response)
                    return json.loads(response)

                try:
                    confirmed = save_product(draft, 'a1-red-s')
                    self.assertEqual((confirmed['product'], confirmed['catalog_version']), ('A1', report_version))
                    cleared = save_product(confirmed, '')
                    self.assertEqual((cleared['product'], cleared['catalog_version']), ('', report_version))
                    persisted = load_json(sessions.file(sid))
                    self.assertEqual((persisted['product'], persisted['catalog_version']), ('', report_version))
                    state = save_product(cleared, 'A1')
                    self.assertEqual(state['catalog_version'], report_version)
                    options = {}
                    if Server is not ServerV30:
                        output = self.base / ('delivery-' + Server.__module__)
                        output.mkdir()
                        options['output_root'] = output
                    plan = retained.pipeline.prepare(sid, 'package', **options)
                    task = retained.pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(task['status'], 'packaged', task)
                    with ZipFile(task['zip_files'][0]) as archive:
                        self.assertEqual(archive.namelist(), ['B000000091.MAIN.png'])
                        self.assertEqual(archive.read('B000000091.MAIN.png'), original)
                finally:
                    retained.shutdown()
                    worker.join(timeout=5)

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

    def test_previews_require_the_revision_visible_in_the_requesting_window(self):
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'preview-locks')))
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf8')
        self.server.reports.apply(self.server.reports.preview(report)['preview_id'])
        main = self.photo('ME42', 'Red-1.png')
        new_main = self.photo('ME42', 'Red-2.png', 'purple')
        output = self.base / 'output'
        output.mkdir()
        self.server.sessions.set_output(output)
        sid = self.server.sessions.open_root(main.parent)['session_id']
        endpoint = '/api/session/' + sid
        _, window_a = self.request(endpoint)
        _, window_b = self.request(endpoint)
        status, saved = self.request('/api/save', {'session_id': sid, 'revision': window_b['revision'],
                                     'layout': [{**row, 'position': 3 - row['position']} for row in window_b['files']]})
        self.assertEqual(status, 200, saved)
        self.assertEqual(next(row['source_path'] for row in window_a['files'] if row['position'] == 1), str(main))
        main_id = next(row['id'] for row in window_a['files'] if row['position'] == 1)
        previews = self.server.pipeline.previews
        before = list(previews.iterdir())
        original = {path: path.read_bytes() for path in (main, new_main)}
        for route, options in (('/api/preview', {'action': 'organize'}),
                               ('/api/preview', {'action': 'organize', 'operation': 'rename-only',
                                                 'targets': [{'id': main_id, 'name': 'Red-approved.png'}]}),
                               ('/api/slot-preview', {'action': 'package', 'slots': ['MAIN']})):
            with self.subTest(route=route, options=options):
                for revision in (window_a['revision'], str(saved['revision']), None, True):
                    status, refused = self.request(route, {'session_id': sid, 'revision': revision, **options})
                    self.assertEqual(status, 400, refused)
                    self.assertIn('请重新载入任务', refused['error'])
        self.assertEqual(list(previews.iterdir()), before)
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        self.assertFalse(list(output.iterdir()))

        _, reloaded = self.request(endpoint)
        current = {'session_id': sid, 'revision': reloaded['revision']}
        status, ordinary = self.request('/api/preview', {**current, 'action': 'organize'})
        self.assertEqual(status, 200, ordinary)
        self.assertEqual(next(row['old'] for row in ordinary['summary'] if row['slot'] == 'MAIN'), str(new_main))
        status, rename = self.request('/api/preview', {**current, 'action': 'organize', 'operation': 'rename-only',
                                                       'targets': [{'id': main_id, 'name': 'Red-approved.png'}]})
        self.assertEqual(status, 200, rename)
        self.assertEqual(Path(rename['summary'][0]['new']).name, 'Red-approved.png')
        status, slot = self.request('/api/slot-preview', {**current, 'action': 'package', 'slots': ['MAIN']})
        self.assertEqual(status, 200, slot)
        self.assertEqual(slot['entries'][0]['source'], str(new_main))
        result = self.server.pipeline.start(slot['preview_id'], background=False)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.read('B000000001.MAIN.png'), original[new_main])

    def test_retained_preview_servers_accept_legacy_requests_and_reject_explicit_stale_revisions(self):
        from local_app_v3 import LocalServer as ServerV3
        from local_app_v31 import LocalServer as ServerV31
        from local_app_v32 import LocalServer as ServerV32
        from local_app_v33 import LocalServer as ServerV33

        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'preview-locks')))
        for server_type in (ServerV3, ServerV31, ServerV32, ServerV33):
            with self.subTest(version=server_type.__module__), server_type(self.base / server_type.__module__) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    photo = self.photo('photos-' + server_type.__module__, 'Red-1.png')
                    draft = server.sessions.open_root(photo.parent)
                    sid = draft['session_id']
                    server.sessions.update(sid, {'revision': draft['revision'], 'layout': [
                        {**draft['files'][0], 'position': 2}
                    ]})
                    data = {'session_id': sid, 'action': 'organize'}
                    status, _, body = self.response('/api/preview', {**data, 'revision': draft['revision']}, server=server)
                    self.assertEqual(status, 400, body)
                    self.assertIn('请重新载入任务', json.loads(body)['error'])
                    status, _, body = self.response('/api/preview', data, server=server)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(json.loads(body)['summary'][0]['slot'], 'PT01')
                finally:
                    server.shutdown()
                    worker.join(timeout=5)

    def test_retained_desktop_cannot_save_a_modern_scoped_draft(self):
        from local_app_v3 import LocalServer as ServerV3
        from local_app_v31 import LocalServer as ServerV31

        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'scope-locks')))
        sessions = self.server.sessions
        for server_type in (ServerV3, ServerV31):
            with self.subTest(version=server_type.__module__), server_type(sessions.workspace) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    folder = 'photos-' + server_type.__module__
                    red = self.photo(folder, 'Red-1.png')
                    blue = self.photo(folder, 'Blue-1.png', 'blue')
                    initial = sessions.open_root(red.parent)
                    sid = initial['session_id']
                    scoped = sessions.update(sid, {'revision': initial['revision'], 'layout': initial['files'],
                                                   'scope': {'mode': 'colors', 'colors': ['Red']}})
                    draft = sessions.file(sid)
                    before = draft.read_bytes()
                    status, _, response = self.response('/api/session/' + sid, server=server)
                    self.assertEqual(status, 200, response)
                    old_view = json.loads(response)
                    self.assertEqual(old_view['scope'], scoped['scope'])
                    moved = [{**row, 'position': 3} if row['color'] == 'Blue' else row for row in old_view['files']]
                    for layout in (moved, [{**row, 'position': None} for row in old_view['files']]):
                        save = {'session_id': sid, 'revision': old_view['revision'], 'layout': layout}
                        status, _, response = self.response('/api/save', save, server=server)
                        self.assertEqual(status, 400, response)
                        self.assertIn('请使用当前版本图序', json.loads(response)['error'])
                    self.assertEqual(draft.read_bytes(), before)
                    self.assertTrue(red.is_file())
                    self.assertTrue(blue.is_file())

                    later = self.photo('all-' + server_type.__module__, 'Red-1.png')
                    old_draft = server.sessions.open_root(later.parent)
                    save = {'session_id': old_draft['session_id'], 'revision': old_draft['revision'],
                            'layout': [{**old_draft['files'][0], 'position': 3}]}
                    status, _, response = self.response('/api/save', save, server=server)
                    self.assertEqual(status, 200, response)
                    self.assertEqual(json.loads(response)['files'][0]['position'], 3)
                finally:
                    server.shutdown()
                    worker.join(timeout=5)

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

    def test_inline_preview_requires_a_supported_raster_with_matching_bytes(self):
        photo = self.photo('Preview files', 'Red-1.png')
        placeholder = photo.with_suffix('.svg')
        placeholder.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"/>')
        mismatch = photo.with_name('Red-2.jpg')
        mismatch.write_bytes(photo.read_bytes())
        sessions = self.server.sessions
        state = sessions.open_root(photo.parent)
        sid = state['session_id']
        rows = {Path(row['source_path']).name: row for row in state['files']}
        def endpoint(path):
            return f"/api/image/{sid}/{rows[path.name]['id']}"
        status, headers, data = self.response(endpoint(photo))
        self.assertEqual((status, headers['Content-Type'], headers['X-Content-Type-Options'], data),
                         (200, 'image/png', 'nosniff', photo.read_bytes()))
        for file in (placeholder, mismatch):
            self.assertFalse(rows[file.name]['supported'])
            # Historic registrations might have trusted only a suffix.
            rows[file.name]['supported'] = True
        durable_json(sessions.file(sid), state)
        for file in (placeholder, mismatch):
            status, headers, data = self.response(endpoint(file))
            self.assertEqual((status, headers.get_content_type(), headers['X-Content-Type-Options']),
                             (403, 'application/json', 'nosniff'))
            self.assertIn('error', json.loads(data))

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

        # The worker publishes images-ready before saving the draft's last_output_job.
        journal = self.server.pipeline.task_path(preview['job_id']) / 'task.json'
        def wait_for_slot_worker():
            deadline = time.monotonic() + 5
            while journal.is_file() and worker_active(journal, SLOT_WORKER):
                if time.monotonic() >= deadline:
                    self.fail('Slot worker still holds its batch lock during fixture cleanup')
                time.sleep(.02)
        self.addCleanup(wait_for_slot_worker)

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

    def test_confirmed_output_directory_survives_desktop_to_cli_handoff(self):
        import subprocess
        from local_app_v31 import LocalServer as RetainedServer

        report = self.base / 'report.tsv'
        report.write_text('SKU\tASIN\nME42-Red-S\tB000000001\n', encoding='utf8')
        self.server.reports.apply(self.server.reports.preview(report)['preview_id'])
        workspace = self.server.sessions.workspace
        for tag, entry in [('v31', 'workflow_v31.py'), ('v32', 'workflow_v32.py'), ('v34', 'workflow_v34.py')]:
            with self.subTest(entry=entry):
                source = self.photo('ME42 ' + tag, 'Red.png')
                expected = source.read_bytes()
                chosen = self.base / ('chosen ' + tag)
                chosen.mkdir()
                server = self.server
                if tag == 'v31':
                    server = self.enterContext(RetainedServer(workspace))
                    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                    worker.start()
                    self.addCleanup(server.shutdown)
                sessions = server.sessions
                state = sessions.open_root(source.parent)
                sessions.set_output(chosen)
                args = {'session_id':state['session_id'], 'revision':state['revision']}
                status, _, body = self.response('/api/preview', {**args, 'action':'package'}, server=server)
                self.assertEqual(status, 200, body)
                preview = json.loads(body)
                status, _, body = self.response('/api/export', {**args, 'kind':'confirmed',
                                                'preview_id':preview['preview_id']}, server=server)
                self.assertEqual(status, 200, body)
                manifest = self.base / (tag + '.json')
                manifest.write_bytes(body)
                if tag == 'v34':
                    slot_plan = server.pipeline.exports.prepare(state['session_id'], 'images', output_root=chosen)
                    slot_order = server.pipeline.exports.manifest(slot_plan)
                original = chosen.with_name(chosen.name + ' original')
                chosen.rename(original)
                chosen.mkdir()
                if tag == 'v34':
                    self.assertEqual(self.request('/api/slot-from-order', {'order':slot_order})[0], 400)
                    with self.assertRaisesRegex(ValueError, '输出目录已变化'):
                        server.pipeline.exports.from_manifest(slot_order, output_root=chosen)

                def run(command, *flags, expect=0):
                    script = Path(__file__).resolve().parents[1] / 'app' / 'scripts' / entry
                    result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(script), command, '--workspace',
                                             str(workspace), '--order', str(manifest), *map(str,flags)],
                                            capture_output=True, encoding='utf8')
                    self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
                    return json.loads(result.stdout)
                for flags in [(), ('--output-root', chosen)]:
                    result = run('run', *flags, expect=2)
                    self.assertIn('输出目录已变化', result['error'])
                    self.assertFalse(list(chosen.iterdir()))
                    self.assertEqual(source.read_bytes(), expected)
                legacy = json.loads(body)
                del legacy['output_root_id']
                manifest.write_text(json.dumps(legacy), encoding='utf8')
                self.assertEqual(Path(run('preview')['output_root']), chosen)
                manifest.write_bytes(body)
                destination = self.base / ('relocated ' + tag)
                destination.mkdir()
                result = run('run', '--output-root', destination)
                archive = Path(result['zip_files'][0])
                self.assertTrue(archive.is_relative_to(destination))
                with ZipFile(archive) as package:
                    self.assertEqual(package.read('B000000001.MAIN.png'), expected)
                self.assertFalse(list(chosen.iterdir()))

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
        from local_app_v32 import LocalServer as LegacyV32

        for server_type in (LegacyV3, LegacyV31, LegacyV32, LocalServer):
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
                        status, _, payload = self.response(f'/api/task/{task_id}', server=server)
                        self.assertEqual(status, 200)
                        self.assertEqual(json.loads(payload)['zip_unverified'], [0])
                        status, headers, body = self.response(f'/api/download/{task_id}/0', server=server)
                    self.assertEqual((status, body), (200, path.read_bytes()))
                    self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
                    snapshot.assert_not_called()
                finally:
                    server.shutdown()
                    worker.join(timeout=5)

    def test_legacy_zip_uses_original_approval_when_task_and_report_lack_zip_digests(self):
        from catalog_data import update_catalog
        from local_app_v3 import LocalServer as LegacyV3
        from local_app_v31 import LocalServer as LegacyV31
        from local_app_v32 import LocalServer as LegacyV32

        root = self.base / 'S100 legacy photos'
        root.mkdir()
        Image.new('RGB', (6, 4), 'red').save(root / 'Red.png')
        upstream = self.base / 'legacy-approved.tsv'
        upstream.write_text('seller-sku\tasin1\nS100-Red-S\tSYNTH00001\n', encoding='utf-8')
        workspace = self.base / 'legacy-approved'
        update_catalog(upstream, workspace)
        with LegacyV3(workspace) as source:
            draft = source.sessions.open_root(root)
            plan = source.pipeline.prepare(draft['session_id'], 'package')
            task = source.pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(task['status'], 'packaged', task)
        archive_path, = map(Path, task['zip_files'])
        source_zip = archive_path.read_bytes()
        with ZipFile(archive_path) as archive:
            member, = archive.namelist()
            member_size = len(archive.read(member))
        report_path = archive_path.parent / 'report.json'
        report = json.loads(report_path.read_text(encoding='utf-8'))
        for package in report['packages']:
            package.pop('bytes')
            package.pop('sha256')
        report_path.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
        historic = dict(task)
        historic.pop('packages')
        job_id = task['task_id']
        download = f'/api/download/{job_id}/0?version={archive_path.parent.name}'

        for server_type in (LegacyV3, LegacyV31, LegacyV32, LocalServer):
            with self.subTest(version=server_type.__module__), server_type(workspace) as server:
                archive_path.write_bytes(source_zip)
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    with patch.object(server.pipeline, 'task', return_value=historic):
                        status, _, body = self.response(f'/api/task/{job_id}', server=server)
                        self.assertEqual((status, json.loads(body)['zip_unverified']), (200, []))
                        status, _, body = self.response(download, server=server)
                        self.assertEqual((status, body), (200, source_zip))
                        with ZipFile(archive_path, 'w') as archive:
                            archive.writestr(member, b'x' * member_size)
                        status, headers, body = self.response(download, server=server)
                        self.assertIn(status, (400, 403), body)
                        self.assertNotIn('Content-Disposition', headers)
                        self.assertIn('ZIP', json.loads(body)['error'])
                finally:
                    server.shutdown()
                    worker.join(timeout=5)

    @unittest.skipUnless(os.name == 'nt', 'Windows delivery paths')
    def test_download_and_open_output_validate_local_delivery_before_inspecting_it(self):
        from local_app_v3 import LocalServer as LegacyV3
        from local_app_v31 import LocalServer as LegacyV31
        from path_identity import _drive_type

        paths = [Path(r'\\example.invalid\delivery'), Path(r'Z:\delivery')]
        probes = []

        def local_only(method):
            def check(path, *args, **kwargs):
                if any(path.is_relative_to(root) for root in paths):
                    probes.append(path)
                    raise OSError('destination inspected before locality validation')
                return method(path, *args, **kwargs)
            return check

        task_id = 'v3-' + 'f' * 24
        for server_type in (LegacyV3, LegacyV31, LocalServer):
            with self.subTest(version=server_type.__module__), server_type(self.base / server_type.__module__) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    with (patch.object(Path, 'resolve', local_only(Path.resolve)),
                          patch.object(Path, 'stat', local_only(Path.stat)),
                          patch('path_identity._drive_type',
                                side_effect=lambda drive: 4 if drive[:2].upper() == 'Z:' else _drive_type(drive)),
                          patch('os.startfile') as open_directory):
                        for folder in paths:
                            task = {'task_id': task_id, 'status': 'packaged', 'delivery_root': str(folder),
                                    'zip_output': str(folder), 'zip_files': [str(folder / 'images.zip')]}
                            with patch.object(server.pipeline, 'task', return_value=task):
                                for route, data in ((f'/api/download/{task_id}/0', None),
                                                    ('/api/open-output', {'job_id': task_id})):
                                    status, _, body = self.response(route, data, server=server)
                                    self.assertIn(status, (400, 403))
                                    self.assertIn('本地', json.loads(body)['error'])
                        open_directory.assert_not_called()
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
        self.assertEqual(probes, [])

    def test_legacy_desktop_checks_a_recorded_zip_before_downloading(self):
        from catalog_data import update_catalog
        from local_app_v3 import LocalServer as LegacyV3
        from local_app_v31 import LocalServer as LegacyV31

        source = self.base / 'S100 images'
        source.mkdir()
        Image.new('RGB', (9, 7), 'red').save(source / 'Red.png')
        report = self.base / 'legacy.tsv'
        report.write_text('seller-sku\tasin1\nS100-Red-S\tSYNTH00001\n', encoding='utf8')
        workspace = self.base / 'legacy-delivery'
        update_catalog(report, workspace)
        for Server in (LegacyV3, LegacyV31):
            with self.subTest(version=Server.__module__), Server(workspace) as server:
                if Server is LegacyV3:
                    state = server.sessions.open_root(source)
                    plan = server.pipeline.prepare(state['session_id'], 'package')
                    task = server.pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(task['status'], 'packaged', task)
                    path = Path(task['zip_files'][0])
                    original = path.read_bytes()
                    self.assertEqual(task['packages'][0]['bytes'], len(original))
                    endpoint = f"/api/download/{task['task_id']}/0"
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    status, headers, body = self.response(endpoint, server=server)
                    self.assertEqual((status, body), (200, original))
                    self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
                    # Keep the original filename and length so only the digest can detect the change.
                    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                    status, headers, body = self.response(endpoint, server=server)
                    self.assertIn(status, (400, 403))
                    self.assertIsNone(headers.get('Content-Disposition'))
                    self.assertIn('ZIP 已变化', json.loads(body)['error'])
                finally:
                    path.write_bytes(original)
                    server.shutdown()
                    worker.join(timeout=5)

    def test_current_desktop_downloads_a_completed_legacy_zip_without_a_digest(self):
        from local_app_v32 import LocalServer as ServerV32
        from local_app_v33 import LocalServer as ServerV33

        for Server in (ServerV32, ServerV33, LocalServer):
            with self.subTest(server=Server.__module__), Server(self.base / Server.__module__) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                worker.start()
                try:
                    task_id = 'v3-' + 'a' * 24
                    job = server.pipeline.task_path(task_id)
                    job.mkdir()
                    archive = job / 'legacy' / 'result.zip'
                    archive.parent.mkdir()
                    with ZipFile(archive, 'w') as zipped:
                        zipped.writestr('synthetic.txt', 'recorded historical ZIP')
                    record = job / 'task.json'
                    old_task = {'task_id': task_id, 'version': '3.0.0', 'status': 'packaged', 'stage': 'done',
                                'action': 'package', 'zip_files': [str(archive)]}
                    durable_json(record, old_task)
                    before = record.read_bytes(), archive.read_bytes()
                    endpoint = f'/api/download/{task_id}/0'
                    tracked = 'a' * 32
                    for query in ('', f'?version={job.name}', f'?request={tracked}'):
                        status, headers, output = self.response(endpoint + query, server=server)
                        self.assertEqual((status, output), (200, before[1]))
                        self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
                    self.assertEqual((record.read_bytes(), archive.read_bytes()), before)
                    status, _, body = self.response('/api/download-status/' + tracked, server=server)
                    self.assertEqual((status, json.loads(body)), (200, {'status': 'started'}))

                    durable_json(record, dict(old_task, ordinary_receipt_version=1))
                    self.assertEqual(self.response(endpoint, server=server)[0], 400)
                    foreign = self.base / 'other.zip'
                    foreign.write_bytes(before[1])
                    durable_json(record, dict(old_task, zip_files=[str(foreign)]))
                    self.assertEqual(self.response(endpoint, server=server)[0], 400)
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
