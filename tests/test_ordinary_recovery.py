"""Recover interrupted normal/reviewed output and naming undo using synthetic PNGs."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image

PROJECT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', PROJECT / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

import archive_stage
from archive_stage import ArchiveStage, DESCRIPTOR_BYTES, OWNER, PAYLOAD, cleanup_claim, split_entries
from catalog_v31 import Reports
import image_zip
from image_zip import load_json, sha256
from local_app_v32 import Handler as DownloadHandler
from pipeline_v3 import Pipeline as LegacyPipeline
from pipeline_v34 import Pipeline
from plan_v32 import package_order
from rename_files import durable_json
from session_v34 import Sessions


WORKER = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token, boundary, target = sys.argv[1:]
sys.path.insert(0, scripts)
from archive_stage import AppendOnly
from pipeline_v34 import Pipeline
from session_v34 import Sessions
import pipeline_v3
import pipeline_v32

pipeline = Pipeline(Sessions(workspace))
target = Path(target)
rename, write, durable = Path.rename, AppendOnly.write, pipeline_v32.durable_json
move_picture = pipeline_v3.move_picture_verified

def exit_during_zip_write(writer, data):
    written = write(writer, data)
    if Path(writer.stream.name).name == target.name + '.partial' and writer.tell() >= 50:
        writer.flush()
        os._exit(73)
    return written

def exit_at_rename(path, destination):
    if boundary in {'before-ordinary-publication', 'before-reviewed-publication',
                    'before-ordinary-retry-publication'} and destination == target:
        os._exit(73)
    result = rename(path, destination)
    if boundary == 'cleanup-retired' and path == target and '-retired-' in destination.name:
        os._exit(73)
    if boundary in {'after-ordinary-publication', 'after-reviewed-publication'} and destination == target:
        os._exit(73)
    return result

def exit_at_picture_move(path, destination, entry):
    if boundary == 'during-undo-resume' and destination == target and path.suffix == '.tmp':
        os._exit(73)
    result = move_picture(path, destination, entry)
    if path == target and destination.suffix == '.tmp':
        os._exit(73)
    return result

def exit_after_undo_state(path, value):
    if path.name == 'name-undo-v31.json' and value.get('status') == 'undone':
        os._exit(73)
    return durable(path, value)

def exit_after_success(task, stage=None):
    assert task['status'] == 'packaged'
    os._exit(73)

if boundary == 'ordinary-write':
    with patch.object(AppendOnly, 'write', exit_during_zip_write):
        pipeline.start(token, background=False)
elif boundary == 'reviewed-write':
    with patch.object(AppendOnly, 'write', exit_during_zip_write):
        pipeline.pack_output(token, background=False)
elif boundary in {'cleanup-retired', 'before-ordinary-retry-publication'}:
    with patch.object(Path, 'rename', exit_at_rename):
        pipeline.retry_package(token, background=False)
elif boundary == 'during-ordinary-move':
    with patch.object(pipeline_v3, 'move_picture_verified', exit_at_picture_move):
        pipeline.start(token, background=False)
elif boundary == 'after-ordinary-journal':
    with patch.object(pipeline, '_resume_zip_cleanup', exit_after_success):
        pipeline.start(token, background=False)
elif boundary == 'after-adoption-journal':
    with patch.object(pipeline, '_resume_zip_cleanup', exit_after_success):
        pipeline.retry_package(token, background=False)
elif boundary == 'after-reviewed-journal':
    with patch.object(pipeline, '_resume_zip_cleanup', exit_after_success):
        pipeline.pack_output(token, background=False)
elif boundary == 'after-reviewed-claim':
    with patch.object(pipeline, '_cleanup_published_zip', exit_after_success):
        pipeline.pack_output(token, background=False)
elif boundary.endswith('reviewed-publication'):
    with patch.object(Path, 'rename', exit_at_rename):
        pipeline.pack_output(token, background=False)
elif boundary.endswith('ordinary-publication'):
    with patch.object(Path, 'rename', exit_at_rename):
        pipeline.start(token, background=False)
elif boundary == 'after-undo-state':
    with patch.object(pipeline_v32, 'durable_json', exit_after_undo_state):
        pipeline.undo(token)
else:
    with patch.object(pipeline_v3, 'move_picture_verified', exit_at_picture_move):
        pipeline.undo(token)
"""


JOURNAL_RACE_WORKER = r"""
from contextlib import contextmanager
from pathlib import Path
import sys
import time
from unittest.mock import patch

scripts, workspace, rendezvous, job_id, flow, role, preview = sys.argv[1:]
sys.path.insert(0, scripts)
import pipeline_v3
import pipeline_v32
import pipeline_v33
from pipeline_v34 import Pipeline
from session_v34 import Sessions
import task_journal
from workflow_v34 import main

sync = Path(rendezvous)
job = Path(workspace).resolve() / 'tasks' / job_id

if role == 'reader':
    module = {'ordinary': pipeline_v3, 'slot': pipeline_v33, 'reviewed': pipeline_v32, 'start': pipeline_v3}[flow]
    save = module.durable_json

    def suspend_before_recovery_write(path, value):
        target_status = {'queued'} if flow == 'start' else {'package-failed', 'review-pack-failed'}
        if path == job / 'task.json' and value.get('status') in target_status:
            if flow == 'start':
                (sync / 'immutable-confirmation').write_bytes((job / 'input-order-v3.json').read_bytes())
            (sync / 'reader-has-compared').touch()
            deadline = time.monotonic() + 15
            while not (sync / 'release-reader').exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError('timed out holding the recovery comparison')
                time.sleep(.01)
        return save(path, value)

    with patch.object(module, 'durable_json', suspend_before_recovery_write):
        pipeline = Pipeline(Sessions(workspace))
        if flow == 'start':
            pipeline.start(preview, background=False)
        else:
            pipeline.task(job_id)
else:
    claim = task_journal.file_claim

    @contextmanager
    def report_actual_contention(path):
        with claim(path) as acquired:
            if path == job / '.task-journal.lock' and not acquired:
                (sync / 'cli-waiting-on-reader').touch(exist_ok=True)
            yield acquired

    if flow == 'reviewed':
        args = ['output-package', '--preview-id', preview]
    elif flow == 'start':
        args = ['run', '--preview-id', preview]
    else:
        args = ['retry', '--task', job_id]
    sys.argv = ['workflow_v34.py', *args, '--workspace', workspace]
    with patch.object(task_journal, 'file_claim', report_actual_contention):
        sys.exit(main())
"""


class OrdinaryRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-ordinary-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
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

    def assert_cli_waits_for_recovery_cas(self, job_id, flow, preview=''):
        rendezvous = self.workspace / 'rendezvous'
        rendezvous.mkdir()

        def start(role):
            return subprocess.Popen(
                [sys.executable, '-B', '-c', JOURNAL_RACE_WORKER, str(SCRIPTS), str(self.workspace),
                 str(rendezvous), job_id, flow, role, preview],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
            )

        def await_signal(name, child):
            deadline = time.monotonic() + 6
            while not (rendezvous / name).exists():
                if child.poll() is not None:
                    _, error = child.communicate()
                    self.fail(f'Child exited before {name}: {error}')
                if time.monotonic() >= deadline:
                    self.fail(f'Child did not report {name}')
                time.sleep(.01)

        reader = start('reader')
        writer = None
        try:
            await_signal('reader-has-compared', reader)
            writer = start('writer')
            await_signal('cli-waiting-on-reader', writer)
            self.assertIsNone(writer.poll())
        finally:
            (rendezvous / 'release-reader').touch()
            for child in (reader, writer):
                if child is None:
                    continue
                try:
                    output, error = child.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    child.kill()
                    output, error = child.communicate()
                if child is writer and flow == 'start':
                    result = json.loads(output)
                    self.assertEqual(result['task_id'], job_id)
                    status = result['status']
                    if status == 'packaged':
                        self.assertEqual(child.returncode, 0, error)
                    else:
                        self.assertIn(status, {'queued', 'running', 'organized'})
                        self.assertEqual(child.returncode, 2, error)
                else:
                    self.assertEqual(child.returncode, 0, error)
        published = load_json(self.pipeline.task_path(job_id) / 'task.json')
        self.assert_zip(published)
        return published

    def plan(self, action='package'):
        return self.pipeline.prepare(self.sid, action, scope={'mode': 'colors', 'colors': ['Red']})

    def test_recovered_ordinary_images_verify_pinned_and_historical_content_only_receipts(self):
        from rename_files import durable_json
        from session_v3 import identity
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                plan = self.plan('images')
                delivery = Path(plan['delivery_root'])
                self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
                job = self.pipeline.task_path(plan['job_id'])
                receipt = job / 'ordinary-images-receipt.json'
                saved = load_json(receipt)
                for name, row in saved['inventory'].items():
                    self.assertEqual(row['file_id'], identity(delivery / 'ASIN图片' / name))
                    if legacy:
                        row.pop('file_id')
                if legacy:
                    durable_json(receipt, saved)
                    durable_json(job / 'images-generated.json', saved['inventory'])
                recovered = self.pipeline.task(plan['job_id'])
                self.assertEqual(recovered['status'], 'images-ready', recovered)
                for name, row in recovered['generated_inventory'].items():
                    self.assertEqual(row['file_id'], identity(Path(recovered['images_dir']) / name))

    def test_archive_sync_failure_leaves_public_path_clear_for_retry(self):
        plan = self.plan()
        with patch('archive_stage.fsync', side_effect=OSError('synthetic ZIP sync failure')) as sync:
            failed = self.pipeline.start(plan['preview_id'], background=False)
        sync.assert_called_once()
        self.assertEqual(failed['status'], 'package-failed')
        self.assertIn('synthetic ZIP sync failure', failed['error'])
        self.assertFalse(Path(plan['delivery_root']).exists())
        self.assert_zip(self.pipeline.retry_package(failed['task_id'], background=False))

    def run_plan(self, action='package'):
        return self.pipeline.start(self.plan(action)['preview_id'], background=False)

    def assert_zip(self, task):
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        self.assertEqual(len(task['zip_files']), 1)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(hashlib.sha256(archive.read('SYNTH00001.MAIN.png')).hexdigest(), self.red_hash)

    def assert_cleanup_keeps_result(self, job_id, execute):
        remove = ArchiveStage._remove_retired
        observed = []
        journal = self.pipeline.task_path(job_id) / 'task.json'

        def deny_cleanup(stage, retired, contents):
            marker = retired / OWNER
            observed.append((load_json(journal), marker))
            if os.name != 'nt':
                raise PermissionError('simulated marker sharing violation')
            # A real Windows read handle denies deletion of the owner marker.
            with marker.open('rb'):
                return remove(stage, retired, contents)

        with patch.object(ArchiveStage, '_remove_retired', deny_cleanup):
            task = execute()
        self.assert_zip(task)
        self.assertEqual(len(observed), 1)
        before_cleanup, marker = observed[0]
        self.assertEqual(before_cleanup['status'], 'packaged')
        self.assertEqual(before_cleanup['zip_files'], task['zip_files'])
        self.assertTrue(marker.is_file())
        self.assertIn('ZIP 已发布，暂存清理未完成', task['warning'])
        self.assertEqual(load_json(journal)['zip_files'], task['zip_files'])
        return task

    def legacy_zip_at_limit(self, delivery, source):
        delivery.mkdir()
        target = 'SYNTH00001.MAIN.png'
        entry = {'source': source.name, 'target': target, 'sha256': sha256(source), 'size': source.stat().st_size}
        package, = image_zip.write_archives([entry], delivery, lambda _: source)
        archive = delivery / 'ME42_ASIN_01.zip'
        (delivery / package['name']).rename(archive)
        cap = archive.stat().st_size + 1
        legacy_split = image_zip.split_entries
        return archive, patch.object(image_zip, 'split_entries', side_effect=lambda rows: legacy_split(rows, max_bytes=cap))

    def test_ordinary_zip_interruption_reclaims_partial_before_writing_directly(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'ordinary-write', delivery / 'ME42_ASIN_01.zip')
        self.assertFalse(delivery.exists())
        self.assertEqual(self.pipeline.task(plan['job_id'])['status'], 'package-failed')
        journal = self.pipeline.task_path(plan['job_id']) / 'organize-record.json'
        original = journal.read_bytes()
        stage = self.output / ('.building-zip-' + plan['job_id'])
        partial, = (stage / PAYLOAD).glob('*.partial')
        self.assertGreater(partial.stat().st_size, 50)
        self.retry_with_only_room_for_new_payload(plan['job_id'], stage)
        self.assertEqual(journal.read_bytes(), original)
        self.assertEqual(sha256(self.photos / 'Red-1.png'), self.red_hash)
        self.assertEqual(sha256(self.blue), self.blue_hash)

    def test_empty_unrecognized_delivery_is_not_moved(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        delivery.mkdir()
        before = delivery.stat()

        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organize-failed')
        self.assertIn('已变化或被占用', task['error'])
        self.assertEqual(sha256(self.red), self.red_hash)
        self.assertEqual(sha256(self.blue), self.blue_hash)
        self.assertFalse(self.pipeline.task_path(plan['job_id']).joinpath('organize-record.json').exists())
        self.assertEqual(before.st_ino, delivery.stat().st_ino)
        self.assertEqual(list(delivery.iterdir()), [])
        self.assertEqual(list(self.output.glob('.interrupted-zip-*')), [])

    def test_worker_preflight_rejects_a_replaced_original_without_creating_recovery_work(self):
        plan = self.plan()
        locked_execute = LegacyPipeline._execute_locked

        def replace_before_preflight(pipeline, approved, **kwargs):
            Image.new('RGB', (3, 2), 'green').save(self.red)
            return locked_execute(pipeline, approved, **kwargs)

        with (patch.object(LegacyPipeline, '_execute_locked', replace_before_preflight),
              patch('pipeline_v3.transition') as move):
            task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual((task['status'], task['recovery_status']), ('organize-failed', 'prepared'))
        self.assertIn('图片缺失或已改动', task['error'])
        move.assert_not_called()
        self.assertTrue(self.red.is_file())
        self.assertNotEqual(sha256(self.red), self.red_hash)
        self.assertIsNone(self.pipeline.pending_job(self.sid))
        self.sessions.require_recovered_sources([self.photos])

    def test_rename_preflight_without_a_move_does_not_attempt_rollback(self):
        plan = self.plan()
        with patch('pipeline_v3.transition', side_effect=OSError('synthetic preflight collision')) as move:
            task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual((task['status'], task['recovery_status']), ('organize-failed', 'prepared'))
        self.assertEqual([call.args[2] for call in move.call_args_list], ['new'])
        self.assertEqual(sha256(self.red), self.red_hash)
        self.sessions.require_recovered_sources([self.photos])

    def test_legacy_partial_recovers_and_foreign_data_is_preserved(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        name = 'ME42_ASIN_01.zip'
        self.stop_child(plan['preview_id'], 'ordinary-write', delivery / name)
        job = self.pipeline.task_path(plan['job_id'])
        task = self.pipeline.task(plan['job_id'])
        task['version'] = '3.4.6'
        durable_json(job / 'task.json', task)
        state = self.sessions.load(self.sid)
        folder, _ = image_zip.build(self.photos, package_order(state, plan['scope']), plan['mapping'], job / 'packages')
        internal = folder / 'images-001.zip'
        prefix = internal.read_bytes()[:50]
        delivery.mkdir()
        partial = delivery / (name + '.partial')
        partial.write_bytes(b'foreign file')
        failed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertEqual(partial.read_bytes(), b'foreign file')
        partial.write_bytes(b'')
        self.assertEqual(self.pipeline.retry_package(plan['job_id'], background=False)['status'], 'package-failed')
        self.assertTrue(partial.is_file())
        partial.write_bytes(b'PK')
        self.assertEqual(self.pipeline.retry_package(plan['job_id'], background=False)['status'], 'package-failed')
        self.assertEqual(partial.read_bytes(), b'PK')
        partial.write_bytes(prefix)
        self.assert_zip(self.pipeline.retry_package(plan['job_id'], background=False))
        self.assertEqual({p.name for p in delivery.iterdir()}, {name})
        retired, = self.output.glob('.interrupted-zip-*')
        self.assertEqual((retired / partial.name).read_bytes(), prefix)

    def retry_with_only_room_for_new_payload(self, job_id, stage):
        create = ArchiveStage._create

        def check_volume(new_stage):
            self.assertFalse(stage.exists(), 'obsolete canonical stage still uses the output volume')
            self.assertFalse(list(self.output.glob(stage.name + '-retired-*')))
            self.assertFalse((self.pipeline.task_path(job_id) / 'packages').exists(), 'retry made a full second internal ZIP set')
            return create(new_stage)

        with patch.object(ArchiveStage, '_create', check_volume):
            self.assert_zip(self.pipeline.retry_package(job_id, background=False))

    def test_ordinary_cleanup_can_resume_after_terminating_canonical_retirement(self):
        plan = self.plan()
        self.stop_child(plan['preview_id'], 'ordinary-write', 'ME42_ASIN_01.zip')
        stage = self.output / ('.building-zip-' + plan['job_id'])
        self.stop_child(plan['job_id'], 'cleanup-retired', stage)
        self.assertFalse(stage.exists())
        retired, = self.output.glob(stage.name + '-retired-*')
        self.assertTrue((retired / OWNER).is_file())
        self.assertTrue(list((retired / PAYLOAD).glob('*.partial')))
        self.retry_with_only_room_for_new_payload(plan['job_id'], stage)

    def test_managed_stage_unknown_and_modified_contents_are_kept(self):
        plan = self.plan()
        self.stop_child(plan['preview_id'], 'ordinary-write', 'ME42_ASIN_01.zip')
        stage = self.output / ('.building-zip-' + plan['job_id'])
        other = stage / PAYLOAD / 'foreign.txt'
        other.write_bytes(b'keep')
        self.assertEqual(self.pipeline.retry_package(plan['job_id'], background=False)['status'], 'package-failed')
        self.assertEqual(other.read_bytes(), b'keep')
        other.unlink()
        partial, = (stage / PAYLOAD).glob('*.partial')
        partial.write_bytes(b'unrelated bytes under the planned name')
        self.assertEqual(self.pipeline.retry_package(plan['job_id'], background=False)['status'], 'package-failed')
        self.assertEqual(partial.read_bytes(), b'unrelated bytes under the planned name')

    def test_reviewed_retry_reclaims_previous_partial_before_writing(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        self.stop_child(preview['preview_id'], 'reviewed-write', 'ME42_ASIN_01.zip')
        stale = self.output / ('.building-zip-reviewed-' + preview['preview_id'])
        self.assertTrue(list((stale / PAYLOAD).glob('*.partial')))
        new_preview = self.pipeline.preview_output(task['task_id'])
        create = ArchiveStage._create

        def check_volume(new_stage):
            self.assertFalse(stale.exists())
            self.assertFalse(list(self.output.glob(stale.name + '-retired-*')))
            return create(new_stage)

        with patch.object(ArchiveStage, '_create', check_volume):
            self.assert_zip(self.pipeline.pack_output(new_preview['preview_id'], background=False))

    def test_reviewed_new_images_keep_unverifiable_previous_partial(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        self.stop_child(preview['preview_id'], 'reviewed-write', 'ME42_ASIN_01.zip')
        stale = self.output / ('.building-zip-reviewed-' + preview['preview_id'])
        partial, = (stale / PAYLOAD).glob('*.partial')
        old_partial = partial.read_bytes()
        image = Path(task['images_dir']) / 'SYNTH00001.MAIN.png'
        Image.new('RGB', (3, 2), (90, 30, 12)).save(image)
        self.red_hash = sha256(image)
        new_preview = self.pipeline.preview_output(task['task_id'])
        retried = self.pipeline.pack_output(new_preview['preview_id'], background=False)
        self.assert_zip(retried)
        self.assertIn('暂存未能核验', retried['warning'])
        self.assertEqual(partial.read_bytes(), old_partial)

    def test_ordinary_publication_interrupted_before_journal_does_not_replace_zip(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        archive, = delivery.glob('*.zip')
        original = archive.stat()
        self.assert_zip(self.pipeline.retry_package(plan['job_id'], background=False))
        self.assertEqual(archive.stat().st_ino, original.st_ino)
        self.assertEqual(archive.stat().st_mtime_ns, original.st_mtime_ns)

    def test_earlier_scoped_retry_interrupted_after_newer_organize_can_retry_again(self):
        red = self.plan()
        with patch.object(ArchiveStage, 'build', side_effect=OSError('synthetic output failure')):
            failed = self.pipeline.start(red['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        blue = self.pipeline.prepare(self.sid, 'organize', scope={'mode':'colors', 'colors':['Blue']})
        newest = self.pipeline.start(blue['preview_id'], background=False)
        self.assertEqual(newest['status'], 'organized')
        self.stop_child(red['job_id'], 'before-ordinary-retry-publication', red['delivery_root'])
        draft = self.sessions.file(self.sid)
        revision = load_json(draft)['revision']
        recovered = self.pipeline.task(red['job_id'])
        self.assertEqual(recovered['status'], 'package-failed', recovered)
        self.assertEqual(recovered['recovery_status'], 'applied')
        self.assertEqual(recovered['revision_after'], failed['revision_after'])
        self.assertIsNone(self.pipeline.pending_job(self.sid))
        self.assert_zip(self.pipeline.retry_package(red['job_id'], background=False))
        state = self.sessions.load(self.sid)
        self.assertEqual(state['last_job'], newest['task_id'])
        self.assertEqual(state['revision'], revision)
        self.assertEqual(sha256(self.photos / 'Red-1.png'), self.red_hash)
        self.assertEqual(sha256(self.photos / 'Blue-1.png'), self.blue_hash)

    def test_scoped_file_recovery_preserves_newer_slot_assignments(self):
        plan = self.plan('organize')
        self.stop_child(plan['preview_id'], 'during-ordinary-move', self.red)
        self.assertFalse(self.red.exists())
        state = self.sessions.load(self.sid)
        rows = [{**row, 'color':'Red', 'position':2 if row['color'] == 'Red' else 1} for row in state['files']]
        edited = self.sessions.update(self.sid, {'revision':state['revision'], 'layout':rows})
        restored = self.pipeline.undo(plan['job_id'])
        self.assertEqual(restored['revision'], edited['revision'] + 1)
        self.assertEqual(restored['files'], edited['files'])
        self.assertEqual(sha256(self.red), self.red_hash)
        self.assertEqual(sha256(self.blue), self.blue_hash)
        self.assertEqual(self.pipeline.task(plan['job_id'])['status'], 'undone')
        self.assertFalse(list(self.photos.glob('*.tmp')))

    def test_published_zip_and_images_are_recovered_without_originals_or_mapping(self):
        for mode in ('package', 'images'):
            with self.subTest(mode=mode):
                mapping = self.output.parent / ('temporary-' + mode + '.json')
                durable_json(mapping, {'Red': ['SYNTH00001']})
                plan = self.pipeline.prepare(self.sid, mode, scope={'mode':'colors', 'colors':['Red']},
                                             mapping_path=mapping, mapping_override={'Red':['SYNTH00001']})
                delivery = Path(plan['delivery_root'])
                self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
                job = self.pipeline.task_path(plan['job_id'])
                suffix = 'zip' if mode == 'package' else 'images'
                receipt = job / ('ordinary-' + suffix + '-receipt.json')
                self.assertTrue(receipt.is_file())
                stage = self.output / (('.building-zip-' if mode == 'package' else '.building-images-') + plan['job_id'])
                unverified = stage / PAYLOAD
                unverified.mkdir()
                if mode == 'images':
                    unverified = unverified / 'ASIN图片'
                    unverified.mkdir()
                    name = 'SYNTH00001.MAIN.png'
                    payload = delivery / 'ASIN图片' / name
                    self.assertTrue((job / 'images-generated.json').is_file())
                else:
                    name = 'ME42_ASIN_01.zip'
                    payload = delivery / name
                partial = unverified / (name + '.partial')
                partial.write_bytes(b'unrelated partial')
                before = payload.stat().st_ino, payload.stat().st_mtime_ns, sha256(payload)
                state = self.sessions.load(self.sid)
                rows = [{**row, 'position':2 if row['color'] == 'Red' else row['position']} for row in state['files']]
                self.sessions.update(self.sid, {'revision':state['revision'], 'layout':rows})
                mapping.unlink()
                photo = self.photos / 'Red-1.png'
                parked = self.output.parent / ('parked-' + mode + '.png')
                photo.rename(parked)
                recovered = Pipeline(Sessions(self.workspace)).task(plan['job_id'])
                self.assertEqual(recovered['status'], 'packaged' if mode == 'package' else 'images-ready', recovered)
                self.assertEqual((payload.stat().st_ino, payload.stat().st_mtime_ns, sha256(payload)), before)
                self.assertEqual(partial.read_bytes(), b'unrelated partial')
                self.assertFalse(photo.exists())
                parked.rename(photo)
                reopened = self.sessions.load(self.sid)
                self.sessions.update(self.sid, {'revision':reopened['revision'], 'layout':[
                    {**row, 'position':1 if row['color'] == 'Red' else row['position']} for row in reopened['files']
                ]})

    def test_zip_receipt_rejects_a_different_directory_with_identical_files(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        original = delivery.with_name('original delivery')
        delivery.rename(original)
        shutil.copytree(original, delivery)
        self.assertNotEqual(delivery.stat().st_ino, original.stat().st_ino)
        archive, = delivery.glob('*.zip')
        digest = sha256(archive)
        job_id = plan['job_id']
        self.assertEqual(self.pipeline.task(job_id)['status'], 'package-failed')
        self.assertEqual(self.pipeline.retry_package(job_id, background=False)['status'], 'package-failed')
        self.assertEqual(sha256(archive), digest)
        self.assertEqual(sha256(original / archive.name), digest)

    def test_ordinary_publication_survives_locked_owner_marker(self):
        plan = self.plan()
        self.assert_cleanup_keeps_result(plan['job_id'], lambda: self.pipeline.start(plan['preview_id'], background=False))

    def test_ordinary_adoption_survives_locked_owner_marker(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        self.assert_cleanup_keeps_result(plan['job_id'], lambda: self.pipeline.retry_package(plan['job_id'], background=False))

    def test_completed_ordinary_cleanup_recovers_full_duplicate_after_child_exit(self):
        plan = self.plan()
        job_id = plan['job_id']
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        stage = self.output / ('.building-zip-' + job_id)
        shutil.copytree(delivery, stage / PAYLOAD)  # A verified prior publication left a full staged duplicate.
        self.stop_child(job_id, 'after-adoption-journal', delivery)
        journal = self.pipeline.task_path(job_id) / 'task.json'
        self.assert_zip(load_json(journal))
        self.assertTrue(list((stage / PAYLOAD).glob('*.zip')))
        recovered = self.pipeline.task(job_id)
        self.assert_zip(recovered)
        self.assertFalse(stage.exists())
        self.assertFalse(any('cleanup' in key for key in recovered))

    def test_public_zip_cleanup_keeps_staged_member_bytes_with_a_new_archive_comment(self):
        plan = self.plan()
        job_id = plan['job_id']
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        stage = self.output / ('.building-zip-' + job_id)
        shutil.copytree(delivery, stage / PAYLOAD)
        self.stop_child(job_id, 'after-adoption-journal', delivery)
        staged, = (stage / PAYLOAD).glob('*.zip')
        original, = delivery.glob('*.zip')
        public_hash = sha256(original)
        with ZipFile(staged, 'a') as archive:
            archive.comment = b'synthetic local annotation'
        changed = staged.read_bytes()
        recovered = self.pipeline.task(job_id)
        self.assert_zip(recovered)
        retained = [p for folder in self.output.glob(stage.name + '*') for p in folder.rglob(staged.name)]
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0].read_bytes(), changed)
        self.assertEqual(sha256(original), public_hash)
        self.assertIn('暂存清理未完成', recovered['warning'])


    def test_ordinary_status_recovery_serializes_against_cli_retry(self):
        plan = self.plan()
        self.stop_child(plan['preview_id'], 'before-ordinary-publication', plan['delivery_root'])
        self.assert_cli_waits_for_recovery_cas(plan['job_id'], 'ordinary')

    def test_scoped_counts_are_final_before_a_failed_worker_exits(self):
        extra_names = {'Red (2).png', 'Blue (2).png'}
        for name in extra_names:
            Image.new('RGB', (3, 2), (30, 80, 110)).save(self.photos / name)
        state = self.sessions.open_root(self.photos)
        for row in state['files']:
            if Path(row['source_path']).name in extra_names:
                row['position'] = None
        self.sessions.persist(state)
        self.sid = state['session_id']
        plan = self.plan()
        journal = self.pipeline.task_path(plan['job_id']) / 'task.json'
        execute = LegacyPipeline._execute_locked
        observed = {}

        def read_at_worker_boundary(pipeline, confirmed, **kwargs):
            observed['running'] = load_json(journal)
            result = execute(pipeline, confirmed, **kwargs)
            observed['failed'] = load_json(journal)
            return result

        with (
            patch.object(LegacyPipeline, '_execute_locked', read_at_worker_boundary),
            patch.object(ArchiveStage, 'build', side_effect=OSError('synthetic output failure')),
        ):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(observed['running']['status'], 'running')
        self.assertEqual(observed['failed']['status'], 'package-failed')
        for task in observed.values():
            self.assertEqual((task['selected_images'], task['extra_images']), (1, 1))
        self.assertEqual(failed, observed['failed'])
        self.assert_zip(self.pipeline.retry_package(plan['job_id'], background=False))

    def test_slot_status_recovery_serializes_against_cli_retry(self):
        plan = self.pipeline.exports.prepare(self.sid, 'package', colors=['Red'], slots=['MAIN'])
        self.stop_child(plan['preview_id'], 'before-ordinary-publication', plan['delivery_root'])
        self.assert_cli_waits_for_recovery_cas(plan['job_id'], 'slot')

    def test_reviewed_status_recovery_serializes_against_cli_repackage(self):
        task = self.run_plan('images')
        first = self.pipeline.preview_output(task['task_id'])
        second = self.pipeline.preview_output(task['task_id'])
        first_output = Path(task['delivery_root']) / ('ZIP-' + first['preview_id'][:12])
        self.stop_child(first['preview_id'], 'before-reviewed-publication', first_output)
        packaged = self.assert_cli_waits_for_recovery_cas(task['task_id'], 'reviewed', second['preview_id'])
        self.assertEqual(packaged['pack_preview_id'], second['preview_id'])
        self.assertFalse(first_output.exists())

    def test_same_preview_two_processes_publish_one_immutable_job(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.assert_cli_waits_for_recovery_cas(job_id, 'start', plan['preview_id'])
        job = self.pipeline.task_path(job_id)
        captured = self.workspace / 'rendezvous' / 'immutable-confirmation'
        self.assertEqual((job / 'input-order-v3.json').read_bytes(), captured.read_bytes())
        session = self.sessions.load(self.sid)
        self.assertEqual(session['history'], [job_id])
        replay = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'run',
             '--workspace', str(self.workspace), '--preview-id', plan['preview_id']],
            capture_output=True, encoding='utf-8', timeout=15, check=False,
        )
        self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
        result = json.loads(replay.stdout)
        self.assertEqual((result['task_id'], result['status']), (job_id, 'packaged'))
        self.assertEqual((job / 'input-order-v3.json').read_bytes(), captured.read_bytes())

    def test_completed_cleanup_adopts_historical_owner_marker_without_a_checkpoint(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.stop_child(plan['preview_id'], 'after-ordinary-journal', plan['delivery_root'])
        sidecar, = self.pipeline.task_path(job_id).glob('zip-cleanup-*.json')
        sidecar.unlink()
        stale = self.output / ('.building-zip-' + job_id)
        self.assertTrue((stale / OWNER).is_file())
        self.assert_zip(self.pipeline.task(job_id))
        self.assertFalse(stale.exists())

    def test_completed_cleanup_preserves_foreign_stage_without_rescanning_on_polls(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.stop_child(plan['preview_id'], 'after-ordinary-journal', plan['delivery_root'])
        stray = self.output / ('.building-zip-' + job_id) / 'unknown.txt'
        stray.write_bytes(b'keep')
        first = self.pipeline.task(job_id)
        self.assert_zip(first)
        self.assertIn('暂存清理未完成', first['warning'])
        with patch.object(ArchiveStage, '_inspect', side_effect=AssertionError('poll inspected preserved stage again')):
            self.assert_zip(self.pipeline.task(job_id))
        self.assertEqual(stray.read_bytes(), b'keep')

    def test_completed_cleanup_preserves_verified_duplicate_if_public_zip_disappeared(self):
        plan = self.plan()
        job_id = plan['job_id']
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'after-ordinary-publication', delivery)
        stage = self.output / ('.building-zip-' + job_id)
        shutil.copytree(delivery, stage / PAYLOAD)
        self.stop_child(job_id, 'after-adoption-journal', delivery)
        published, = delivery.glob('*.zip')
        published.unlink()
        recovered = self.pipeline.task(job_id)
        self.assertEqual(recovered['status'], 'packaged')
        self.assertEqual(recovered['zip_files'], [str(published)])
        self.assertTrue((stage / PAYLOAD / published.name).is_file())

    def test_ordinary_retry_adopts_legacy_zip_between_seekable_and_append_only_limits(self):
        plan = self.plan()
        with patch.object(self.pipeline, '_package', side_effect=OSError('interrupted legacy publication')):
            task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed')
        task['version'] = '3.4.7'
        durable_json(self.pipeline.task_path(task['task_id']) / 'task.json', task)
        archive, capped = self.legacy_zip_at_limit(Path(plan['delivery_root']), self.photos / 'Red-1.png')
        original = archive.stat()
        with capped:
            self.assert_zip(self.pipeline.retry_package(task['task_id'], background=False))
        self.assertEqual(archive.stat().st_ino, original.st_ino)
        self.assertEqual(archive.stat().st_mtime_ns, original.st_mtime_ns)

    def test_ordinary_zip_rejects_modified_staging_before_publication_and_on_retry(self):
        plan = self.plan()
        original = self.pipeline._record_ordinary_delivery
        changed = []

        def sync_receipt(task, delivery, directory, **details):
            original(task, delivery, directory, **details)
            target, = directory.glob('*.zip')
            with ZipFile(target, 'a') as package:
                package.comment = b'external annotation'
            changed.append((target, target.read_bytes()))

        with patch.object(self.pipeline, '_record_ordinary_delivery', side_effect=sync_receipt):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertFalse(Path(plan['delivery_root']).exists())
        staged, saved = changed[0]
        retry = self.pipeline.retry_package(failed['task_id'], background=False)
        self.assertEqual(retry['status'], 'package-failed', retry)
        self.assertEqual(staged.read_bytes(), saved)
        staged.rename(self.output / 'external.zip')
        self.assert_zip(self.pipeline.retry_package(failed['task_id'], background=False))

    def test_reviewed_zip_rechecks_staging_after_saving_the_publication_receipt(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        pid = preview['preview_id']
        _, stage_plan = self.pipeline._reviewed_stage(task, pid)
        changed = []

        def sync_receipt(path, value):
            durable_json(path, value)
            if path.name == 'pack-' + pid + '.json':
                staged, = stage_plan.payload.glob('*.zip')
                with ZipFile(staged, 'a') as archive:
                    archive.comment = b'external annotation'
                changed.append((staged, staged.read_bytes()))

        with patch('pipeline_v32.durable_json', side_effect=sync_receipt):
            failed = self.pipeline.pack_output(pid, background=False)
        self.assertEqual(failed['status'], 'review-pack-failed', failed)
        self.assertFalse(self.pipeline._reviewed_destination(task, pid).exists())
        self.assertEqual(changed[0][0].read_bytes(), changed[0][1])
        fresh = self.pipeline.preview_output(task['task_id'])
        self.assert_zip(self.pipeline.pack_output(fresh['preview_id'], background=False))

    def test_ordinary_retries_verified_stage_without_rebuilding(self):
        plan = self.plan()
        delivery = Path(plan['delivery_root'])
        self.stop_child(plan['preview_id'], 'before-ordinary-publication', delivery)
        self.assertFalse(delivery.exists())
        stage = self.output / ('.building-zip-' + plan['job_id'])
        archive, = (stage / PAYLOAD).glob('*.zip')
        original_id = archive.stat().st_ino
        with patch('archive_stage.write_batch', side_effect=AssertionError('verified ZIP was rebuilt')):
            task = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assert_zip(task)
        self.assertEqual(Path(task['zip_files'][0]).stat().st_ino, original_id)
        self.assertFalse(stage.exists())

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

    def test_reviewed_publication_survives_locked_owner_marker(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])

        def publish():
            return self.pipeline.pack_output(preview['preview_id'], background=False)

        packaged = self.assert_cleanup_keeps_result(task['task_id'], publish)
        self.assertEqual(publish()['zip_files'], packaged['zip_files'])
        self.assertEqual(list(Path(task['delivery_root']).glob('ZIP-*')), [Path(packaged['zip_output'])])

    def test_reviewed_adoption_survives_locked_owner_marker(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-publication', folder)
        self.assert_cleanup_keeps_result(task['task_id'], lambda: self.pipeline.task(task['task_id']))

    def test_completed_reviewed_slot_cleanup_reopens_after_child_exit(self):
        plan = self.pipeline.exports.prepare(self.sid, 'images', colors=['Red'], slots=['MAIN'])
        task = self.pipeline.start(plan['preview_id'], background=False)
        job_id = task['task_id']
        preview = self.pipeline.preview_output(job_id)
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-claim', folder)
        stage = self.output / ('.building-zip-reviewed-' + preview['preview_id'])
        journal = self.pipeline.task_path(job_id) / 'task.json'
        self.assert_zip(load_json(journal))
        self.assertTrue((stage / OWNER).is_file())
        recovered = self.pipeline.task(job_id)
        self.assert_zip(recovered)
        self.assertFalse(stage.exists())

    def test_newer_review_keeps_old_cleanup_discoverable_while_claim_is_busy(self):
        task = self.run_plan('images')
        job_id = task['task_id']
        preview = self.pipeline.preview_output(job_id)
        destination = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-journal', destination)
        stale = self.output / ('.building-zip-reviewed-' + preview['preview_id'])
        sidecar, = self.pipeline.task_path(job_id).glob('zip-cleanup-reviewed-*.json')
        with cleanup_claim(sidecar.with_suffix('.lock')) as claimed:
            self.assertTrue(claimed)
            newer = self.pipeline.preview_output(job_id)
            packaged = self.pipeline.pack_output(newer['preview_id'], background=False)
            self.assert_zip(packaged)
            self.assertTrue((stale / OWNER).is_file())
        reopened = self.pipeline.task(job_id)
        self.assert_zip(reopened)
        self.assertEqual(reopened['zip_files'], packaged['zip_files'])
        self.assertTrue(list(destination.glob('*.zip')))
        self.assertFalse(stale.exists())

    def test_completed_cleanup_retries_transient_marker_lock_and_clears_only_its_warning(self):
        plan = self.plan()
        job_id = plan['job_id']
        task = self.assert_cleanup_keeps_result(job_id, lambda: self.pipeline.start(plan['preview_id'], background=False))
        self.pipeline._record_output_warning(task, '保留另一条提醒')
        with patch('pipeline_v32.time.monotonic', return_value=time.monotonic() + 60):
            recovered = self.pipeline.task(job_id)
        self.assert_zip(recovered)
        self.assertEqual(recovered['warning'], '保留另一条提醒')
        self.assertFalse(list(self.output.glob('.building-zip-*')))

    def test_reviewed_recovery_keeps_undo_finished_during_cleanup(self):
        task = self.run_plan('images')
        job_id = task['task_id']
        preview = self.pipeline.preview_output(job_id)
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-publication', folder)
        cleanup = self.pipeline._cleanup_published_zip

        def finish_undo(recovered, stage):
            self.pipeline.undo(job_id)
            return cleanup(recovered, stage)

        with patch.object(self.pipeline, '_cleanup_published_zip', side_effect=finish_undo):
            recovered = self.pipeline.task(job_id)
        self.assert_zip(recovered)
        self.assertEqual(recovered['naming_undo_status'], 'undone')
        self.assertIsNone(self.pipeline.session_batch_links(self.sid)['pending_job'])
        self.assertEqual(sha256(self.red), self.red_hash)

    def test_stale_reviewed_recovery_cannot_overwrite_another_readers_undo(self):
        task = self.run_plan('images')
        job_id = task['task_id']
        preview = self.pipeline.preview_output(job_id)
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-publication', folder)
        recover = self.pipeline._recover_reviewed_output

        def let_another_reader_finish(candidate):
            stage = recover(candidate)
            with patch.object(self.pipeline, '_recover_reviewed_output', wraps=recover):
                self.assert_zip(self.pipeline.task(job_id))
            self.pipeline.undo(job_id)
            return stage

        with patch.object(self.pipeline, '_recover_reviewed_output', side_effect=let_another_reader_finish):
            recovered = self.pipeline.task(job_id)
        self.assert_zip(recovered)
        self.assertEqual(recovered['naming_undo_status'], 'undone')
        self.assertIsNone(self.pipeline.session_batch_links(self.sid)['pending_job'])

    def test_cleanup_warning_preserves_a_newer_review_journal(self):
        task = self.run_plan('images')
        job_id = task['task_id']
        preview = self.pipeline.preview_output(job_id)
        newer = self.pipeline.preview_output(job_id)
        journal = self.pipeline.task_path(job_id) / 'task.json'
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-journal', folder)

        workers = []

        def delay_cleanup(stage, retired, contents):
            with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
                accepted = self.pipeline.pack_output(newer['preview_id'])
            self.assertEqual(accepted['status'], 'running')
            self.assertEqual(accepted['pack_preview_id'], newer['preview_id'])
            raise PermissionError('marker still in use')

        with patch.object(ArchiveStage, '_remove_retired', delay_cleanup):
            self.pipeline.task(job_id)
        recorded = load_json(journal)
        self.assertEqual(recorded['status'], 'running')
        self.assertEqual(recorded['pack_preview_id'], newer['preview_id'])
        self.assertNotIn('warning', recorded)
        worker, = workers
        worker.run()
        self.assert_zip(self.pipeline.task(job_id))

    def test_reviewed_recovery_waits_for_transient_zip_and_receipt_reads(self):
        task = self.run_plan('images')
        job_id = task['task_id']
        first = self.pipeline.preview_output(job_id)
        previous = self.pipeline.pack_output(first['preview_id'], background=False)
        image = Path(task['images_dir']) / 'SYNTH00001.MAIN.png'
        Image.new('RGB', (3, 2), 'blue').save(image)
        second = self.pipeline.preview_output(job_id)
        token = second['preview_id']
        delivery = Path(task['delivery_root']) / ('ZIP-' + token[:12])
        self.stop_child(token, 'after-reviewed-publication', delivery)
        journal = self.pipeline.task_path(job_id) / 'task.json'
        receipt = journal.with_name('pack-' + token + '.json')
        archive, = delivery.glob('*.zip')
        before = archive.stat().st_ino, archive.stat().st_mtime_ns, sha256(archive)
        original_receipt = receipt.read_bytes()
        pending = journal.read_bytes()
        other = Pipeline(Sessions(self.workspace))

        for locked, owner, opener in ((archive, archive_stage, 'open_stable_reader'), (receipt, Path, 'open')):
            with self.subTest(locked=locked.name):
                read = getattr(owner, opener)

                def deny_read(path, *args, **kwargs):
                    if path == locked:
                        raise PermissionError('synthetic review sharing violation')
                    return read(path, *args, **kwargs)

                with patch.object(owner, opener, deny_read):
                    status = other.task(job_id)
                    self.assertEqual((status['status'], status['stage']), ('running', 'reviewed-packaging'))
                    self.assertEqual(status['pack_preview_id'], token)
                    self.assertEqual(status['zip_files'], previous['zip_files'])
                    self.assertEqual(other.pack_output(token, background=False), status)
                    replay = other.pack_output(first['preview_id'], background=False)
                    self.assertEqual(replay['zip_files'], previous['zip_files'])
                    self.assertEqual(journal.read_bytes(), pending)

        recovered = other.pack_output(token, background=False)
        self.assertEqual(recovered['status'], 'packaged')
        self.assertEqual(recovered['zip_files'], [str(archive)])
        self.assertEqual(other.task(job_id), recovered)
        self.assertEqual((archive.stat().st_ino, archive.stat().st_mtime_ns, sha256(archive)), before)
        self.assertEqual(receipt.read_bytes(), original_receipt)
        self.assertEqual(other.pack_output(first['preview_id'], background=False)['zip_files'], previous['zip_files'])

    def test_legacy_download_accepts_seekable_zip_at_the_descriptor_boundary(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        source = Path(task['images_dir']) / 'SYNTH00001.MAIN.png'
        archive, capped = self.legacy_zip_at_limit(folder, source)
        # An original receipt has no archive checksums, only the approved images.
        self.assertNotIn('packages', preview)
        with capped:
            entries = list(preview['files'].values())
            with self.assertRaises(image_zip.InputError):
                split_entries(entries)
            self.assertEqual(image_zip.split_entries(entries), [entries])
            selected, verification = DownloadHandler.zip_package(task, folder, preview, 0)
        self.assertEqual(selected, archive)
        self.assertEqual(verification['bytes'], archive.stat().st_size)
        self.assertEqual(verification['sha256'], sha256(archive))
        with ZipFile(selected) as package:
            self.assertEqual(package.read(source.name), source.read_bytes())

    def test_reviewed_recovery_adopts_legacy_zip_between_seekable_and_append_only_limits(self):
        task = self.run_plan('images')
        preview = self.pipeline.preview_output(task['task_id'])
        token = preview['preview_id']
        folder = Path(task['delivery_root']) / ('ZIP-' + token[:12])
        task.update(version='3.4.7', status='running', stage='reviewed-packaging', pack_preview_id=token, worker_pid=0)
        durable_json(self.pipeline.task_path(task['task_id']) / 'task.json', task)
        archive, capped = self.legacy_zip_at_limit(folder, Path(task['images_dir']) / 'SYNTH00001.MAIN.png')
        original = archive.stat()
        with capped:
            self.assert_zip(self.pipeline.task(task['task_id']))
        self.assertEqual(archive.stat().st_ino, original.st_ino)
        self.assertEqual(archive.stat().st_mtime_ns, original.st_mtime_ns)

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

    def test_reviewed_recovery_reports_a_corrupt_compressed_replacement(self):
        task = self.run_plan('images')
        prior = self.pipeline.pack_output(self.pipeline.preview_output(task['task_id'])['preview_id'], background=False)
        preview = self.pipeline.preview_output(task['task_id'])
        folder = Path(task['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
        self.stop_child(preview['preview_id'], 'after-reviewed-publication', folder)
        archive, = folder.glob('*.zip')
        target = 'SYNTH00001.MAIN.png'
        with ZipFile(archive, 'w', compression=ZIP_DEFLATED) as compressed:
            compressed.writestr(target, (Path(task['images_dir']) / target).read_bytes())
            member = compressed.getinfo(target)
        with archive.open('r+b') as stream:
            stream.seek(member.header_offset + 30 + len(target.encode('utf-8')))
            stream.write(b'\xff' * member.compress_size)
        corrupted = archive.read_bytes()
        recovered = self.pipeline.task(task['task_id'])
        self.assertEqual(recovered['status'], 'review-pack-failed')
        self.assertEqual(recovered['zip_files'], prior['zip_files'])
        self.assertEqual(archive.read_bytes(), corrupted)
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
        self.assertIsNone(self.pipeline.session_batch_links(self.sid)['pending_job'])
        with self.assertRaises(image_zip.InputError):
            self.pipeline.undo(job)
        self.assertEqual(self.sessions.load(self.sid)['revision'], state['revision'])
        self.assertEqual(sha256(self.red), self.red_hash)
        self.assertEqual(self.pipeline.task(job)['naming_undo_status'], 'undone')


class ArchiveLimitTests(unittest.TestCase):
    def test_append_only_descriptor_is_in_strict_byte_limit(self):
        name = 'SYNTH00001.MAIN.png'
        maximum = image_zip.MAX_BYTES - 22 - 76 - 2 * len(name) - DESCRIPTOR_BYTES
        row = {'target': name, 'source': 'test.png', 'size': maximum - 1}
        self.assertEqual(split_entries([row]), [[row]])
        with self.assertRaises(image_zip.InputError):
            split_entries([{**row, 'size': maximum}])

    def test_append_only_archives_still_limit_1000_members(self):
        rows = [{'target': f'{index:010d}.MAIN.png', 'source': f'{index}.png', 'size': 5}
                for index in range(1001)]
        self.assertEqual([len(batch) for batch in split_entries(rows)], [1000, 1])


if __name__ == '__main__':
    unittest.main()
