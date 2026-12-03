"""An accepted worker must release its locks even when its first journal read fails."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import threading
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/scripts'))

from catalog_v31 import Reports
from image_zip import InputError, load_json
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v34 import Sessions


class WorkerStartupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix='image-orderer-worker-')
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
        self.photos = base / 'ME42 photos'
        self.photos.mkdir()
        output = base / 'output'
        output.mkdir()
        self.source = self.photos / 'Red-1.png'
        Image.new('RGB', (2, 2), 'red').save(self.source)
        self.sessions = Sessions(base / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        report = base / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.session = self.sessions.open_root(self.photos)['session_id']
        self.sessions.set_output(output)

    def accept(self, start, plan):
        workers = []
        with patch.object(threading.Thread, 'start', autospec=True, side_effect=workers.append):
            task = start(plan['preview_id'])
        self.assertEqual(task['status'], 'queued')
        self.assertIn(self.session, self.sessions.busy)
        self.assertTrue(self.pipeline.running_roots)
        self.assertEqual(len(workers), 1)
        return task, workers[0]

    def assert_released(self):
        self.assertFalse(self.sessions.busy)
        self.assertFalse(self.pipeline.running_roots)
        with self.sessions.lock_root(self.photos) as claimed:
            self.assertTrue(claimed)

    def test_prep_read_error_releases_locks_and_allows_a_fresh_preview(self):
        plan = self.preparation.prepare('suffix', root=self.photos, session_id=self.session)
        accepted, worker = self.accept(self.preparation.start, plan)
        journal = Path(accepted['output']) / 'task.json'
        read_text = Path.read_text
        rejected = False

        def fail_first_read(path, *args, **kwargs):
            nonlocal rejected
            if path == journal and not rejected:
                rejected = True
                raise PermissionError('synthetic read failure')
            return read_text(path, *args, **kwargs)

        with patch.object(Path, 'read_text', fail_first_read):
            worker.run()
        self.assertTrue(rejected)
        self.assert_released()
        task = self.preparation.task(accepted['task_id'])
        self.assertEqual(task['status'], 'prepare-failed')
        self.assertIn('synthetic read failure', task['error'])
        self.assertTrue(self.source.is_file())
        self.assertFalse(journal.with_name('rename-record.json').exists())
        self.assertEqual(self.preparation.start(plan['preview_id'], background=False), task)

        fresh = self.preparation.prepare('suffix', root=self.photos, session_id=self.session)
        result = self.preparation.start(fresh['preview_id'], background=False)
        self.assertEqual(result['status'], 'renamed', result)
        self.assertTrue(self.source.with_name('Red-1-.png').is_file())

    def test_unreadable_slot_receipt_reports_failure_and_reconciles_when_restored(self):
        plan = self.pipeline.exports.prepare(self.session, 'images', slots=['MAIN'])
        accepted, worker = self.accept(self.pipeline.start, plan)
        job_id = accepted['task_id']
        journal = Path(accepted['output']) / 'task.json'
        broken = b'{corrupt journal'
        journal.write_bytes(broken)

        worker.run()
        self.assert_released()
        self.assertEqual(journal.read_bytes(), broken)
        with self.assertRaisesRegex(InputError, job_id):
            self.pipeline.task(job_id)
        self.assertFalse(Path(plan['delivery_root']).exists())

        durable_json(journal, accepted)
        task = self.pipeline.task(job_id)
        self.assertEqual(task['status'], 'package-failed', task)
        self.assertIn('启动时无法读取', task['error'])
        self.assertEqual(load_json(journal), task)
        result = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(result['status'], 'images-ready', result)
        self.assertEqual(len(list(Path(result['images_dir']).iterdir())), 1)
        self.assertTrue(self.source.is_file())

    def test_failed_organize_receipt_and_committed_output_failure_are_distinct(self):
        import pipeline_v3
        import pipeline_v31
        import pipeline_v32

        for pipeline, output_module in ((pipeline_v31.Pipeline, pipeline_v31), (Pipeline, pipeline_v32)):
            with self.subTest(pipeline=pipeline.version):
                self.pipeline = pipeline(self.sessions)
                plan = self.pipeline.prepare(self.session, 'package')
                task, worker = self.accept(self.pipeline.start, plan)
                directory = self.pipeline.task_path(task['task_id'])
                receipt = directory / 'organize-record.json'
                draft = self.sessions.file(self.session).read_bytes()

                def fail_prepared(path, value):
                    if path == receipt:
                        raise PermissionError('synthetic first organize receipt failure')
                    return durable_json(path, value)

                with patch.object(pipeline_v3, 'durable_json', fail_prepared):
                    worker.run()
                self.assert_released()
                failed = self.pipeline.task(task['task_id'])
                self.assertEqual((failed['status'], failed['error']),
                                 ('organize-failed', 'synthetic first organize receipt failure'))
                self.assertEqual(load_json(directory / 'task.json'), failed)
                self.assertFalse(receipt.exists())
                self.assertEqual(self.sessions.file(self.session).read_bytes(), draft)

                def fail_packaging(path, value):
                    if path.name == 'task.json' and value.get('status') == 'running' and value.get('stage') == 'packaging':
                        raise PermissionError('synthetic first output receipt failure')
                    return durable_json(path, value)

                plan = self.pipeline.prepare(self.session, 'package')
                with patch.object(output_module, 'durable_json', fail_packaging):
                    failed = self.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual((failed['task_id'], failed['status'], failed['error']),
                                 (plan['job_id'], 'package-failed', 'synthetic first output receipt failure'))
                recorded = self.pipeline.task_path(plan['job_id']) / 'organize-record.json'
                self.assertEqual(load_json(recorded)['status'], 'applied')
                receipt_bytes = recorded.read_bytes()
                retried = self.pipeline.retry_package(plan['job_id'], background=False)
                self.assertEqual(retried['status'], 'packaged', retried)
                self.assertEqual(recorded.read_bytes(), receipt_bytes)
                self.assertTrue(self.source.is_file())

    def test_ordinary_read_error_leaves_no_queued_job_or_file_changes(self):
        plan = self.pipeline.prepare(self.session, 'organize')
        accepted, worker = self.accept(self.pipeline.start, plan)
        job_id = accepted['task_id']
        journal = Path(accepted['output']) / 'task.json'
        read_text = Path.read_text
        rejected = False

        def fail_first_read(path, *args, **kwargs):
            nonlocal rejected
            if path == journal and not rejected:
                rejected = True
                raise PermissionError('synthetic journal sharing violation')
            return read_text(path, *args, **kwargs)

        with patch.object(Path, 'read_text', fail_first_read):
            worker.run()
        self.assertTrue(rejected)
        self.assert_released()
        task = self.pipeline.task(job_id)
        self.assertEqual(task['status'], 'organize-failed')
        self.assertIn('synthetic journal sharing violation', task['error'])
        self.assertIsNone(self.pipeline.pending_job(self.session))
        self.assertTrue(self.source.is_file())
        self.assertFalse(journal.with_name('organize-record.json').exists())
        fresh = self.pipeline.prepare(self.session, 'organize')
        self.assertEqual(self.pipeline.start(fresh['preview_id'], background=False)['status'], 'organized')

    def test_prepare_thread_start_failure_releases_the_sources(self):
        plan = self.preparation.prepare('suffix', root=self.photos, session_id=self.session)
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError('cannot start thread')):
            task = self.preparation.start(plan['preview_id'])
        self.assertEqual(task['status'], 'prepare-failed')
        self.assertIn('cannot start thread', task['error'])
        self.assert_released()
        self.assertTrue(self.source.is_file())
        fresh = self.preparation.prepare('suffix', root=self.photos, session_id=self.session)
        self.assertEqual(self.preparation.start(fresh['preview_id'], background=False)['status'], 'renamed')

    def test_slot_thread_start_failure_can_retry_the_same_output(self):
        plan = self.pipeline.exports.prepare(self.session, 'images', slots=['MAIN'])
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError('cannot start thread')):
            task = self.pipeline.start(plan['preview_id'])
        self.assertEqual(task['status'], 'package-failed')
        self.assertIn('cannot start thread', task['error'])
        self.assert_released()
        self.assertTrue(self.source.is_file())
        recovered = self.pipeline.retry_package(task['task_id'], background=False)
        self.assertEqual(recovered['status'], 'images-ready')

    def test_suffix_undo_reconciles_a_completion_written_before_task_status(self):
        plan = self.preparation.prepare('suffix', root=self.photos, session_id=self.session)
        task = self.preparation.start(plan['preview_id'], background=False)
        journal = Path(task['output']) / 'task.json'

        def fail_task_completion(path, value):
            if path == journal and value.get('status') == 'undone':
                raise PermissionError('synthetic last task write failure')
            return durable_json(path, value)

        with patch('preparation_v33.durable_json', side_effect=fail_task_completion):
            with self.assertRaises(PermissionError):
                self.preparation.undo(task['task_id'])
        self.assertTrue(self.source.is_file())
        self.assertEqual(load_json(journal)['status'], 'renamed')
        reopened = Preparation(self.sessions, self.pipeline)
        recovered = reopened.task(task['task_id'])
        self.assertEqual(recovered['status'], 'undone')
        self.assertEqual(recovered['affected_session_ids'], [self.session])
        self.assertEqual(reopened.undo(task['task_id']), recovered)

    def test_slot_startup_failure_preserves_an_advanced_receipt(self):
        plan = self.pipeline.exports.prepare(self.session, 'package', slots=['MAIN'])
        accepted, worker = self.accept(self.pipeline.start, plan)
        journal = Path(accepted['output']) / 'task.json'
        advanced = dict(accepted, status='packaged', stage='done', progress=1)
        read_text = Path.read_text
        rejected = False

        def fail_when_receipt_changes(path, *args, **kwargs):
            nonlocal rejected
            if path == journal and not rejected:
                rejected = True
                durable_json(journal, advanced)
                raise PermissionError('synthetic read failure at journal change')
            return read_text(path, *args, **kwargs)

        with patch.object(Path, 'read_text', fail_when_receipt_changes):
            worker.run()
        self.assertTrue(rejected)
        self.assert_released()
        self.assertEqual(load_json(journal), advanced)
        self.assertEqual(self.pipeline.start(plan['preview_id'], background=False), advanced)
        self.assertFalse(Path(plan['delivery_root']).exists())


if __name__ == '__main__':
    unittest.main()
