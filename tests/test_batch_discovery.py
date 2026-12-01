"""Synthetic stale-worker and retry discovery tests for the shared batch state."""
from contextlib import contextmanager
from http.client import HTTPConnection
from io import BytesIO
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
from local_app_v34 import LocalServer
from pipeline_v3 import process_alive
from rename_files import durable_json


class BatchDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-344-discovery-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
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

        def worker_after_retry(pid):
            nonlocal restarted
            if not restarted:
                restarted = True
                self.assertEqual(pipeline.retry_package(job_id, background=False)['status'], 'packaged')
            return process_alive(pid)

        with patch('pipeline_v33.process_alive', side_effect=worker_after_retry):
            self.assertEqual(pipeline.task(job_id)['status'], 'packaged')
        self.assertEqual(load_json(journal)['status'], 'packaged')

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
