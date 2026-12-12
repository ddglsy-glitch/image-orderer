"""Windows terminal journal sharing locks leave recoverable, fenced tasks."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from image_zip import InputError, load_json, sha256
import pipeline_v3
import pipeline_v31
import pipeline_v32
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions
from task_journal import worker_active


INTERRUPT_V3 = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, job_id = sys.argv[1:]
sys.path.insert(0, scripts)
import pipeline_v3
from session_v34 import Sessions

move_picture = pipeline_v3.move_picture_verified

def stop_after_temporary(path, destination, entry):
    result = move_picture(path, destination, entry)
    if Path(destination).suffix == '.tmp':
        os._exit(73)
    return result

with patch.object(pipeline_v3, 'move_picture_verified', stop_after_temporary):
    pipeline_v3.Pipeline(Sessions(workspace)).undo(job_id)
raise AssertionError('worker did not rename an original')
"""


class LiveTaskWorkerLeaseTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='image-orderer-live-worker-')
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
        self.original_root, self.output, self.workspace = [base / name for name in ('ME42 photos', 'output', 'workspace')]
        self.original_root.mkdir()
        self.output.mkdir()
        self.original = self.original_root / 'Red (7).png'
        Image.new('RGB', (9, 6), 'red').save(self.original)
        self.digest = sha256(self.original)
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        report = base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.sid = self.sessions.open_root(self.original_root)['session_id']

    def organize(self, runner):
        plan = runner.prepare(self.sid, 'organize')
        job = runner.start(plan['preview_id'], background=False)
        self.assertEqual(job['status'], 'organized', job)
        return job

    def cli_status(self):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'status',
             '--workspace', str(self.workspace), '--session', self.sid],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_synchronous_cli_reports_a_live_batch_and_replays_its_completed_result(self):
        preparation = Preparation(self.sessions, self.pipeline)
        for command, owner, make_plan, complete in (
            ('run', self.pipeline, lambda: self.pipeline.prepare(self.sid, 'organize'), 'organized'),
            ('slot-run', self.pipeline.exports,
             lambda: self.pipeline.exports.prepare(self.sid, 'images', output_root=self.output, slots=['MAIN']),
             'images-ready'),
            ('suffix-run', preparation,
             lambda: preparation.prepare('suffix', root=self.original_root, suffix='-review', session_id=self.sid),
             'renamed'),
        ):
            with self.subTest(command=command):
                plan = make_plan()
                entered, release, finished = (threading.Event() for _ in range(3))
                original_execute = owner._execute
                starts = []

                def hold(*args, **kwargs):
                    starts.append(True)
                    entered.set()
                    try:
                        if release.wait(15):
                            return original_execute(*args, **kwargs)
                    finally:
                        finished.set()

                job_id = plan.get('job_id', plan.get('task_id'))
                cli = [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), command,
                       '--workspace', str(self.workspace), '--preview-id', plan['preview_id']]
                with patch.object(owner, '_execute', hold):
                    task = owner.start(plan['preview_id'])
                    self.assertEqual(task['task_id'], job_id)
                    try:
                        self.assertTrue(entered.wait(10))
                        duplicate = subprocess.run(cli, capture_output=True, encoding='utf-8', timeout=15, check=False)
                    finally:
                        release.set()
                        self.assertTrue(finished.wait(15))
                    self.assertEqual(duplicate.returncode, 2, duplicate.stdout + duplicate.stderr)
                    self.assertEqual(json.loads(duplicate.stdout)['task_id'], job_id)
                    self.assertEqual(json.loads(duplicate.stdout)['status'], 'queued')
                self.assertEqual(starts, [True])
                replay = subprocess.run(cli, capture_output=True, encoding='utf-8', timeout=15, check=False)
                self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
                self.assertEqual(json.loads(replay.stdout)['task_id'], job_id)
                self.assertEqual(json.loads(replay.stdout)['status'], complete)

    def terminal_lock(self, path, with_handles, module, condition, while_active=None):
        save = module.durable_json
        locked = False

        def lock_terminal(candidate, value):
            nonlocal locked
            if candidate == path and condition(value) and not locked:
                locked = True
                with_handles.enter_context(path.open('rb'))
                if while_active:
                    while_active()
            return save(candidate, value)

        return patch.object(module, 'durable_json', lock_terminal)

    @unittest.skipUnless(os.name == 'nt', 'requires Windows replacement sharing modes')
    def test_full_and_naming_undo_reconcile_after_same_pid_terminal_sharing_lock(self):
        for runner, module in ((pipeline_v3.Pipeline(self.sessions), pipeline_v3),
                               (pipeline_v31.Pipeline(self.sessions), pipeline_v31),
                               (self.pipeline, pipeline_v32)):
            with self.subTest(version=module.__name__):
                task = self.organize(runner)
                job_id = task['task_id']
                journal = runner.task_path(job_id) / 'task.json'
                other = Pipeline(Sessions(self.workspace))
                before = self.sessions.load(self.sid)['revision']

                def check_active():
                    self.assertTrue(worker_active(journal, 'undo'))
                    active = other.task(job_id)
                    self.assertIn('undo_worker_lock', active)
                    self.assertEqual(active['status'], 'organized')

                def terminal(value):
                    return value.get('naming_undo_status') in {'undone', 'needs-recovery'} or value.get('status') == 'undone'

                with ExitStack() as handles:
                    with self.terminal_lock(journal, handles, module, terminal, check_active):
                        with self.assertRaises(PermissionError):
                            runner.undo(job_id)
                    stale = load_json(journal)
                    self.assertEqual(stale.get('undo_worker_pid') or stale['naming_undo_worker_pid'], os.getpid())
                    self.assertFalse(worker_active(journal, 'undo'))
                    self.assertTrue(other.sessions.has_unfinished_batch(self.sid))
                    with self.assertRaises(PermissionError):
                        other.task(job_id)

                cli_result = self.cli_status()
                refreshed = next(item for item in cli_result['recent_tasks'] if item['task_id'] == job_id)
                self.assertEqual(refreshed.get('naming_undo_status', refreshed['status']), 'undone')
                self.assertNotIn('undo_worker_lock', refreshed)
                self.assertEqual(other.task(job_id), refreshed)
                with self.assertRaises(InputError):
                    other.undo(job_id)
                self.assertEqual(self.sessions.load(self.sid)['revision'], before + 1)
                self.assertEqual(sha256(self.original), self.digest)
                self.assertFalse(self.sessions.has_unfinished_batch(self.sid))

    @unittest.skipUnless(os.name == 'nt', 'requires Windows replacement sharing modes')
    def test_incomplete_undo_still_blocks_manual_edit_until_explicit_resume(self):
        task = self.organize(self.pipeline)
        job_id = task['task_id']
        journal = self.pipeline.task_path(job_id) / 'task.json'
        other = Pipeline(Sessions(self.workspace))
        move_picture = pipeline_v3.move_picture_verified

        def stop_in_temporary(path, destination, entry):
            result = move_picture(path, destination, entry)
            if path.name == 'Red-1.png' and Path(destination).suffix == '.tmp':
                raise OSError('synthetic interruption after staging')
            return result

        with ExitStack() as handles:
            with (self.terminal_lock(journal, handles, pipeline_v32,
                                     lambda value: value.get('naming_undo_status') == 'needs-recovery'),
                  patch.object(pipeline_v3, 'move_picture_verified', stop_in_temporary)):
                with self.assertRaises(PermissionError):
                    self.pipeline.undo(job_id)
        pending = other.task(job_id)
        self.assertEqual(pending['naming_undo_status'], 'needs-recovery')
        self.assertNotIn('undo_worker_lock', pending)
        stale_draft = other.sessions.load(self.sid)
        rows = [{**row, 'position': 2} for row in stale_draft['files']]
        with self.assertRaisesRegex(InputError, '撤销尚未完成'):
            other.sessions.update(self.sid, {'revision': stale_draft['revision'], 'layout': rows})
        finished = other.undo(job_id)
        self.assertEqual(finished['revision'], stale_draft['revision'] + 1)
        self.assertEqual(sha256(self.original), self.digest)
        self.assertEqual(other.task(job_id)['naming_undo_status'], 'undone')
        self.assertFalse(other.sessions.has_unfinished_batch(self.sid))

    @unittest.skipUnless(os.name == 'nt', 'requires Windows replacement sharing modes')
    def test_ordinary_image_receipt_is_adopted_after_terminal_lock_without_rewriting(self):
        plan = self.pipeline.prepare(self.sid, 'images', output_root=self.output)
        job_id = plan['job_id']
        journal = self.pipeline.task_path(job_id) / 'task.json'
        other = Pipeline(Sessions(self.workspace))
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            accepted = self.pipeline.start(plan['preview_id'])
        self.assertEqual(accepted['status'], 'queued')
        self.assertTrue(worker_active(journal, 'ordinary'))
        self.assertEqual(other.task(job_id)['status'], 'queued')

        def check_active():
            self.assertTrue(worker_active(journal, 'ordinary'))
            self.assertEqual(other.task(job_id)['status'], 'running')

        with ExitStack() as handles:
            with self.terminal_lock(journal, handles, pipeline_v32,
                                    lambda value: value.get('status') == 'images-ready', check_active):
                with self.assertRaises(PermissionError):
                    workers[0].run()
            stale = load_json(journal)
            self.assertEqual(stale['status'], 'running')
            self.assertEqual(stale['worker_pid'], os.getpid())
            self.assertFalse(worker_active(journal, 'ordinary'))
        image = Path(plan['delivery_root']) / 'ASIN图片' / 'SYNTH00001.MAIN.png'
        identity = image.stat().st_ino, image.stat().st_mtime_ns, sha256(image)
        result = other.task(job_id)
        self.assertEqual(result['status'], 'images-ready', result)
        self.assertEqual((image.stat().st_ino, image.stat().st_mtime_ns, sha256(image)), identity)
        self.assertEqual(self.pipeline.task(job_id)['status'], 'images-ready')

    def test_v3_interrupted_undo_leaves_a_new_neighbor_photo_outside_old_restore(self):
        original = pipeline_v3.Pipeline(self.sessions)
        task = self.organize(original)
        job_id = task['task_id']
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', INTERRUPT_V3, str(SCRIPTS), str(self.workspace), job_id],
            capture_output=True, encoding='utf8', timeout=30, check=False,
        )
        self.assertEqual(process.returncode, 73, process.stderr + process.stdout)
        added = self.original_root / 'Blue.png'
        Image.new('RGB', (9, 8), 'blue').save(added)
        fingerprint = added.stat().st_ino, sha256(added)
        self.assertEqual(self.pipeline.task(job_id)['recovery_status'], 'needs-recovery')
        self.pipeline.undo(job_id)
        self.assertEqual(self.pipeline.task(job_id)['status'], 'undone')
        self.assertEqual(sha256(self.original), self.digest)
        self.assertEqual((added.stat().st_ino, sha256(added)), fingerprint)


if __name__ == '__main__':
    unittest.main()
