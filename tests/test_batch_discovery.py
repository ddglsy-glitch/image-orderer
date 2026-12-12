"""Synthetic stale-worker and retry discovery tests for the shared batch state."""
from contextlib import contextmanager, redirect_stdout
from http.client import HTTPConnection
from io import BytesIO, StringIO
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from archive_stage import ArchiveStage
from catalog_data import update_catalog
from image_zip import load_json, sha256
from launch_support import windows_process_state
from local_app_v34 import LocalServer
from pipeline_v3 import legacy_worker_active, transition
from preparation_v33 import Preparation
from rename_files import durable_json


class BatchDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-344-discovery-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
        self.workspace = base / 'workspace'
        self.folder = base / 'ME62 Photos'
        self.folder.mkdir()
        self.output = base / 'output'
        self.output.mkdir()
        self.original = self.folder / 'Red-1.png'
        self.image(self.original)
        self.digest = sha256(self.original)
        report = base / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME62-Red-M\tSYNTH00001\n', encoding='utf-8')
        update_catalog(report, self.workspace)
        initial = LocalServer(self.workspace)
        self.addCleanup(initial.server_close)
        self.sid = initial.sessions.open_root(self.folder)['session_id']
        self.initial = initial

    @staticmethod
    def image(path):
        Image.new('RGB', (3, 4), (72, 115, 214)).save(path)

    def output_plan(self):
        return self.initial.pipeline.exports.prepare(self.sid, 'package', output_root=self.output)

    def interrupt(self):
        pipeline = self.initial.pipeline
        plan = self.output_plan()
        with patch.object(pipeline.exports, '_execute', return_value=None):
            task = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed')
        pipeline._release(plan)
        return task['task_id']

    @contextmanager
    def restarted(self):
        server = LocalServer(self.workspace)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def request(self, server, endpoint, data=None, *, status=200):
        connection = HTTPConnection('127.0.0.1', server.server_port, timeout=8)
        try:
            connection.request('GET' if data is None else 'POST', endpoint,
                               body=None if data is None else json.dumps(data),
                               headers={'X-Glassbox-Token': server.token, 'Origin': server.origin,
                                        'Content-Type': 'application/json'})
            response = connection.getresponse()
            value = json.load(response)
            self.assertEqual(response.status, status, (endpoint, value))
            return value
        finally:
            connection.close()

    def test_natural_sort_ties_keep_the_same_slots_in_cli_and_desktop_previews(self):
        from source_scan import recursive_files
        from workflow_v34 import main

        source = self.folder.parent / 'ME62 leading zero'
        source.mkdir()
        short, padded = source / 'Red-1.jpg', source / 'Red-01.jpg'
        Image.new('RGB', (3, 4), 'red').save(short)
        Image.new('RGB', (3, 4), 'pink').save(padded)
        self.initial.sessions.set_output(self.output)
        expected = [('SYNTH00001.MAIN.jpg', padded.name, sha256(padded)),
                    ('SYNTH00001.PT01.jpg', short.name, sha256(short))]

        def scan(folder, extensions=None, **options):
            paths = recursive_files(folder, extensions, **options)
            if folder == source:
                return iter(sorted(paths, key=lambda path: path.name, reverse=reverse))
            return paths

        def cli(*args):
            stdout = StringIO()
            with patch.object(sys, 'argv', ['workflow_v34.py', '--workspace', str(self.workspace), *args]):
                with redirect_stdout(stdout):
                    self.assertEqual(main(), 0, stdout.getvalue())
            return json.loads(stdout.getvalue())

        def check_preview(plan, entries):
            actual = [(row['target'], Path(row['source']).name, row['sha256']) for row in plan['entries']]
            self.assertCountEqual(actual, entries)

        def check_zip(task, entries):
            self.assertEqual(task['status'], 'packaged', task)
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), [name for name, _, _ in entries])
                for name, _, digest in entries:
                    self.assertEqual(hashlib.sha256(archive.read(name)).hexdigest(), digest)

        slots = ['MAIN', 'PT01']
        with self.restarted() as server:
            for reverse in (True, False):
                with self.subTest(entry='CLI', reverse=reverse):
                    with patch('session_v3.recursive_files', side_effect=scan):
                        opened = cli('open', '--root', str(source))
                    args = ('--session', opened['session_id'], '--slot', 'MAIN', '--slot', 'PT01')
                    preview = cli('slot-preview', *args)
                    check_preview(preview, expected)
                    check_zip(cli('slot-run', '--preview-id', preview['preview_id']), expected)

                with self.subTest(entry='desktop', reverse=reverse):
                    order = [str(short), str(padded)] if reverse else [str(padded), str(short)]
                    picked = self.request(server, '/api/drop/preview', {'paths': order})
                    selected = self.request(server, '/api/drop/apply', {'preview_id': picked['preview_id']})['session']
                    params = {'session_id': selected['session_id'], 'revision': selected['revision'], 'slots': slots}
                    preview = self.request(server, '/api/slot-preview', params)
                    check_preview(preview, expected)
                    run = self.request(server, '/api/run', {'preview_id': preview['preview_id']})
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        if run['status'] not in {'queued', 'running'}:
                            # The task journal can settle before the worker releases the source.
                            with server.sessions.lock_root(source, required=False) as idle:
                                if idle:
                                    break
                        time.sleep(.02)
                        run = self.request(server, '/api/task/' + preview['job_id'])
                    else:
                        self.fail(f'Desktop export did not finish and release the source directory ({run})')
                    check_zip(run, expected)

            saved = server.sessions.update(selected['session_id'], {'revision': selected['revision'], 'layout': [
                {**row, 'position': 3 - row['position']} for row in selected['files']
            ]})
            reopened = self.request(server, '/api/session/' + selected['session_id'])
            self.assertEqual(reopened['revision'], saved['revision'])
            swapped = [(target, other[1], other[2]) for (target, _, _), other in zip(expected, reversed(expected))]
            preview = self.request(server, '/api/slot-preview',
                                   {'session_id': reopened['session_id'], 'revision': reopened['revision'], 'slots': slots})
            check_preview(preview, swapped)

    def test_resume_and_cli_find_interrupted_output_then_retry_exact_batch(self):
        pipeline = self.initial.pipeline
        success = pipeline.start(self.output_plan()['preview_id'], background=False)
        self.assertEqual(success['status'], 'packaged')
        failed_id = self.interrupt()
        addition = self.folder / 'Red-2.png'
        self.image(addition)

        with self.restarted() as server:
            plan = self.request(server, '/api/drop/preview', {'paths': [str(self.folder)]})
            resumed = self.request(server, '/api/drop/apply', {'preview_id': plan['preview_id'], 'choice': 'resume'})
            self.assertEqual(resumed['added_count'], 1)
            self.assertIsNone(resumed['session']['files'][-1]['position'])
            state = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(state['last_output_job'], success['task_id'])
            self.assertEqual(state['retry_job'], failed_id)
            self.assertIsNone(state['pending_job'])
            cli = subprocess.check_output(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'status',
                 '--workspace', str(self.workspace), '--session', self.sid],
                text=True, encoding='utf-8',
            )
            self.assertEqual(json.loads(cli)['session_batches'],
                             {'pending_job': None, 'retry_job': failed_id, 'undo_job': None, 'visible_job': failed_id})
            self.request(server, '/api/retry', {'job_id': failed_id})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                task = self.request(server, '/api/task/' + failed_id)
                if task['status'] not in {'queued', 'running'}:
                    break
                time.sleep(.02)
            self.assertEqual(task['status'], 'packaged', task.get('error'))
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
                self.assertEqual(archive.read(archive.namelist()[0]), self.original.read_bytes())
        self.assertEqual(sha256(self.original), self.digest)

    @unittest.skipUnless(os.name == 'nt', 'Windows transient directory rename errors')
    def test_interrupted_slot_retry_tolerates_transient_delivery_rename_failure(self):
        job_id = self.interrupt()
        pipeline = self.initial.pipeline
        task = pipeline.task(job_id)
        self.assertEqual(task['status'], 'package-failed')
        final = Path(task['delivery_root'])
        original_rename = Path.rename
        attempts = []

        def rename(path, target):
            if path.name == 'delivery' and target == final:
                attempts.append(path)
                if len(attempts) == 1:
                    raise PermissionError(13, 'synthetic temporary access denied', str(path), 5)
            return original_rename(path, target)

        with patch.object(Path, 'rename', rename):
            result = pipeline.retry_package(job_id, background=False)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result['status'], 'packaged', result.get('error'))
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.read('SYNTH00001.MAIN.png'), self.original.read_bytes())
        self.assertEqual(list(self.output.iterdir()), [final])

    @unittest.skipUnless(os.name == 'nt', 'Windows transient directory rename errors')
    def test_delivery_retry_preserves_a_competing_directory(self):
        pipeline = self.initial.pipeline
        plan = pipeline.exports.prepare(self.sid, 'images', output_root=self.output)
        final = Path(plan['delivery_root'])
        foreign = final / 'existing.txt'
        original_rename = Path.rename

        def rename(path, target):
            if path.name == 'delivery' and target == final:
                final.mkdir()
                foreign.write_text('preserve me', encoding='utf-8')
                raise PermissionError(13, 'synthetic sharing violation', str(path), 32)
            return original_rename(path, target)

        with patch.object(Path, 'rename', rename):
            result = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'package-failed')
        self.assertIn('不能覆盖', result['error'])
        self.assertEqual(foreign.read_text(encoding='utf-8'), 'preserve me')
        self.assertEqual(list(final.iterdir()), [foreign])

    def test_reconciling_older_failure_does_not_hide_newer_output(self):
        stale_id = self.interrupt()
        pipeline = self.initial.pipeline
        success = pipeline.start(self.output_plan()['preview_id'], background=False)
        self.assertEqual(success['status'], 'packaged')
        # Reading a stale batch can update its modification time after the newer output.
        failed_path = pipeline.task_path(stale_id) / 'task.json'
        os.utime(failed_path, (time.time(), time.time() + 2))
        with self.restarted() as server:
            for _ in range(2):
                state = self.request(server, '/api/session/' + self.sid)
                self.assertEqual(state['last_output_job'], success['task_id'])
                self.assertIsNone(state['retry_job'])
            self.assertEqual(load_json(failed_path)['status'], 'package-failed')

    def execute_earlier_preview_last(self):
        first = self.output_plan()
        second = self.output_plan()
        self.assertLess(first['created_at'], second['created_at'])
        pipeline = self.initial.pipeline
        success = pipeline.start(second['preview_id'], background=False)
        self.assertEqual(success['status'], 'packaged')
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('Synthetic write failure')):
            failure = pipeline.start(first['preview_id'], background=False)
        self.assertEqual(failure['status'], 'package-failed')
        return success, failure

    def test_later_execution_of_earlier_preview_is_the_retryable_batch(self):
        success, failure = self.execute_earlier_preview_last()
        self.assertLess(success['started_at'], failure['started_at'])
        with self.restarted() as server:
            state = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(state['last_output_job'], success['task_id'])
            self.assertEqual(state['retry_job'], failure['task_id'])

    def test_saved_confirmation_supplies_execution_time_for_legacy_slot_batches(self):
        success, failure = self.execute_earlier_preview_last()
        for task in (success, failure):
            del task['started_at']
            durable_json(self.initial.pipeline.task_path(task['task_id']) / 'task.json', task)
        with self.restarted() as server:
            state = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(state['retry_job'], failure['task_id'])

    def test_explicit_retry_records_a_new_attempt_time(self):
        earlier_plan = self.output_plan()
        pipeline = self.initial.pipeline
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('Synthetic write failure')):
            old_failure = pipeline.start(earlier_plan['preview_id'], background=False)
        newer = pipeline.start(self.output_plan()['preview_id'], background=False)
        self.assertEqual(newer['status'], 'packaged')
        self.assertIsNone(pipeline.session_batch_links(self.sid)['retry_job'])
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('Synthetic write failure on retry')):
            new_failure = pipeline.retry_package(old_failure['task_id'], background=False)
        self.assertEqual(new_failure['status'], 'package-failed')
        self.assertLess(newer['started_at'], new_failure['started_at'])
        self.assertEqual(pipeline.session_batch_links(self.sid)['retry_job'], old_failure['task_id'])

    def test_child_keeps_exact_photo_through_rename_second_archive_and_undo(self):
        child = self.folder / 'angles'
        other = self.folder / 'other'
        for directory in (child, other):
            directory.mkdir()
            self.image(directory / 'Red-2.png')
        source = child / 'Red-2.png'
        original_bytes = source.read_bytes()
        sessions = self.initial.sessions
        saved = sessions.open_root(child)
        sid = saved['session_id']
        sessions.update(sid, {'revision': saved['revision'], 'layout': [
            {**saved['files'][0], 'position': 5},
        ]})
        sessions.confirm_product(sid, 'ME62')

        def cli(*args):
            run = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                                  '--workspace', str(self.workspace), *map(str, args)],
                                 capture_output=True, text=True, encoding='utf-8', timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            return json.loads(run.stdout)

        def layout(state, position):
            draft_id = state['session_id']
            sessions.update(draft_id, {'revision': state['revision'], 'layout': [
                {**row, 'position': position(row)} for row in state['files']
            ]})
            return draft_id

        parent_sid = layout(sessions.open_root(self.folder),
                            lambda row: 1 if Path(row['source_path']) == self.original else None)
        first = cli('run', '--session', parent_sid, '--only-organize')
        archive, = map(Path, first['archive_roots'])
        relative = source.relative_to(self.folder)
        archived = archive / relative
        neighbor = archive / other.name / source.name
        neighbor_identity = neighbor.stat().st_ino, sha256(neighbor)
        with self.restarted() as server:
            read = lambda: self.request(server, '/api/session/' + sid)
            self.assertEqual(read()['files'][0]['source_path'], str(archived))
            archive_draft = cli('open', '--root', archive)
            archive_sid = archive_draft['session_id']
            row = next(row for row in archive_draft['files'] if row['source_path'] == str(archived))
            renamed = archived.with_name('Red final.png')
            preview = server.pipeline.prepare(archive_sid, 'organize', operation='rename-only',
                                              targets=[{'id': row['id'], 'name': renamed.name}])
            named = cli('run', '--preview-id', preview['preview_id'])
            self.assertEqual(named['status'], 'organized')
            self.assertEqual(read()['files'][0]['source_path'], str(renamed))

            layout(server.sessions.load(archive_sid),
                   lambda row: None if Path(row['source_path']) == renamed else 2)
            later = cli('run', '--session', archive_sid, '--only-organize')
            self.assertEqual(later['status'], 'organized')
            further_archive = next(Path(p) for p in later['archive_roots'] if Path(p).parent != archive.parent)
            further = further_archive / relative.with_name(renamed.name)
            self.assertEqual(further.read_bytes(), original_bytes)
            self.assertFalse(renamed.exists())
            self.assertFalse(archived.exists())
            rebound = read()
            self.assertEqual([(row['source_path'], row['position']) for row in rebound['files']], [(str(further), 5)])
            self.assertEqual(sessions.allowed(sessions.load(sid)), [child, further])
            self.assertEqual(rebound['archive_roots'], [])

            zipped = cli('slot-run', '--session', sid, '--color', 'Red', '--slot', 'PT04', '--output-root', self.output)
            self.assertEqual(zipped['status'], 'packaged')
            cli('undo', '--task', named['task_id'])
            restored = further_archive / relative
            self.assertFalse(further.exists())
            self.assertEqual(restored.read_bytes(), original_bytes)
            after = read()
            self.assertEqual([(row['source_path'], row['position']) for row in after['files']], [(str(restored), 5)])
            self.assertEqual(after['revision'], rebound['revision'] + 1)
            self.assertEqual(read(), after)
            self.assertEqual((neighbor.stat().st_ino, sha256(neighbor)), neighbor_identity)
            self.assertEqual(sessions.allowed(sessions.load(sid)), [child, restored])
            new_zip = cli('slot-run', '--session', sid, '--color', 'Red', '--slot', 'PT04', '--output-root', self.output)
            self.assertEqual(new_zip['status'], 'packaged')
            with ZipFile(zipped['zip_files'][0]) as result:
                self.assertEqual(result.namelist(), ['SYNTH00001.PT04.png'])
                self.assertEqual(result.read('SYNTH00001.PT04.png'), original_bytes)

            archive_draft = server.sessions.load(archive_sid)
            row = next(row for row in archive_draft['files'] if row['source_path'] == str(restored))
            renamed_here = restored.with_name('Red nested.png')
            preview = server.pipeline.prepare(archive_sid, 'organize', operation='rename-only',
                                              targets=[{'id': row['id'], 'name': renamed_here.name}])
            named_here = cli('run', '--preview-id', preview['preview_id'])
            self.assertEqual(named_here['status'], 'organized')
            self.assertEqual(read()['files'][0]['source_path'], str(renamed_here))
            cli('undo', '--task', named_here['task_id'])
            self.assertEqual(read()['files'][0]['source_path'], str(restored))

    def test_archive_draft_tracks_an_exact_rename_committed_by_a_child_draft(self):
        def cli(*args, expect=0):
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                 '--workspace', str(self.workspace), *map(str, args)],
                capture_output=True, text=True, encoding='utf-8', timeout=30,
            )
            self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
            return json.loads(result.stdout)

        child = self.folder / 'angles'
        child.mkdir()
        original = child / 'Red (2).png'
        Image.new('RGB', (4, 3), 'maroon').save(original)
        blue = self.folder / 'Blue-1.png'
        self.image(blue)
        child_open = cli('open', '--root', child)
        child_id = child_open['session_id']
        # The new nested source sorts ahead of the parent's existing MAIN.
        review = cli('open', '--root', self.folder, expect=2)['reorder_review']
        red = next(row for row in review['changes'] if row['slot'] == 'MAIN' and row['color'] == 'Red')
        self.assertEqual(red['after'], ['angles/Red (2).png'])
        parent = cli('open', '--root', self.folder, '--confirm-reorder', review['review_id'])
        parent_id = parent['session_id']
        self.initial.sessions.update(parent_id, {'revision': parent['revision'], 'layout': [
            {**row, 'color': 'Blue', 'position': 1} if row['source_path'] == str(blue)
            else {**row, 'color': 'Red', 'position': None} for row in parent['files']
        ]})
        parent_job = cli('run', '--session', parent_id, '--only-organize')
        self.assertEqual(parent_job['status'], 'organized')
        archive_root, = map(Path, parent_job['archive_roots'])
        archived = archive_root / original.relative_to(self.folder)
        unrelated = archive_root / self.original.name
        renamed = archived.with_name('Red-approved.png')
        data = archived.read_bytes()
        unrelated_digest = sha256(unrelated)
        original_id = archived.stat().st_ino
        archive_state = cli('open', '--root', archive_root)
        archive_id = archive_state['session_id']
        approved_row = next(row for row in archive_state['files'] if row['source_path'] == str(archived))

        with self.restarted() as server:
            child_state = self.request(server, '/api/session/' + child_id)
            row, = child_state['files']
            self.assertEqual(row['source_path'], str(archived))
            preview = server.pipeline.prepare(child_id, 'organize', operation='rename-only',
                                              targets=[{'id': row['id'], 'name': renamed.name}])
            self.assertEqual(preview['shared_rename_targets'], {row['id']: str(renamed)})
            self.assertNotIn(str(archive_root), preview['allowed_roots'])
            self.assertNotIn(str(unrelated), preview['allowed_roots'])
            completed = cli('run', '--preview-id', preview['preview_id'])
            self.assertEqual(completed['status'], 'organized')

            stored_path = server.sessions.file(archive_id)
            stale = stored_path.read_bytes()
            held = renamed.rename(self.folder.parent / 'known-held.png')
            renamed.write_bytes(data)
            self.assertNotEqual(renamed.stat().st_ino, original_id)
            refused = self.request(server, '/api/session/' + archive_id)
            row = next(row for row in refused['files'] if row['id'] == approved_row['id'])
            self.assertEqual(row['source_path'], str(archived))
            self.assertEqual(stored_path.read_bytes(), stale)
            replaced = renamed.rename(self.folder.parent / 'different-identity.png')
            held.rename(renamed)

            archived.write_bytes(data)
            old_occupant = archived.stat().st_ino
            self.assertNotEqual(old_occupant, original_id)
            reopened = self.request(server, '/api/session/' + archive_id)
            expected_files = [
                {**row, 'source_path': str(renamed)} if row['id'] == approved_row['id'] else row
                for row in archive_state['files']
            ]
            self.assertEqual(reopened['files'], expected_files)
            self.assertEqual(reopened['history'], archive_state['history'])
            self.assertEqual(reopened['revision'], archive_state['revision'] + 1)
            self.assertEqual(self.request(server, '/api/session/' + archive_id)['revision'], reopened['revision'])
            self.assertEqual(archived.stat().st_ino, old_occupant)
            archived.rename(self.folder.parent / 'old-name-occupant.png')

            cli('undo', '--task', completed['task_id'])
            restored = self.request(server, '/api/session/' + archive_id)
            self.assertEqual(restored['files'], archive_state['files'])
            self.assertEqual(restored['history'], archive_state['history'])
            self.assertEqual(archived.stat().st_ino, original_id)
            self.assertEqual(archived.read_bytes(), data)
            self.assertEqual(replaced.read_bytes(), data)
            self.assertEqual(sha256(unrelated), unrelated_digest)

    def test_home_drop_resumes_empty_child_with_verified_parent_archive(self):
        child = self.folder / 'angles'
        child.mkdir()
        source = child / 'Red-2.png'
        self.image(source)
        original_bytes = source.read_bytes()
        sessions = self.initial.sessions
        saved = sessions.open_root(child)
        sid = saved['session_id']
        sessions.update(sid, {'revision': saved['revision'], 'layout': [
            {**saved['files'][0], 'position': 5},
        ]})
        sessions.confirm_product(sid, 'ME62')
        parent = sessions.open_root(self.folder)
        sessions.update(parent['session_id'], {'revision': parent['revision'], 'layout': [
            {**row, 'position': None} if Path(row['source_path']) == source else row for row in parent['files']
        ]})

        def cli(*args):
            run = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                                  '--workspace', str(self.workspace), *map(str, args)],
                                 capture_output=True, text=True, encoding='utf-8', timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            return json.loads(run.stdout)

        finished = cli('run', '--session', parent['session_id'], '--only-organize')
        self.assertEqual(finished['status'], 'organized')
        archived = Path(finished['archive_roots'][0]) / child.name / source.name
        self.assertEqual(list(child.iterdir()), [])

        with self.restarted() as server:
            def preview(path):
                return self.request(server, '/api/drop/preview', {'paths': [str(path)]})

            def resume(plan, choice='resume', **kwargs):
                return self.request(server, '/api/drop/apply', {'preview_id': plan['preview_id'], 'choice': choice},
                                    **kwargs)

            plan = preview(child)
            self.assertEqual(plan['kind'], 'resume')
            self.assertEqual(plan['added_count'], 0)
            resumed = resume(plan)
            self.assertEqual(resumed['session']['session_id'], sid)
            self.assertEqual(resumed['added_count'], 0)
            self.assertEqual([(row['source_path'], row['position']) for row in resumed['session']['files']],
                             [(str(archived), 5)])
            state_file = sessions.file(sid)
            committed = state_file.read_bytes()
            self.assertEqual(resume(preview(child))['session']['revision'], resumed['session']['revision'])
            self.assertEqual(state_file.read_bytes(), committed)
            self.assertIn('没有可识别的图片', resume(plan, 'new', status=400)['error'])

            empty = self.folder.parent / 'unregistered'
            empty.mkdir()
            rejected = self.request(server, '/api/drop/preview', {'paths': [str(empty)]}, status=400)
            self.assertIn('没有可识别的图片', rejected['error'])
            rejected = self.request(server, '/api/drop/preview', {'paths': [str(child)], 'session_id': sid}, status=400)
            self.assertIn('没有可识别的图片', rejected['error'])

            replaced = child.rename(child.with_name('parked angles'))
            child.mkdir()
            self.assertIn('目录', resume(plan, status=400)['error'])
            self.assertIn('目录', resume(preview(child), status=400)['error'])
            child.rmdir()
            replaced.rename(child)

            legacy = load_json(state_file)
            legacy.pop('root_file_id')
            durable_json(state_file, legacy)
            self.assertEqual(resume(preview(child))['session']['files'][0]['source_path'], str(archived))
            original = archived.rename(archived.with_suffix('.held'))
            archived.write_bytes(original_bytes)
            self.assertIn('图片缺失或已改动', resume(preview(child), status=400)['error'])
            archived.unlink()
            original.rename(archived)

        zipped = cli('slot-run', '--session', sid, '--color', 'Red', '--slot', 'PT04', '--output-root', self.output)
        self.assertEqual(zipped['status'], 'packaged', zipped)
        with ZipFile(zipped['zip_files'][0]) as result:
            self.assertEqual(result.namelist(), ['SYNTH00001.PT04.png'])
            self.assertEqual(result.read('SYNTH00001.PT04.png'), original_bytes)

    def test_ordinary_failed_output_is_hidden_after_renaming_an_input(self):
        pipeline = self.initial.pipeline
        output = pipeline.prepare(self.sid, 'package', output_root=self.output)
        with patch('archive_stage.write_batch', side_effect=OSError('Synthetic write failure')):
            failed = pipeline.start(output['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertEqual(pipeline.session_batch_links(self.sid)['retry_job'], failed['task_id'])

        renamed = self.original.with_name('custom.png')
        state = self.initial.sessions.load(self.sid)
        layout = pipeline.prepare(self.sid, 'organize', operation='rename-only',
                                  targets=[{'id': state['files'][0]['id'], 'name': renamed.name}])
        organized = pipeline.start(layout['preview_id'], background=False)
        self.assertEqual(organized['status'], 'organized')
        self.assertFalse(self.original.exists())
        self.assertEqual(sha256(renamed), self.digest)
        self.assertIsNone(pipeline.session_batch_links(self.sid)['retry_job'])
        with self.assertRaisesRegex(ValueError, '请重新预览'):
            pipeline.retry_package(failed['task_id'], background=False)
        pipeline.undo(organized['task_id'])
        self.assertEqual(sha256(self.original), self.digest)
        self.assertEqual(pipeline.session_batch_links(self.sid)['retry_job'], failed['task_id'])

    def test_legacy_archive_only_batch_offers_full_undo_in_the_current_draft(self):
        extra = self.folder / 'Red-99.png'
        Image.new('RGB', (3, 4), 'pink').save(extra)
        extra_bytes = extra.read_bytes()
        state = self.initial.sessions.open_root(self.folder)
        sid = state['session_id']
        self.initial.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(extra) else row for row in state['files']
        ]})

        def cli(program, *args):
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / program),
                 '--workspace', str(self.workspace), *map(str, args)],
                capture_output=True, text=True, encoding='utf-8', timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        legacy = cli('workflow.py', 'run', '--session', sid, '--only-organize')
        self.assertEqual((legacy['version'], legacy['status']), ('3.0.0', 'organized'))
        legacy_id = legacy['task_id']
        entry, = load_json(Path(legacy['record']))['entries']
        archived = Path(entry['new'])
        self.assertEqual(archived.name, extra.name)
        self.assertNotEqual(archived.parent, extra.parent)
        self.assertEqual(archived.read_bytes(), extra_bytes)
        self.assertFalse(extra.exists())
        links = cli('workflow_v34.py', 'status', '--session', sid)['session_batches']
        self.assertEqual((links.get('undo_job'), links.get('undo_kind')), (legacy_id, 'organize'))

        with self.restarted() as server:
            draft = self.request(server, '/api/session/' + sid)
            self.assertEqual((draft.get('undo_job'), draft.get('undo_kind')), (legacy_id, 'organize'))
            extra.write_bytes(extra_bytes)
            occupied = self.request(server, '/api/session/' + sid)
            self.assertIsNone(occupied['undo_job'])
            self.assertNotIn('undo_kind', occupied)
            extra.unlink()

            saved = self.request(server, '/api/save', {
                'session_id': sid, 'revision': draft['revision'], 'layout': draft['files'],
                'include_retry_job': True,
            })
            self.assertEqual((saved.get('undo_job'), saved.get('undo_kind')), (legacy_id, 'organize'))
            self.assertNotIn('undo_kind', load_json(server.sessions.file(sid)))
            self.request(server, '/api/undo', {'job_id': legacy_id})
            restored = self.request(server, '/api/session/' + sid)
            self.assertIsNone(restored['undo_job'])
            self.assertNotIn('undo_kind', restored)
            self.assertEqual(extra.read_bytes(), extra_bytes)
            self.assertEqual(sha256(self.original), self.digest)
            self.assertFalse(archived.exists())

            modern = cli('workflow_v34.py', 'run', '--session', sid, '--only-organize')
            self.assertEqual(modern['status'], 'organized')
            modern_entry, = load_json(Path(modern['record']))['entries']
            modern_archive = Path(modern_entry['new'])
            self.assertEqual(modern_archive.name, extra.name)
            self.assertFalse(extra.exists())
            self.assertEqual(modern_archive.read_bytes(), extra_bytes)
            current = self.request(server, '/api/session/' + sid)
            self.assertIsNone(current['undo_job'])
            self.assertNotIn('undo_kind', current)

    def test_later_archive_only_zip_leaves_prior_naming_undo(self):
        raw = self.original.rename(self.original.with_name('Red (1).png'))
        blue = self.folder / 'Blue-1.png'
        self.image(blue)
        report = self.folder.parent / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME62-Red-M\tSYNTH00001\nME62-Blue-M\tSYNTH00002\n',
                          encoding='utf-8')
        update_catalog(report, self.workspace)
        with self.restarted() as server:
            sessions, pipeline = server.sessions, server.pipeline
            sid = sessions.open_root(self.folder)['session_id']
            first = pipeline.start(pipeline.prepare(sid, 'organize')['preview_id'], background=False)
            self.assertEqual(first['status'], 'organized')
            state = sessions.load(sid)
            sessions.update(sid, {'revision': state['revision'], 'layout': [
                {**row, 'position': None} if row['color'] == 'Red' else row for row in state['files']
            ]})
            packaged = pipeline.start(pipeline.prepare(sid, 'package', output_root=self.output)['preview_id'],
                                      background=False)
            self.assertEqual(packaged['status'], 'packaged', packaged)
            entry, = load_json(Path(packaged['record']))['entries']
            archived = Path(entry['new'])
            self.assertEqual(archived.name, Path(entry['old']).name)
            self.assertNotEqual(archived.parent, Path(entry['old']).parent)
            self.assertEqual(sha256(archived), self.digest)
            first_id, last_id = first['task_id'], packaged['task_id']
            draft = self.request(server, '/api/session/' + sid)
            self.assertEqual((draft['visible_job'], draft['undo_job']), (last_id, first_id))

            record = Path(packaged['record'])
            before_record = record.read_bytes()
            def interrupt_undo(record, path, direction):
                return transition(record, path, direction, fault_after=1)

            with patch('pipeline_v31.transition', side_effect=interrupt_undo):
                failed = self.request(server, '/api/undo', {'job_id': first_id}, status=400)
            self.assertIn('命名撤销未完成', failed['error'])
            interrupted = self.request(server, '/api/session/' + sid)
            self.assertEqual(interrupted['history'], [first_id, last_id])
            self.assertEqual(interrupted['pending_job'], first_id)
            self.assertIsNone(interrupted['undo_job'])
            self.request(server, '/api/undo', {'job_id': first_id})
            restored = self.request(server, '/api/session/' + sid)
            self.assertEqual(restored['history'], [last_id])
            self.assertEqual(restored['visible_job'], last_id)
            self.assertIsNone(restored['undo_job'])
            self.assertEqual(record.read_bytes(), before_record)
            self.assertEqual(sha256(archived.with_name(raw.name)), self.digest)
            self.assertFalse(raw.exists())
            self.assertEqual([(row['color'], row['position']) for row in restored['files']],
                             [('Blue', 1), ('Red', None)])
            with ZipFile(packaged['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['SYNTH00002.MAIN.png'])
                self.assertEqual(archive.read('SYNTH00002.MAIN.png'), blue.read_bytes())

    def test_later_ordinary_zip_without_moves_leaves_prior_naming_undo(self):
        raw = self.original.rename(self.original.with_name('Red (1).png'))
        state = self.initial.sessions.open_root(self.folder)
        sid = state['session_id']

        def cli(*args):
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                 '--workspace', str(self.workspace), *map(str, args)],
                capture_output=True, text=True, encoding='utf-8', timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        named = cli('run', '--session', sid, '--only-organize')
        self.assertEqual(named['status'], 'organized')
        self.assertFalse(raw.exists())
        named_id = named['task_id']
        packaged = cli('run', '--session', sid, '--output-root', self.output)
        self.assertEqual(packaged['status'], 'packaged', packaged)
        self.assertEqual(load_json(Path(packaged['record']))['entries'], [])
        packaged_id = packaged['task_id']
        self.assertEqual(cli('status', '--session', sid)['session_batches']['undo_job'], named_id)

        with self.restarted() as server:
            draft = self.request(server, '/api/session/' + sid)
            self.assertEqual(draft['history'], [named_id, packaged_id])
            self.assertEqual(draft['last_job'], packaged_id)
            self.assertEqual(draft['visible_job'], packaged_id)
            self.assertEqual(draft['undo_job'], named_id)
            self.request(server, '/api/undo', {'job_id': named_id})
            restored = self.request(server, '/api/session/' + sid)
            self.assertEqual(restored['history'], [packaged_id])
            self.assertEqual(restored['last_job'], packaged_id)
            self.assertEqual(restored['visible_job'], packaged_id)
            self.assertIsNone(restored['undo_job'])
            self.assertEqual(sha256(raw), self.digest)
            self.assertFalse(self.original.exists())
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=8)
            try:
                connection.request('GET', f'/api/download/{packaged_id}/0',
                    headers={'X-Glassbox-Token': server.token, 'Origin': server.origin})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                with ZipFile(BytesIO(response.read())) as archive:
                    self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
                    self.assertEqual(archive.read('SYNTH00001.MAIN.png'), raw.read_bytes())
            finally:
                connection.close()

    def test_later_slot_zip_stays_downloadable_after_undoing_earlier_naming(self):
        with self.restarted() as server:
            row, = server.sessions.load(self.sid)['files']
            named = server.pipeline.prepare(self.sid, 'organize', operation='rename-only',
                targets=[{'id': row['id'], 'name': 'approved.png'}])
            named_task = server.pipeline.start(named['preview_id'], background=False)
            self.assertEqual(named_task['status'], 'organized')
            named_id = named_task['task_id']
            planned_zip = server.pipeline.exports.prepare(self.sid, 'package', output_root=self.output)
            zipped = server.pipeline.start(planned_zip['preview_id'], background=False)
            self.assertEqual(zipped['status'], 'packaged', zipped.get('error'))
            state = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(state['visible_job'], zipped['task_id'])
            self.assertEqual(state['undo_job'], named_id)
            self.assertFalse(self.original.exists())

            server.sessions.busy.add(self.sid)
            try:
                self.assertIsNone(self.request(server, '/api/session/' + self.sid)['undo_job'])
            finally:
                server.sessions.busy.remove(self.sid)

            # An unrelated file in the old name blocks a new naming undo.
            self.image(self.original)
            self.assertIsNone(self.request(server, '/api/session/' + self.sid)['undo_job'])
            self.original.unlink()

            self.request(server, '/api/undo', {'job_id': named_id})
            self.assertEqual(sha256(self.original), self.digest)
            state = self.request(server, '/api/session/' + self.sid)
            self.assertIsNone(state['undo_job'])
            self.assertEqual(state['visible_job'], zipped['task_id'])
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=8)
            try:
                connection.request('GET', f"/api/download/{zipped['task_id']}/0",
                    headers={'X-Glassbox-Token': server.token, 'Origin': server.origin})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                with ZipFile(BytesIO(response.read())) as archive:
                    self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
                    self.assertEqual(archive.read(archive.namelist()[0]), self.original.read_bytes())
            finally:
                connection.close()

    def test_reviewed_zip_failure_exposes_same_batch_naming_undo(self):
        with self.restarted() as server:
            row, = server.sessions.load(self.sid)['files']
            raw = self.original.with_name('Red (1).png')
            self.original.rename(raw)
            # Start a fresh draft for the real ordinary organizer.
            session = server.sessions.open_root(self.folder)
            plan = server.pipeline.prepare(session['session_id'], 'images', output_root=self.output)
            images = server.pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(images['status'], 'images-ready', images.get('error'))
            self.assertFalse(raw.exists())
            job_id = images['task_id']
            reviewed = self.request(server, '/api/output/preview', {'job_id': job_id})
            with patch.object(ArchiveStage, 'build', side_effect=OSError('Synthetic ZIP unavailable')):
                failed = server.pipeline.pack_output(reviewed['preview_id'], background=False)
            self.assertEqual(failed['status'], 'review-pack-failed')
            self.assertEqual(self.request(server, '/api/session/' + session['session_id'])['undo_job'], job_id)
            self.request(server, '/api/undo', {'job_id': job_id})
            self.assertEqual(sha256(raw), row['sha256'])
            self.assertTrue(Path(images['images_dir']).is_dir())

    def recover_legacy_worker(self, mode, token, boundary, job_id, *, before=False):
        worker = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token, boundary, ready, mode, point = sys.argv[1:]
sys.path.insert(0, scripts)
import pipeline_v3
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions

move = pipeline_v3.move_picture_verified if mode == 'ordinary' else Path.rename
def pause_at_move(source, target, *identity):
    if Path(target) != Path(boundary) and (source != Path(boundary) or Path(target).suffix != '.tmp'):
        return move(source, target, *identity)
    if point == 'after':
        move(source, target, *identity)
    Path(ready).touch()
    sys.stdin.readline()
    os._exit(73)

sessions = Sessions(workspace)
pipeline = Pipeline(sessions)
object_to_patch, method = (pipeline_v3, 'move_picture_verified') if mode == 'ordinary' else (Path, 'rename')
with patch.object(object_to_patch, method, pause_at_move):
    if mode == 'preparation':
        Preparation(sessions, pipeline).start(token, background=False)
    elif mode == 'reviewed':
        pipeline.pack_output(token, background=False)
    else:
        pipeline.start(token, background=False)
raise AssertionError('the worker did not reach the rename boundary')
"""
        pipeline = self.initial.pipeline
        if mode == 'preparation':
            preparation = Preparation(self.initial.sessions, pipeline)
            journal = preparation.task_dir(job_id) / 'task.json'
            inspect = preparation.task
        else:
            journal = pipeline.task_path(job_id) / 'task.json'
            inspect = pipeline.task
        ready = self.workspace.parent / ('ready-' + token)
        with subprocess.Popen(
            [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), str(self.workspace),
             token, str(boundary), str(ready), mode, 'before' if before else 'after'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        ) as child:
            try:
                deadline = time.monotonic() + 8
                while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                task = load_json(journal)
                self.assertEqual(task['status'], 'running')
                self.assertIs(windows_process_state(task['worker_pid'])[0], False)
                self.assertTrue(task.pop(mode + '_worker_claim'))
                durable_json(journal, task)
                # The old schema used only the PID. Its actual worker
                # predates the latest journal and remains active.
                self.assertEqual(inspect(job_id), task)
            finally:
                stdout, stderr = child.communicate(input='\n', timeout=10)
            self.assertEqual(child.returncode, 73, stdout + stderr)
        with subprocess.Popen([sys.executable, '-B', '-c', 'import sys; sys.stdin.readline()'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding='utf-8') as unrelated:
            try:
                self.assertIs(windows_process_state(unrelated.pid)[0], False)
                finished_ns = journal.stat().st_mtime_ns - 5_000_000_000
                task['worker_pid'] = unrelated.pid
                durable_json(journal, task)
                os.utime(journal, ns=(finished_ns, finished_ns))
                with patch('pipeline_v3.windows_process_state', return_value=(None, None)):
                    self.assertEqual(inspect(job_id), task)
                with patch('ctypes.windll.kernel32.GetDriveTypeW', return_value=4):
                    self.assertEqual(inspect(job_id), task)
                with patch('pipeline_v3.time.time_ns', return_value=finished_ns):
                    self.assertEqual(inspect(job_id), task)
                self.assertTrue(legacy_worker_active(journal, dict(task, status='queued')))
                recovered = inspect(job_id)
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.communicate(input='\n', timeout=10)
        return recovered

    @unittest.skipUnless(os.name == 'nt', 'requires Windows process creation times')
    def test_unrelated_reused_pid_cannot_hide_interrupted_ordinary_or_slot_batches(self):
        raw = self.original.rename(self.original.with_name('Red (1).png'))
        pipeline = self.initial.pipeline
        sessions = self.initial.sessions
        sid = sessions.open_root(self.folder)['session_id']
        for kind in ('ordinary', 'slot'):
            with self.subTest(kind=kind):
                if kind == 'ordinary':
                    plan = pipeline.prepare(sid, 'organize')
                    boundary = raw
                else:
                    plan = pipeline.exports.prepare(sid, 'package', output_root=self.output)
                    boundary = Path(plan['delivery_root'])
                job_id = plan['job_id']
                recovered = self.recover_legacy_worker(kind, plan['preview_id'], boundary, job_id)
                if kind == 'ordinary':
                    self.assertEqual((recovered['status'], recovered['recovery_status']),
                                     ('organize-failed', 'needs-recovery'))
                    pipeline.undo(job_id)
                    self.assertEqual(sha256(raw), self.digest)
                else:
                    self.assertEqual(recovered['status'], 'packaged')
                    self.assertTrue(recovered['recovered_slot_publication'])
                    with ZipFile(recovered['zip_files'][0]) as archive:
                        self.assertEqual(archive.read('SYNTH00001.MAIN.png'), raw.read_bytes())

    @unittest.skipUnless(os.name == 'nt', 'requires Windows process creation times')
    def test_unrelated_reused_pid_releases_reviewed_zip_for_recovery_or_new_review(self):
        pipeline = self.initial.pipeline
        for before in (False, True):
            with self.subTest(before_publication=before):
                plan = pipeline.exports.prepare(self.sid, 'images', output_root=self.output)
                images = pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(images['status'], 'images-ready')
                job_id = images['task_id']
                preview = pipeline.preview_output(job_id)
                boundary = pipeline._reviewed_destination(images, preview['preview_id'])
                recovered = self.recover_legacy_worker('reviewed', preview['preview_id'], boundary, job_id, before=before)
                if before:
                    self.assertEqual(recovered['status'], 'review-pack-failed')
                    self.assertIn('重新检查本批图片', recovered['error'])
                    self.assertFalse(boundary.exists())
                    preview = pipeline.preview_output(job_id)
                    recovered = pipeline.pack_output(preview['preview_id'], background=False)
                self.assertEqual(recovered['status'], 'packaged')
                with ZipFile(recovered['zip_files'][0]) as archive:
                    self.assertEqual(archive.read('SYNTH00001.MAIN.png'), self.original.read_bytes())

    @unittest.skipUnless(os.name == 'nt', 'requires Windows process creation times')
    def test_unrelated_reused_pid_does_not_hide_a_published_merge(self):
        source = self.workspace.parent / 'supplement'
        source.mkdir()
        other = source / 'Red-2.png'
        self.image(other)
        preparation = Preparation(self.initial.sessions, self.initial.pipeline)
        plan = preparation.prepare('merge', sources=[self.folder, source], output_root=self.output)
        boundary = Path(plan['destination'])
        recovered = self.recover_legacy_worker('preparation', plan['preview_id'], boundary, plan['task_id'])
        self.assertEqual((recovered['status'], recovered['image_count']), ('merge-ready', 2))
        self.assertEqual({path.name for path in boundary.iterdir()}, {self.original.name, other.name})
        self.assertEqual(self.initial.sessions.load(recovered['session_id'])['root'], str(boundary))

    def test_late_ordinary_status_read_cannot_overwrite_completed_retry(self):
        pipeline = self.initial.pipeline
        output = pipeline.prepare(self.sid, 'package', output_root=self.output)
        with patch('archive_stage.write_batch', side_effect=OSError('Synthetic write failure')):
            task = pipeline.start(output['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed')
        job_id = task['task_id']
        task_path = pipeline.task_path(job_id) / 'task.json'
        task.update(status='running', worker_pid=0)
        durable_json(task_path, task)
        original_completion = pipeline._read_ordinary_completion
        restarted = False

        def read_completion_after_retry(job, observed):
            nonlocal restarted
            if not restarted:
                restarted = True
                self.assertEqual(pipeline.retry_package(job_id, background=False)['status'], 'packaged')
            return original_completion(job, observed)

        with patch.object(pipeline, '_read_ordinary_completion', side_effect=read_completion_after_retry):
            self.assertEqual(pipeline.task(job_id)['status'], 'packaged')
        self.assertTrue(restarted)
        self.assertEqual(load_json(task_path)['status'], 'packaged')

    def test_late_slot_status_read_cannot_overwrite_completed_retry(self):
        pipeline = self.initial.pipeline
        job_id = self.interrupt()
        journal = pipeline.task_path(job_id) / 'task.json'
        legacy = load_json(journal)
        legacy.pop('slot_worker_claim')
        legacy.update(status='running', worker_pid=0)
        durable_json(journal, legacy)
        restarted = False

        def worker_after_retry(path, task):
            nonlocal restarted
            if not restarted:
                restarted = True
                self.assertEqual(pipeline.retry_package(job_id, background=False)['status'], 'packaged')
            return legacy_worker_active(path, task)

        with patch('pipeline_v33.legacy_worker_active', side_effect=worker_after_retry):
            self.assertEqual(pipeline.task(job_id)['status'], 'packaged')
        self.assertEqual(load_json(journal)['status'], 'packaged')

    def test_repeated_autosaves_notice_changed_journals_without_rereading_unrelated_snapshots(self):
        journals = {}
        for i in range(12):
            job_id = 'v3-' + f'{i:024x}'
            journal = self.initial.pipeline.tasks / job_id / 'task.json'
            journal.parent.mkdir()
            job = {'task_id': job_id, 'session_id': 'b' * 32, 'status': 'packaged',
                   'export_snapshot': {'files': ['synthetic-photo'] * 1000}}
            durable_json(journal, job)
            journals[journal] = job

        reads = []
        read = Path.read_text

        def count_reads(path, *args, **kwargs):
            if path in journals:
                reads.append(path)
            return read(path, *args, **kwargs)

        with self.restarted() as server, patch.object(Path, 'read_text', count_reads):
            state = server.sessions.load(self.sid)

            def save(position, status=200):
                return self.request(server, '/api/save', {
                    'session_id': self.sid, 'revision': state['revision'], 'include_retry_job': True,
                    'layout': [{**row, 'position': position} for row in state['files']],
                }, status=status)

            state = save(2)
            self.assertCountEqual(reads, journals.keys())
            reads.clear()
            state = save(3)
            self.assertEqual(reads, [])
            changed = next(iter(journals))
            durable_json(changed, {**journals[changed], 'session_id': self.sid, 'undo_recovery_pending': True})
            self.assertIn('撤销', save(4, status=400)['error'])
            self.assertEqual(reads, [changed])
            self.assertEqual(server.sessions.load(self.sid)['revision'], state['revision'])
            durable_json(changed, journals[changed])
            reads.clear()
            self.assertGreater(save(4)['revision'], state['revision'])
            self.assertEqual(reads, [changed])

    @unittest.skipUnless(os.name == 'nt', 'Windows read sharing')
    def test_autosave_still_blocks_an_unreadable_owned_journal_after_caching(self):
        from session_v34 import Sessions

        plan = self.initial.pipeline.prepare(self.sid, 'organize')
        task = self.initial.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized')
        journal = self.initial.pipeline.task_path(task['task_id']) / 'task.json'
        other_root = self.folder.with_name('other photos')
        other_root.mkdir()
        self.image(other_root / 'Red-1.png')
        other = self.initial.sessions.open_root(other_root)
        locker = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import picture_move as move
handle = move._open_file(move._extended_path(Path(sys.argv[2])), move.GENERIC_READ, 0, None, move.OPEN_EXISTING, 0, None)
if handle == move.INVALID_HANDLE_VALUE:
    raise move.ctypes.WinError(move.ctypes.get_last_error())
print('ready', flush=True)
sys.stdin.readline()
move._close(handle)
"""
        with self.restarted() as server:
            def save(state, position, expected=200):
                return self.request(server, '/api/save', {'session_id': state['session_id'], 'revision': state['revision'],
                    'layout': [dict(state['files'][0], position=position)], 'include_retry_job': True}, status=expected)

            cached = save(server.sessions.load(self.sid), 2)
            with subprocess.Popen([sys.executable, '-B', '-c', locker, str(SCRIPTS), str(journal)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as reader:
                try:
                    self.assertEqual(reader.stdout.readline().strip(), 'ready')
                    self.assertTrue(Sessions(self.workspace).has_unfinished_batch(self.sid, undo_only=True))
                    self.assertTrue(server.sessions.has_unfinished_batch(self.sid, undo_only=True))
                    self.assertIn('撤销', save(cached, 3, expected=400)['error'])
                    self.assertEqual(server.sessions.load(self.sid)['revision'], cached['revision'])
                    self.assertEqual(save(other, 4)['files'][0]['position'], 4)
                finally:
                    reader.communicate('\n', timeout=10)
            self.assertEqual(save(cached, 3)['files'][0]['position'], 3)

    def test_saving_layout_succeeds_if_batch_links_are_unreadable(self):
        with self.restarted() as server:
            state = server.sessions.load(self.sid)
            layout = [{**row, 'position':3} for row in state['files']]
            with patch.object(server.pipeline, 'session_batch_links', side_effect=OSError('synthetic read error')):
                saved = self.request(server, '/api/save', {
                    'session_id':self.sid, 'revision':state['revision'], 'layout':layout,
                    'include_retry_job':True,
                })
            self.assertGreater(saved['revision'], state['revision'])
            self.assertNotIn('retry_job', saved)
            self.assertTrue(saved['retry_status_unavailable'])
            self.assertEqual(server.sessions.load(self.sid)['files'][0]['position'], 3)

    def test_draft_remains_readable_when_retry_plan_is_locked(self):
        failed_id = self.interrupt()
        retry_plan = self.initial.pipeline.task_path(failed_id) / 'plan-v33.json'

        def read(path):
            if Path(path) == retry_plan:
                raise PermissionError('synthetic sharing violation on retry plan')
            return load_json(path)

        with self.restarted() as server:
            with patch('pipeline_v34.load_json', side_effect=read):
                state = self.request(server, '/api/session/' + self.sid)
                self.assertEqual(state['visible_job'], failed_id)
                self.assertIsNone(state['pending_job'])
                self.assertIsNone(state['retry_job'])
                self.assertTrue(state['retry_status_unavailable'])
                self.assertEqual(state['files'][0]['sha256'], self.digest)
                saved = self.request(server, '/api/save', {
                    'session_id':self.sid, 'revision':state['revision'], 'layout':state['files'],
                    'include_retry_job':True,
                })
                self.assertTrue(saved['retry_status_unavailable'])
                self.assertNotIn('retry_job', saved)
            recovered = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(recovered['retry_job'], failed_id)
            self.assertNotIn('retry_status_unavailable', recovered)

    def test_recent_lists_readable_drafts_alongside_an_unreadable_draft_warning(self):
        broken_id = 'a' * 32 if self.sid != 'a' * 32 else 'b' * 32
        broken = self.initial.sessions.file(broken_id)
        broken.parent.mkdir()
        broken.write_text('{incomplete synthetic draft', encoding='utf-8')
        with self.restarted() as server:
            detailed = self.request(server, '/api/recent?details=1')
            self.assertEqual(detailed['warnings'], [broken_id])
            self.assertEqual([row['session_id'] for row in detailed['drafts']], [self.sid])
            self.assertEqual(self.request(server, '/api/recent'), detailed['drafts'])
            state = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(state['session_id'], self.sid)
            self.assertIn(broken_id, state['product_warning'])
            result = self.request(server, '/api/drop/preview', {'paths': [str(self.folder)]})
            self.assertEqual(result['recent']['session_id'], self.sid)

    def test_an_unreadable_unrelated_journal_does_not_hide_a_draft_or_its_batch(self):
        pipeline = self.initial.pipeline
        success = pipeline.start(self.output_plan()['preview_id'], background=False)
        other = self.folder.parent / 'Another draft'
        other.mkdir()
        self.image(other / 'Red-1.png')
        other_id = self.initial.sessions.open_root(other)['session_id']
        job_id = 'v3-' + 'a' * 24
        journal = pipeline.task_path(job_id) / 'task.json'
        journal.parent.mkdir()
        journal.write_text('{incomplete synthetic task', encoding='utf-8')
        draft = self.initial.sessions.file(self.sid)
        durable_json(draft, {**load_json(draft), 'active_color': 'RED'})

        with self.restarted() as server:
            state = self.request(server, '/api/session/' + self.sid)
            self.assertEqual(state['visible_job'], success['task_id'])
            self.assertEqual(state['files'][0]['sha256'], self.digest)
            self.assertEqual(state['batch_status_warnings'], [job_id])
            self.assertEqual(state['active_color'], 'Red')
            drop = self.request(server, '/api/drop/preview', {'paths': [str(self.folder)]})
            resumed = self.request(server, '/api/drop/apply', {'preview_id': drop['preview_id'], 'choice': 'resume'})
            self.assertEqual(resumed['session']['session_id'], self.sid)
            durable_json(journal, {'task_id': job_id, 'session_id': other_id, 'status': 'undone'})
            state = self.request(server, '/api/session/' + self.sid)
            self.assertNotIn('batch_status_warnings', state)

    def test_exit_waits_for_reviewed_zip(self):
        with self.restarted() as server:
            pipeline = server.pipeline
            plan = pipeline.exports.prepare(self.sid, 'images', output_root=self.output)
            images = pipeline.start(plan['preview_id'], background=False)
            preview = self.request(server, '/api/output/preview', {'job_id': images['task_id']})
            entered, finish = threading.Event(), threading.Event()
            build = ArchiveStage.build

            def wait_to_build(stage):
                entered.set()
                if not finish.wait(8):
                    raise TimeoutError('synthetic test did not release ZIP builder')
                return build(stage)

            with patch.object(ArchiveStage, 'build', wait_to_build):
                try:
                    self.request(server, '/api/output/package', {'preview_id': preview['preview_id']})
                    self.assertTrue(entered.wait(5))
                    blocked = self.request(server, '/api/exit', {}, status=400)
                    self.assertIn('任务正在运行', blocked['error'])
                    self.assertFalse(server.stopping)
                finally:
                    finish.set()
                deadline = time.monotonic() + 8
                while pipeline.reviewed_pack_jobs and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertFalse(pipeline.reviewed_pack_jobs)
            self.assertEqual(pipeline.task(images['task_id'])['status'], 'packaged')
            self.assertEqual(self.request(server, '/api/exit', {})['status'], 'stopping')

    def test_file_recovery_takes_priority_over_an_output_retry(self):
        failed_id = self.interrupt()
        blocked_id = 'v3-' + '1' * 24
        blocked_task = self.initial.pipeline.task_path(blocked_id) / 'task.json'
        blocked_task.parent.mkdir()
        durable_json(blocked_task, {'task_id': blocked_id, 'session_id': self.sid,
                                   'status': 'organize-failed', 'recovery_status': 'needs-recovery'})
        with self.restarted() as server:
            self.assertEqual(server.pipeline.session_batch_links(self.sid),
                             {'pending_job': blocked_id, 'retry_job': failed_id, 'undo_job': None, 'visible_job': blocked_id})


if __name__ == '__main__':
    unittest.main()
