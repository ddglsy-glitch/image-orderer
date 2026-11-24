"""Recover interrupted normal/reviewed output and naming undo using synthetic PNGs."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from PIL import Image

PROJECT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', PROJECT / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from image_zip import load_json, sha256
from pipeline_v34 import Pipeline
from session_v34 import Sessions


WORKER = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token, boundary, target = sys.argv[1:]
sys.path.insert(0, scripts)
from pipeline_v34 import Pipeline
from session_v34 import Sessions
import pipeline_v32

pipeline = Pipeline(Sessions(workspace))
target = Path(target)
rename, opened, durable = Path.rename, Path.open, pipeline_v32.durable_json

def exit_during_zip_copy(path, mode='r', *args, **kwargs):
    stream = opened(path, mode, *args, **kwargs)
    if mode == 'xb' and path.name == target.name + '.partial':
        internal, = pipeline.task_path(pipeline.preview(token)['job_id']).glob('packages/*/images-001.zip')
        stream.write(internal.read_bytes()[:50])
        stream.flush()
        os._exit(73)
    return stream

def exit_at_rename(path, destination):
    if boundary == 'before-reviewed-publication' and destination == target:
        os._exit(73)
    if boundary == 'during-undo-resume' and destination == target and path.suffix == '.tmp':
        os._exit(73)
    result = rename(path, destination)
    if boundary in {'after-ordinary-publication', 'after-reviewed-publication'} and destination == target:
        os._exit(73)
    if boundary == 'during-undo' and path == target and destination.suffix == '.tmp':
        os._exit(73)
    return result

def exit_after_undo_state(path, value):
    if path.name == 'name-undo-v31.json' and value.get('status') == 'undone':
        os._exit(73)
    return durable(path, value)

if boundary == 'ordinary-copy':
    with patch.object(Path, 'open', exit_during_zip_copy):
        pipeline.start(token, background=False)
elif boundary.endswith('reviewed-publication'):
    with patch.object(Path, 'rename', exit_at_rename):
        pipeline.pack_output(token, background=False)
elif boundary == 'after-ordinary-publication':
    with patch.object(Path, 'rename', exit_at_rename):
        pipeline.start(token, background=False)
elif boundary == 'after-undo-state':
    with patch.object(pipeline_v32, 'durable_json', exit_after_undo_state):
        pipeline.undo(token)
else:
    with patch.object(Path, 'rename', exit_at_rename):
        pipeline.undo(token)
"""


class OrdinaryRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-ordinary-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.photos = base / 'ME42 photos'
        self.output = base / 'output'
        self.workspace = base / 'workspace'
        self.photos.mkdir()
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        report = base / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\nME42-Blue-M\tSYNTH00002\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.red, self.blue = self.photos / 'Red (1).png', self.photos / 'Blue (1).png'
        Image.new('RGB', (3, 2), (20, 30, 75)).save(self.red)
        Image.new('RGB', (3, 2), (50, 20, 10)).save(self.blue)
        self.red_hash, self.blue_hash = sha256(self.red), sha256(self.blue)
        self.sid = self.sessions.open_root(self.photos)['session_id']
        self.sessions.set_output(self.output)

    def stop_child(self, token, boundary, target):
        process = subprocess.run([sys.executable, '-B', '-c', WORKER, str(SCRIPTS), str(self.workspace), token, boundary, str(target)],
                                 capture_output=True, text=True, encoding='utf-8', timeout=30)
        self.assertEqual(process.returncode, 73, process.stderr)

    def plan(self, action='package'):
        return self.pipeline.prepare(self.sid, action, scope={'mode': 'colors', 'colors': ['Red']})

    def run_plan(self, action='package'):
        return self.pipeline.start(self.plan(action)['preview_id'], background=False)

    def assert_zip(self, task):
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        self.assertEqual(len(task['zip_files']), 1)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(hashlib.sha256(archive.read('SYNTH00001.MAIN.png')).hexdigest(), self.red_hash)

    def test_ordinary_zip_interruption_keeps_public_path_clear_and_retries(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'ordinary-copy', delivery / 'ME42_ASIN_01.zip')
        self.assertFalse(delivery.exists())
        self.assertEqual(self.pipeline.task(plan['job_id'])['status'], 'package-failed')
        journal = self.pipeline.task_path(plan['job_id']) / 'organize-record.json'
        original = journal.read_bytes()
        self.assert_zip(self.pipeline.retry_package(plan['job_id'], background=False))
        self.assertEqual(journal.read_bytes(), original)
        self.assertEqual(sha256(self.photos / 'Red-1.png'), self.red_hash)
        self.assertEqual(sha256(self.blue), self.blue_hash)

    def test_empty_unrecognized_delivery_is_not_moved(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        delivery.mkdir()
        before = delivery.stat()

        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed')
        self.assertIn('无法确认归属', task['error'])
        self.assertEqual(before.st_ino, delivery.stat().st_ino)
        self.assertEqual(list(delivery.iterdir()), [])
        self.assertEqual(list(self.output.glob('.interrupted-zip-*')), [])

    def test_legacy_partial_recovers_and_foreign_data_is_preserved(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        name = 'ME42_ASIN_01.zip'
        self.stop_child(plan['preview_id'], 'ordinary-copy', delivery / name)
        internal, = self.pipeline.task_path(plan['job_id']).glob('packages/*/images-001.zip')
        prefix = internal.read_bytes()[:50]
        delivery.mkdir()
        partial = delivery / (name + '.partial')
        partial.write_bytes(b'foreign file')
        failed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertEqual(partial.read_bytes(), b'foreign file')
        partial.write_bytes(prefix)
        self.assert_zip(self.pipeline.retry_package(plan['job_id'], background=False))
        self.assertEqual({p.name for p in delivery.iterdir()}, {name})
        retired, = self.output.glob('.interrupted-zip-*')
        self.assertEqual((retired / partial.name).read_bytes(), prefix)

    def test_ordinary_publication_interrupted_before_journal_does_not_replace_zip(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        archive, = delivery.glob('*.zip')
        original = archive.stat()
        self.assert_zip(self.pipeline.retry_package(plan['job_id'], background=False))
        self.assertEqual(archive.stat().st_ino, original.st_ino)
        self.assertEqual(archive.stat().st_mtime_ns, original.st_mtime_ns)

    def test_reviewed_collision_preserves_unrelated_file_and_prior_output(self):
        task = self.run_plan('images')
        prior = self.pipeline.pack_output(self.pipeline.preview_output(task['task_id'])['preview_id'], background=False)
        self.assert_zip(prior)
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        folder.mkdir()
        other = folder / 'independent-download.partial'
        other.write_bytes(b'keep me')
        failed = self.pipeline.pack_output(preview['preview_id'], background=False)
        self.assertEqual(failed['status'], 'review-pack-failed')
        self.assertEqual(other.read_bytes(), b'keep me')
        self.assertEqual(failed['zip_files'], prior['zip_files'])
        self.assert_zip(prior)

    def test_reviewed_before_publication_recovers_through_new_review(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'before-reviewed-publication', folder)
        self.assertFalse(folder.exists())
        self.assertEqual(self.pipeline.task(task['task_id'])['status'], 'review-pack-failed')
        self.assert_zip(self.pipeline.pack_output(self.pipeline.preview_output(task['task_id'])['preview_id'], background=False))

    def test_reviewed_after_publication_adopts_verified_slot_export(self):
        plan = self.pipeline.exports.prepare(self.sid, 'images', colors=['Red'], slots=['MAIN'])
        task = self.pipeline.start(plan['preview_id'], background=False)
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-publication', folder)
        self.assert_zip(self.pipeline.task(task['task_id']))
        self.assertEqual(sha256(self.red), self.red_hash)

    def test_reviewed_recovery_rejects_changed_zip_and_preserves_prior_output(self):
        task = self.run_plan('images')
        prior = self.pipeline.pack_output(self.pipeline.preview_output(task['task_id'])['preview_id'], background=False)
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-publication', folder)
        archive, = folder.glob('*.zip')
        with ZipFile(archive, 'w') as tampered:
            tampered.writestr('SYNTH00001.MAIN.png', b'the wrong bytes')
        self.assertEqual(self.pipeline.task(task['task_id'])['status'], 'review-pack-failed')
        self.assertEqual(self.pipeline.task(task['task_id'])['zip_files'], prior['zip_files'])
        self.assert_zip(prior)

    def test_undo_resumes_even_if_interrupted_again_from_existing_temp(self):
        task = self.run_plan()
        job = task['task_id']
        self.stop_child(job, 'during-undo', self.photos / 'Red-1.png')
        intermediate, = self.photos.glob('*.tmp')
        record = self.pipeline.task_path(job) / 'name-undo-v31.json'
        self.assertEqual(load_json(record)['entries'][0]['temporary'], str(intermediate))
        self.assertEqual(self.pipeline.session_batch_links(self.sid)['pending_job'], job)
        self.stop_child(job, 'during-undo-resume', self.red)
        self.assertEqual(load_json(record)['entries'][0]['temporary'], str(intermediate))
        state = self.pipeline.undo(job)
        self.assertIsNone(self.pipeline.session_batch_links(self.sid)['pending_job'])
        self.assertEqual(self.pipeline.task(job)['naming_undo_status'], 'undone')
        self.assertEqual(sha256(self.red), self.red_hash)
        self.assertEqual(sha256(self.blue), self.blue_hash)
        self.assertNotIn(job, state['history'])
        self.assert_zip(self.pipeline.task(job))

    def test_undo_after_state_persist_does_not_change_revision_twice(self):
        task = self.run_plan('organize')
        job = task['task_id']
        self.stop_child(job, 'after-undo-state', self.red)
        state = self.sessions.load(self.sid)
        self.assertNotIn(job, state['history'])
        self.assertEqual(self.pipeline.session_batch_links(self.sid)['pending_job'], job)
        final = self.pipeline.undo(job)
        self.assertEqual(final['revision'], state['revision'])
        self.assertEqual(sha256(self.red), self.red_hash)
        self.assertEqual(self.pipeline.task(job)['naming_undo_status'], 'undone')


if __name__ == '__main__':
    unittest.main()
