"""Exercise interrupted output with synthetic images and an isolated workspace."""

import hashlib
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image


PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_SCRIPTS = PROJECT / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
LEGACY_SCRIPTS = Path(os.environ.get(
    'IMAGE_ORDERER_LEGACY_SCRIPTS', PROJECT / 'tools/amazon-image-zip/3.3.1/scripts',
)).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from export_v33 import COMPLETION_RECEIPT, SLOT_WORKER
from image_zip import InputError, load_json, sha256
from pipeline_v34 import Pipeline
from rename_files import durable_json
from session_v34 import Sessions
from task_journal import worker_claim


WORKER = r"""
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token, boundary = sys.argv[1:]
sys.path.insert(0, scripts)

if boundary == 'alias-v331':
    from rename_files import durable_json
    from pipeline_v33 import Pipeline
    from session_v33 import Sessions

    sessions = Sessions(workspace)
    pipeline = Pipeline(sessions)
    state = sessions.load(token)
    rows = [row for row in state['files'] if row['color'] == 'Red']
    rows[1].update(color='RED', position=None)
    durable_json(sessions.file(token), state)
    plan = pipeline.prepare(token, 'package')
    with patch('image_zip.build', side_effect=OSError('synthetic packaging failure')):
        task = pipeline.start(plan['preview_id'], background=False)
    print(json.dumps(task, ensure_ascii=True))
    sys.exit(0)

if boundary == 'legacy-publication':
    from pipeline_v33 import Pipeline
    from session_v33 import Sessions

    sessions = Sessions(workspace)
    pipeline = Pipeline(sessions)
    plan = pipeline.preview(token)
else:
    from export_v33 import STAGE_OWNER
    from pipeline_v34 import Pipeline
    from session_v34 import Sessions

    sessions = Sessions(workspace)
    pipeline = Pipeline(sessions)
    plan = pipeline.preview(token)
final = Path(plan['delivery_root'])
rename = Path.rename

def stop_at_publication(source, target):
    if Path(target) == final:
        if boundary == 'after-publication':
            rename(source, target)
        os._exit(73)
    return rename(source, target)

if boundary == 'before-owner':
    import export_v33
    durable = export_v33.durable_json

    def interrupt_owner(path, value):
        if path.name == STAGE_OWNER:
            os._exit(73)
        return durable(path, value)

    with patch.object(export_v33, 'durable_json', interrupt_owner):
        pipeline.start(token, background=False)
else:
    with patch.object(Path, 'rename', stop_at_publication):
        pipeline.start(token, background=False)
"""


class SlotPublicationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix='image-orderer-commit-')
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(base / 'coordination')}))
        self.photos = base / 'ME42 photos'
        self.output = base / 'out'
        self.workspace = base / 'workspace'
        self.photos.mkdir()
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        report = base / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        for position in [1, 2]:
            Image.new('RGB', (2, 2), (20, position, 90)).save(self.photos / f'Red ({position}).png')
        self.session = self.sessions.open_root(self.photos)['session_id']
        self.sessions.set_output(self.output)

    def plan(self, action='package'):
        return self.pipeline.exports.prepare(self.session, action, slots=['MAIN', 'PT01'])

    def worker(self, token, boundary, scripts=SCRIPTS):
        return subprocess.run(
            [sys.executable, '-B', '-c', WORKER, str(scripts), str(self.workspace), token, boundary],
            capture_output=True, text=True, encoding='utf-8', timeout=60,
        )

    @staticmethod
    def stage(plan):
        return Path(plan['output_root']) / ('.building-' + plan['job_id'])

    def interrupt(self, plan, boundary, scripts=SCRIPTS):
        run = self.worker(plan['preview_id'], boundary, scripts=scripts)
        self.assertEqual(run.returncode, 73, run.stderr)
        self.assertEqual(self.pipeline.task(plan['job_id'])['status'], 'package-failed')
        return self.stage(plan)

    def retry(self, plan, expected_status='packaged'):
        plan_record = self.pipeline.task_path(plan['job_id']) / 'plan-v33.json'
        before = plan_record.read_bytes()
        task = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(task['status'], expected_status, task.get('error'))
        self.assertEqual(plan_record.read_bytes(), before)
        return task

    def assert_zip_matches(self, task, plan):
        self.assertEqual(len(task['zip_files']), 1)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), [e['target'] for e in plan['entries']])
            for entry in plan['entries']:
                self.assertEqual(hashlib.sha256(archive.read(entry['target'])).hexdigest(), entry['sha256'])

    def test_interruption_before_publication_keeps_stage_owner_and_retry_succeeds(self):
        plan = self.plan()
        stage = self.interrupt(plan, 'before-publication')
        self.assertTrue((stage / '.owner-v33.json').is_file())
        self.assertTrue((stage / 'delivery').is_dir())
        self.assertFalse(Path(plan['delivery_root']).exists())
        task = self.retry(plan)
        self.assert_zip_matches(task, plan)
        self.assertFalse(stage.exists())

    def test_interruption_after_image_publication_adopts_exact_output(self):
        plan = self.plan('images')
        run = self.worker(plan['preview_id'], 'after-publication')
        self.assertEqual(run.returncode, 73, run.stderr)
        stage = self.stage(plan)
        final = Path(plan['delivery_root'])
        self.assertEqual({p.name for p in final.iterdir()}, {'ASIN图片'})
        files = {p.name: (sha256(p), p.stat().st_mtime_ns) for p in (final / 'ASIN图片').iterdir()}
        old_source = self.photos / 'Red (1).png'
        old_source.rename(self.photos.parent / 'moved.png')
        Image.new('RGB', (2, 2), 'blue').save(old_source)
        with patch.object(self.sessions, 'load', side_effect=AssertionError('recovery must not load the live draft')):
            task = self.pipeline.task(plan['job_id'])
            self.assertEqual(task['status'], 'images-ready', task)
            self.assertTrue(task['recovered_slot_publication'])
            self.assertEqual(self.retry(plan, 'images-ready'), task)
        self.assertEqual(Path(task['images_dir']), final / 'ASIN图片')
        self.assertEqual({p.name: (sha256(p), p.stat().st_mtime_ns) for p in (final / 'ASIN图片').iterdir()}, files)
        self.assertFalse(stage.exists())

    def test_published_zip_survives_a_draft_edit_and_an_older_failed_status(self):
        plan = self.plan()
        run = self.worker(plan['preview_id'], 'after-publication')
        self.assertEqual(run.returncode, 73, run.stderr)
        job = self.pipeline.task_path(plan['job_id'])
        task_file = job / 'task.json'
        observed = load_json(task_file)
        self.assertEqual(observed['status'], 'running')
        with worker_claim(task_file, SLOT_WORKER) as active:
            self.assertTrue(active)
            self.assertEqual(self.pipeline.task(plan['job_id']), observed)
        durable_json(task_file, {**observed, 'status': 'package-failed', 'error': 'older interrupted status'})
        draft = self.sessions.file(self.session)
        state = load_json(draft)
        for row in state['files']:
            row['position'] = None
        state['revision'] += 1
        durable_json(draft, state)
        previous = draft.read_bytes()
        package, = Path(plan['delivery_root']).glob('*.zip')
        fingerprint = sha256(package), package.stat().st_ino, package.stat().st_mtime_ns

        with patch.object(self.sessions, 'load', side_effect=AssertionError('recovery must not load the live draft')):
            task = self.pipeline.task(plan['job_id'])
        self.assertEqual(task['status'], 'packaged', task)
        self.assertTrue(task['recovered_slot_publication'])
        self.assertNotIn('error', task)
        self.assertEqual(draft.read_bytes(), previous)
        self.assertEqual((sha256(package), package.stat().st_ino, package.stat().st_mtime_ns), fingerprint)
        self.assert_zip_matches(task, plan)

    def test_recovery_preserves_a_moved_delivery_and_rejects_a_replacement_folder(self):
        plan = self.plan()
        run = self.worker(plan['preview_id'], 'after-publication')
        self.assertEqual(run.returncode, 73, run.stderr)
        final = Path(plan['delivery_root'])
        moved = self.output / 'separately moved output'
        final.rename(moved)
        final.mkdir()
        old_package, = moved.glob('*.zip')
        new_package = final / old_package.name
        copyfile(old_package, new_package)
        self.assertEqual(sha256(old_package), sha256(new_package))
        task = self.pipeline.task(plan['job_id'])
        self.assertEqual(task['status'], 'package-failed')
        self.assertIn('交付凭据不一致', task['error'])
        self.assertTrue(old_package.is_file())
        self.assertTrue(new_package.is_file())

    def test_published_legacy_slot_can_be_recovered_without_the_new_receipt(self):
        plan = self.plan()
        plan.pop('completion_receipt_format')
        plan.pop('zip_writer')
        durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
        run = self.worker(plan['preview_id'], 'after-publication')
        self.assertEqual(run.returncode, 73, run.stderr)
        receipt = self.pipeline.task_path(plan['job_id']) / COMPLETION_RECEIPT
        receipt.unlink()
        (self.photos / 'Red (1).png').unlink()
        task = self.pipeline.task(plan['job_id'])
        self.assertEqual(task['status'], 'packaged', task)
        self.assert_zip_matches(task, plan)

    def test_slot_preview_and_retry_recheck_unsupported_legacy_file_bytes(self):
        source = self.photos / 'Red (1).png'
        Image.new('RGB', (2, 2), 'blue').save(source, format='JPEG')
        state = self.sessions.open_root(self.photos)
        self.session = state['session_id']
        rows = state['files']
        legacy = next(row for row in rows if row['source_path'] == str(source))
        still_valid = next(row for row in rows if row is not legacy)
        legacy.update(supported=True, preview_error=None, position=1)
        still_valid['position'] = 2
        durable_json(self.sessions.file(self.session), state)
        with self.assertRaisesRegex(InputError, '扩展名与实际 JPEG'):
            self.plan()
        with (patch('export_v33.require_image'), patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic failure'))):
            plan = self.plan()
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        with self.assertRaisesRegex(InputError, '扩展名与实际 JPEG'):
            self.retry(plan)
        self.assertFalse(Path(plan['delivery_root']).exists())

    def test_interruption_before_marker_cannot_leave_canonical_stage_unowned(self):
        plan = self.plan()
        stage = self.interrupt(plan, 'before-owner')
        self.assertFalse(stage.exists())
        self.assert_zip_matches(self.retry(plan), plan)

    def test_pre_change_unmarked_exact_output_is_adopted_without_rewrite(self):
        plan = self.plan()
        plan.pop('completion_receipt_format')
        durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
        stage = self.stage(plan)
        stage.mkdir()
        old_package = stage / 'ME42_ASIN_01.zip'
        with ZipFile(old_package, 'x') as archive:
            for entry in plan['entries']:
                archive.write(entry['source'], entry['target'])
        digest, mtime = sha256(old_package), old_package.stat().st_mtime_ns
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        received = Path(task['zip_files'][0])
        self.assertEqual((sha256(received), received.stat().st_mtime_ns), (digest, mtime))
        self.assertFalse(stage.exists())
        self.assert_zip_matches(task, plan)

    def test_actual_frozen_331_unmarked_output_retries_without_rewrite(self):
        if not (LEGACY_SCRIPTS / 'pipeline_v33.py').is_file():
            self.skipTest('Set IMAGE_ORDERER_LEGACY_SCRIPTS to the frozen 3.3.1 scripts directory')
        plan = self.plan()
        plan.pop('completion_receipt_format')
        plan.pop('zip_writer')
        durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
        stage = self.interrupt(plan, 'legacy-publication', scripts=LEGACY_SCRIPTS)
        self.assertFalse((stage / '.owner-v33.json').exists())
        old_package = stage / 'ME42_ASIN_01.zip'
        digest, mtime = sha256(old_package), old_package.stat().st_mtime_ns
        task = self.retry(plan)
        received = Path(task['zip_files'][0])
        self.assertEqual((sha256(received), received.stat().st_mtime_ns), (digest, mtime))
        self.assert_zip_matches(task, plan)

    def test_unmarked_unknown_file_is_preserved(self):
        plan = self.plan()
        stage = self.stage(plan)
        stage.mkdir()
        foreign = stage / 'ME42_ASIN_01.zip'
        foreign.write_bytes(b'unrelated file at the exact expected name')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed')
        self.assertIn('临时目录属于本批', task['error'])
        self.assertEqual(foreign.read_bytes(), b'unrelated file at the exact expected name')
        self.assertFalse(Path(plan['delivery_root']).exists())

    def test_owned_stage_with_unrecognized_file_is_preserved(self):
        plan = self.plan()
        stage = self.interrupt(plan, 'before-publication')
        foreign = stage / 'delivery' / 'old.partial'
        foreign.write_bytes(b'this does not belong to the batch')
        self.retry(plan, 'package-failed')
        self.assertEqual(foreign.read_bytes(), b'this does not belong to the batch')
        self.assertFalse(Path(plan['delivery_root']).exists())

    def test_actual_frozen_331_whole_batch_retries_after_color_normalization(self):
        if not (LEGACY_SCRIPTS / 'pipeline_v33.py').is_file():
            self.skipTest('Set IMAGE_ORDERER_LEGACY_SCRIPTS to the frozen 3.3.1 scripts directory')
        run = self.worker(self.session, 'alias-v331', scripts=LEGACY_SCRIPTS)
        self.assertEqual(run.returncode, 0, run.stderr)
        old_task = json.loads(run.stdout)
        self.assertEqual(old_task['status'], 'package-failed', old_task.get('error'))
        self.assertEqual(old_task['version'], '3.3.1')
        self.assertEqual({r['color'] for r in self.sessions.load(self.session)['files']}, {'Red'})
        source = self.photos / 'Red-1.png'
        digest = sha256(source)
        old_delivery = Path(old_task['delivery_root'])
        old_identity = old_delivery.stat().st_ino
        task = self.pipeline.retry_package(old_task['task_id'], background=False)
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        self.assertEqual(old_delivery.stat().st_ino, old_identity)
        self.assertEqual(Path(task['zip_output']).parent, old_delivery)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(hashlib.sha256(archive.read('SYNTH00001.MAIN.png')).hexdigest(), digest)
        self.assertEqual(sha256(source), digest)


if __name__ == '__main__':
    unittest.main()
