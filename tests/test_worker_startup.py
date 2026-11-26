"""An accepted worker must release its locks even when its first journal read fails."""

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
