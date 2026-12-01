"""Exercise ordinary output and reviewed confirmation recovery with synthetic images."""
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from archive_stage import AppendOnly, ImageStage, OWNER, PAYLOAD, write_batch
from catalog_v31 import Reports
import export_v33
from export_v33 import PARTIAL_RECEIPT, STAGE_OWNER, STAGE_PAYLOAD
from image_zip import InputError, load_json, sha256
from pipeline_v31 import Pipeline as LegacyPipeline
from pipeline_v3 import process_alive
from rename_files import durable_json
from pipeline_v34 import Pipeline
from session_v34 import Sessions


WORKER = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, preview_id, boundary, destination = sys.argv[1:]
sys.path.insert(0, scripts)

import archive_stage
import pipeline_v32
from archive_stage import AppendOnly
from pipeline_v34 import Pipeline
from session_v34 import Sessions

destination = Path(destination)
pipeline = Pipeline(Sessions(workspace))
save, rename = pipeline_v32.durable_json, Path.rename

def stop_before_packaging_journal(path, value):
    if path.name == 'task.json' and value.get('stage') == 'packaging' and value.get('export_signature'):
        os._exit(73)
    return save(path, value)

def stop_during_image_copy(source, target, entry):
    partial = target.with_name(target.name + '.partial')
    with partial.open('xb') as stream:
        stream.write(Path(source).read_bytes()[:17])
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(73)

def stop_before_image_stage_creation(path, target):
    if target.name.startswith('.building-images-'):
        os._exit(73)
    return rename(path, target)

def stop_after_images_publication(path, target):
    result = rename(path, target)
    if target == destination:
        os._exit(73)
    return result

def stop_after_images_journal(task, stage):
    assert task['status'] == 'images-ready'
    os._exit(73)

write = AppendOnly.write

def stop_during_slot_zip(stream, data):
    written = write(stream, data)
    if stream.tell() >= 64:
        stream.flush()
        os._exit(73)
    return written

def stop_during_slot_image(source, stream, **kwargs):
    stream.write(source.read(17))
    stream.flush()
    os.fsync(stream.fileno())
    os._exit(73)

def stop_before_partial_data(*args, **kwargs):
    os._exit(73)

def stop_during_short_slot_zip(stream, data):
    write(stream, data[:8])
    stream.flush()
    os._exit(73)

def stop_before_win_partial_placement(path, target):
    if path.name == 'unpublished' and target.name.endswith('.partial'):
        os._exit(73)
    return rename(path, target)

def stop_before_posix_partial_placement(source, target):
    os._exit(73)

fault = {
    'before-packaging-journal': patch.object(pipeline_v32, 'durable_json', stop_before_packaging_journal),
    'during-image-copy': patch.object(pipeline_v32, 'copy_verified', stop_during_image_copy),
    'before-image-stage': patch.object(Path, 'rename', stop_before_image_stage_creation),
    'after-image-publication': patch.object(Path, 'rename', stop_after_images_publication),
    'after-legacy-image-publication': patch.object(Path, 'rename', stop_after_images_publication),
    'after-image-journal': patch.object(pipeline, '_resume_images_cleanup', stop_after_images_journal),
    'during-slot-image': patch.object(archive_stage, 'copyfileobj', stop_during_slot_image),
    'during-slot-zip': patch.object(AppendOnly, 'write', stop_during_slot_zip),
    'before-slot-zip-data': patch.object(archive_stage, 'write_batch', stop_before_partial_data),
    'before-slot-image-data': patch.object(archive_stage, 'copyfileobj', stop_before_partial_data),
    'during-short-slot-zip': patch.object(AppendOnly, 'write', stop_during_short_slot_zip),
    'before-slot-partial-placement': (patch.object(Path, 'rename', stop_before_win_partial_placement)
                                      if os.name == 'nt' else patch.object(archive_stage, 'link', stop_before_posix_partial_placement)),
}[boundary]
with fault:
    if boundary == 'after-legacy-image-publication':
        pipeline.retry_package(preview_id, background=False)
    else:
        pipeline.start(preview_id, background=False)
raise AssertionError('Worker did not reach the requested fault boundary')
"""

class OutputRecoveryEdgesTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='image-orderer-output-edge-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workspace, self.output = self.root / 'workspace', self.root / 'output'
        self.photos = self.root / 'ME42 photos'
        self.output.mkdir()
        self.photos.mkdir()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.root / 'coordination')))
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        report = self.root / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.original = self.photos / 'Red (7).png'
        Image.new('RGB', (11, 7), 'red').save(self.original)
        self.red_hash = sha256(self.original)
        self.sid = self.sessions.open_root(self.photos)['session_id']

    def plan(self, action='images'):
        return self.pipeline.prepare(self.sid, action, scope={'mode': 'colors', 'colors': ['Red']},
                                     output_root=self.output)

    def hard_exit(self, plan, boundary, *, retry=False, destination=None):
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', WORKER, str(SCRIPTS), str(self.workspace),
             plan['job_id'] if retry else plan['preview_id'], boundary, str(destination or plan['delivery_root'])],
            capture_output=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, 73, process.stdout + process.stderr)

    def stage(self, job_id):
        return self.output / (ImageStage.stage_prefix + job_id)

    def assert_no_stage(self, job_id):
        self.assertFalse(list(self.output.glob(self.stage(job_id).name + '*')))

    def test_retry_rebuilds_signature_even_after_display_preferences_advance_revision(self):
        plan = self.plan('package')
        self.hard_exit(plan, 'before-packaging-journal')
        job_id = plan['job_id']
        job = self.pipeline.task_path(job_id)
        saved = load_json(job / 'task.json')
        self.assertEqual(saved['status'], 'organized')
        self.assertNotIn('export_signature', saved)
        self.assertEqual(self.pipeline.task(job_id)['status'], 'package-failed')
        organized = self.photos / 'Red-1.png'
        identity_before = organized.stat().st_ino

        state = self.sessions.load(self.sid)
        updated = self.sessions.update(self.sid, {'revision': state['revision'], 'layout': state['files'],
                                                  'display': 'slots', 'drag_behavior': 'swap'})
        self.assertGreater(updated['revision'], saved['revision_after'])
        self.assertEqual(self.pipeline.session_batch_links(self.sid)['retry_job'], job_id)
        result = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(result['status'], 'packaged', result)
        self.assertTrue(result['export_signature'])
        self.assertEqual(organized.stat().st_ino, identity_before)
        latest = self.sessions.load(self.sid)
        self.assertEqual((latest['display'], latest['drag_behavior']), ('slots', 'swap'))

    def test_retry_without_signature_rejects_a_changed_slot(self):
        plan = self.plan('package')
        self.hard_exit(plan, 'before-packaging-journal')
        job_id = plan['job_id']
        self.assertEqual(self.pipeline.task(job_id)['status'], 'package-failed')
        state = self.sessions.load(self.sid)
        rows = [{**row, 'position': 2} for row in state['files']]
        self.sessions.update(self.sid, {'revision': state['revision'], 'layout': rows})
        self.assertIsNone(self.pipeline.session_batch_links(self.sid)['retry_job'])
        with self.assertRaisesRegex(InputError, '位置、命名或映射已变化'):
            self.pipeline.retry_package(job_id, background=False)
        self.assertFalse(Path(plan['delivery_root']).exists())

    def test_failed_retry_thread_releases_the_batch_for_current_and_legacy_output(self):
        for batch_pipeline in (self.pipeline, LegacyPipeline(self.sessions)):
            with self.subTest(version=type(batch_pipeline).__module__):
                plan = batch_pipeline.prepare(self.sid, 'images', output_root=self.output)
                with patch('pipeline_v32.copy_verified' if batch_pipeline is self.pipeline else 'pipeline_v31.copy_verified',
                           side_effect=OSError('initial copy failure')):
                    failed = batch_pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed')
                job_id = failed['task_id']
                with patch('threading.Thread.start', side_effect=RuntimeError('synthetic retry startup failure')):
                    rejected = self.pipeline.retry_package(job_id)
                self.assertEqual(rejected['status'], 'package-failed')
                self.assertIn('synthetic retry startup failure', rejected['error'])
                self.assertFalse(self.sessions.busy)
                self.assertFalse(self.pipeline.running_roots)
                completed = self.pipeline.retry_package(job_id, background=False)
                self.assertEqual(completed['status'], 'images-ready', completed)

    def test_ordinary_asin_copy_failure_keeps_rewritten_partial(self):
        plan = self.plan()
        changed = b'synthetic synchronized contents'
        observed = []
        def inspect(path):
            path = Path(path)
            if path.suffix == '.partial' and not observed:
                path.write_bytes(changed)
                observed.append((path, path.stat().st_ino))
            return sha256(path)

        with patch('pipeline_v32.sha256', side_effect=inspect):
            result = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'package-failed', result)
        path, file_id = observed[0]
        self.assertTrue(path.is_file())
        self.assertEqual((path.stat().st_ino, path.read_bytes()), (file_id, changed))
        blocked = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(blocked['status'], 'package-failed', blocked)
        parked = self.root / 'retained contents'
        path.rename(parked)
        recovered = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(recovered['status'], 'images-ready', recovered)
        self.assertEqual(sha256(next(Path(recovered['images_dir']).iterdir())), self.red_hash)
        self.assertEqual((parked.stat().st_ino, parked.read_bytes()), (file_id, changed))

    def test_retired_stage_rechecks_ordinary_image_and_zip_partials_at_removal(self):
        import archive_stage
        for action, boundary in [('images', 'during-image-copy'), ('package', 'during-slot-zip')]:
            with self.subTest(action=action):
                plan = self.plan(action)
                self.hard_exit(plan, boundary)
                job_id = plan['job_id']
                fingerprint = archive_stage.file_fingerprint
                observed = []
                parked = self.root / (action + '-approved')
                changed = self.root / (action + '-new')
                def synchronize(path):
                    previous = fingerprint(path)
                    if not observed and path.suffix == '.partial' and any('-retired-' in p.name for p in path.parents):
                        changed.write_bytes(path.read_bytes())
                        changed_id = changed.stat().st_ino
                        self.assertNotEqual(changed_id, previous[1])
                        path.rename(parked)
                        changed.rename(path)
                        observed.append((path, changed_id))
                    return previous

                with patch.object(archive_stage, 'file_fingerprint', side_effect=synchronize):
                    failed = self.pipeline.retry_package(job_id, background=False)
                self.assertEqual(len(observed), 1)
                path, new_id = observed[0]
                self.assertTrue(path.is_file())
                self.assertEqual((path.stat().st_ino, path.read_bytes()), (new_id, parked.read_bytes()))
                self.assertEqual(failed['status'], 'package-failed', failed)
                path.rename(changed)
                parked.rename(path)
                complete = self.pipeline.retry_package(job_id, background=False)
                self.assertEqual(complete['status'], 'images-ready' if action == 'images' else 'packaged', complete)
                self.assertTrue(changed.is_file())


    def test_interrupted_image_stage_initialization_is_safely_removed(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.hard_exit(plan, 'before-image-stage')
        stage = self.stage(job_id)
        self.assertFalse(stage.exists())
        started, = self.output.glob(stage.name + '-init-*')
        self.assertTrue((started / OWNER).is_file())
        self.assertFalse(Path(plan['delivery_root']).exists())
        complete = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(complete['status'], 'images-ready', complete)
        self.assert_no_stage(job_id)

    def test_partial_images_are_reclaimed_only_when_contents_match_the_plan(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.hard_exit(plan, 'during-image-copy')
        stage = self.stage(job_id)
        self.assertTrue((stage / OWNER).is_file())
        self.assertFalse(Path(plan['delivery_root']).exists())
        partial, = (stage / PAYLOAD / 'ASIN图片').glob('*.partial')
        original_partial = partial.read_bytes()
        self.assertTrue(original_partial)

        foreign = partial.with_name('unrelated.txt')
        foreign.write_text('keep', encoding='utf8')
        failed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertEqual(foreign.read_text(encoding='utf8'), 'keep')
        foreign.unlink()

        partial.write_bytes(b'changed instead')
        failed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertEqual(partial.read_bytes(), b'changed instead')
        partial.write_bytes(original_partial)

        completed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(completed['status'], 'images-ready', completed)
        image, = Path(completed['images_dir']).iterdir()
        self.assertEqual(sha256(image), self.red_hash)
        self.assertEqual({path.name for path in Path(plan['delivery_root']).iterdir()}, {'ASIN图片'})
        self.assert_no_stage(job_id)

    def test_published_images_are_adopted_after_abrupt_exit_without_rewriting(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.hard_exit(plan, 'after-image-publication')
        image = Path(plan['delivery_root']) / 'ASIN图片' / 'SYNTH00001.MAIN.png'
        original = image.stat()
        self.assertTrue(self.stage(job_id).is_dir())
        completed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(completed['status'], 'images-ready', completed)
        self.assertEqual((image.stat().st_ino, image.stat().st_mtime_ns), (original.st_ino, original.st_mtime_ns))
        self.assert_no_stage(job_id)

    def test_completed_status_resumes_image_stage_cleanup_after_a_crash(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.hard_exit(plan, 'after-image-journal')
        self.assertTrue(self.stage(job_id).is_dir())
        recovered = self.pipeline.task(job_id)
        self.assertEqual(recovered['status'], 'images-ready')
        self.assertEqual(sha256(Path(recovered['images_dir']) / 'SYNTH00001.MAIN.png'), self.red_hash)
        self.assert_no_stage(job_id)

    def test_conflicting_old_image_temporary_folder_is_preserved(self):
        plan = self.plan()
        job_id = plan['job_id']
        self.hard_exit(plan, 'before-packaging-journal')
        old_folder = Path(plan['delivery_root']) / ('.building-' + 'f' * 32)
        old_folder.mkdir(parents=True)
        external = old_folder / 'outside.png'
        external.write_bytes(b'independent content')
        failed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertIn(str(Path(plan['delivery_root'])), failed['error'])
        self.assertEqual(external.read_bytes(), b'independent content')
        self.assertFalse((old_folder.parent / 'ASIN图片').exists())
        self.assert_no_stage(job_id)

    def legacy_image_receipt(self):
        plan = self.plan()
        self.hard_exit(plan, 'before-packaging-journal')
        job = self.pipeline.task_path(plan['job_id'])
        recorded_plan = load_json(job / 'plan-v3.json')
        recorded_plan['tool_version'] = '3.4.8'
        recorded_plan.pop('image_stage_format')
        durable_json(job / 'plan-v3.json', recorded_plan)
        task = load_json(job / 'task.json')
        task['version'] = '3.4.8'
        durable_json(job / 'task.json', task)
        return plan

    def test_legacy_empty_delivery_is_recovered_without_replacing_its_directory(self):
        plan = self.legacy_image_receipt()
        delivery = Path(plan['delivery_root'])
        delivery.mkdir()
        directory_id = delivery.stat().st_ino

        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'images-ready', completed)
        self.assertEqual(delivery.stat().st_ino, directory_id)
        self.assertEqual(Path(completed['images_dir']), delivery / 'ASIN图片-恢复' / 'ASIN图片')
        preview = self.pipeline.preview_output(plan['job_id'])
        reviewed = self.pipeline.pack_output(preview['preview_id'], background=False)
        self.assertEqual(reviewed['status'], 'packaged', reviewed)
        with ZipFile(reviewed['zip_files'][0]) as archive:
            self.assertEqual(archive.read('SYNTH00001.MAIN.png'), (self.photos / 'Red-1.png').read_bytes())

    def test_legacy_building_images_are_preserved_when_recovering_after_publication(self):
        plan = self.legacy_image_receipt()
        delivery = Path(plan['delivery_root'])
        old_stage = delivery / ('.building-' + '7' * 32)
        old_stage.mkdir(parents=True)
        kept = old_stage / 'SYNTH00001.MAIN.png.partial'
        kept.write_bytes(b'previous unregistered data')
        kept_before = kept.read_bytes(), kept.stat().st_ino, kept.stat().st_mtime_ns

        recovery = delivery / 'ASIN图片-恢复'
        self.hard_exit(plan, 'after-legacy-image-publication', retry=True, destination=recovery)
        output_image = recovery / 'ASIN图片' / 'SYNTH00001.MAIN.png'
        output_before = output_image.stat().st_ino, output_image.stat().st_mtime_ns
        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'images-ready', completed)
        self.assertEqual((output_image.stat().st_ino, output_image.stat().st_mtime_ns), output_before)
        self.assertEqual((kept.read_bytes(), kept.stat().st_ino, kept.stat().st_mtime_ns), kept_before)
        self.assert_no_stage(plan['job_id'])

    def test_legacy_complete_images_are_adopted_at_the_original_path(self):
        plan = self.legacy_image_receipt()
        original_output = Path(plan['delivery_root']) / 'ASIN图片'
        original_output.mkdir(parents=True)
        image = original_output / 'SYNTH00001.MAIN.png'
        image.write_bytes((self.photos / 'Red-1.png').read_bytes())
        physical_state = image.stat().st_ino, image.stat().st_mtime_ns

        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'images-ready', completed)
        self.assertEqual(Path(completed['images_dir']), original_output)
        self.assertEqual((image.stat().st_ino, image.stat().st_mtime_ns), physical_state)
        self.assertEqual({child.name for child in original_output.parent.iterdir()}, {'ASIN图片'})

    def test_legacy_recovery_rejects_an_unrecognized_alternate_destination(self):
        plan = self.legacy_image_receipt()
        delivery = Path(plan['delivery_root'])
        collision = delivery / 'ASIN图片-恢复' / 'notes.txt'
        collision.parent.mkdir(parents=True)
        collision.write_text('leave in place', encoding='utf8')
        failed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertIn(str(collision.parent), failed['error'])
        self.assertEqual(collision.read_text(encoding='utf8'), 'leave in place')
        self.assert_no_stage(plan['job_id'])

    def slot_plan(self, action='package'):
        return self.pipeline.exports.prepare(self.sid, action, slots=['MAIN'], output_root=self.output)

    def slot_stage(self, plan):
        return self.output / ('.building-' + plan['job_id'])

    def test_slot_claim_is_visible_to_another_instance_before_worker_entry(self):
        plan = self.slot_plan('images')
        held = []
        with patch('threading.Thread.start', autospec=True, side_effect=held.append):
            accepted = self.pipeline.start(plan['preview_id'])
        other = Pipeline(Sessions(self.workspace))
        self.assertEqual(accepted['status'], 'queued')
        self.assertTrue(accepted['slot_worker_claim'])
        self.assertEqual(other.task(plan['job_id']), accepted)
        self.assertEqual(other.start(plan['preview_id']), accepted)
        worker, = held
        worker.run()
        self.assertEqual(other.task(plan['job_id'])['status'], 'images-ready')

    def test_sync_slot_terminal_write_failure_can_adopt_the_existing_delivery(self):
        for action, expected in (('images', 'images-ready'), ('package', 'packaged')):
            with self.subTest(action=action):
                plan = self.slot_plan(action)
                journal = self.pipeline.task_path(plan['job_id']) / 'task.json'
                original_save = export_v33.durable_json

                def share_locked(path, value):
                    if path == journal and value['status'] in {expected, 'package-failed'}:
                        raise PermissionError('synthetic persistent sharing lock')
                    return original_save(path, value)

                with patch.object(export_v33, 'durable_json', share_locked):
                    with self.assertRaisesRegex(PermissionError, 'persistent sharing lock'):
                        self.pipeline.start(plan['preview_id'], background=False)
                stale = load_json(journal)
                self.assertEqual(stale['status'], 'running')
                self.assertTrue(process_alive(stale['worker_pid']))
                delivery = Path(plan['delivery_root'])
                frozen, = (path for path in delivery.rglob('*') if path.is_file())
                before = frozen.read_bytes(), frozen.stat().st_ino, frozen.stat().st_mtime_ns
                self.assertFalse(self.pipeline.sessions.busy)
                other = Pipeline(Sessions(self.workspace))
                with patch('archive_stage.create_partial', side_effect=AssertionError('existing output was rewritten')):
                    adopted = other.task(plan['job_id'])
                    self.assertEqual(adopted['status'], expected, adopted)
                    self.assertEqual(load_json(journal), adopted)
                    self.assertEqual(other.task(plan['job_id']), adopted)
                    self.assertEqual(other.retry_package(plan['job_id'], background=False), adopted)
                self.assertEqual((frozen.read_bytes(), frozen.stat().st_ino, frozen.stat().st_mtime_ns), before)

    def test_background_slot_claim_protects_live_work_across_processes_and_releases_after_failure(self):
        plan = self.slot_plan()
        job_id = plan['job_id']
        journal = self.pipeline.task_path(job_id) / 'task.json'
        committing, finish, exited = threading.Event(), threading.Event(), threading.Event()
        original_save = export_v33.durable_json
        errors = []

        def share_locked(path, value):
            if path == journal and value['status'] in {'packaged', 'package-failed'}:
                committing.set()
                if not finish.wait(10):
                    raise TimeoutError('synthetic save barrier timed out')
                raise PermissionError('synthetic persistent sharing lock')
            return original_save(path, value)

        def capture_failure(error):
            errors.append(error.exc_value)
            exited.set()

        with (patch.object(export_v33, 'durable_json', share_locked),
              patch.object(threading, 'excepthook', capture_failure)):
            try:
                accepted = self.pipeline.start(plan['preview_id'])
                self.assertEqual(accepted['status'], 'queued')
                self.assertTrue(committing.wait(5))
                companion = Pipeline(Sessions(self.workspace))
                self.assertEqual(companion.task(job_id)['status'], 'running')
                probe = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', '-c',
                     'import sys; sys.path.insert(0, sys.argv[1]); from pipeline_v34 import Pipeline; '
                     'from session_v34 import Sessions; print(Pipeline(Sessions(sys.argv[2])).task(sys.argv[3])["status"])',
                     str(SCRIPTS), str(self.workspace), job_id],
                    capture_output=True, text=True, encoding='utf-8', check=True, timeout=5)
                self.assertEqual(probe.stdout.strip(), 'running')
                delivery = Path(plan['delivery_root'])
                frozen, = delivery.glob('*.zip')
                before = frozen.read_bytes(), frozen.stat().st_ino, frozen.stat().st_mtime_ns
            finally:
                finish.set()
                self.assertTrue(exited.wait(5))
        self.assertIsInstance(errors[0], PermissionError)
        self.assertEqual(load_json(journal)['status'], 'running')
        self.assertFalse(self.pipeline.sessions.busy)
        with patch('archive_stage.write_zip', side_effect=AssertionError('existing ZIP was rewritten')):
            recovered = companion.task(job_id)
            self.assertEqual(recovered['status'], 'packaged', recovered)
            self.assertEqual(load_json(journal), recovered)
            self.assertEqual(companion.task(job_id), recovered)
            self.assertEqual(companion.retry_package(job_id, background=False), recovered)
        self.assertEqual((frozen.read_bytes(), frozen.stat().st_ino, frozen.stat().st_mtime_ns), before)

    def test_new_slot_partials_without_receipts_cannot_be_reclaimed_by_contents(self):
        another = self.root / 'unrelated.png'
        Image.new('RGB', (7, 5), 'blue').save(another)
        self.assertEqual(another.read_bytes()[:8], self.original.read_bytes()[:8])
        for action, matching_content in (('images', 'header'), ('images', 'complete'), ('package', 'complete')):
            with self.subTest(action=action, content=matching_content):
                plan = self.slot_plan(action)
                stage = self.slot_stage(plan)
                payload = stage / STAGE_PAYLOAD
                folder = payload / 'ASIN图片' if action == 'images' else payload
                folder.mkdir(parents=True)
                durable_json(stage / STAGE_OWNER, {'job_id': plan['job_id'], 'signature': plan['signature']})
                entry = plan['entries'][0]
                if action == 'images':
                    partial = folder / (entry['target'] + '.partial')
                    contents = another.read_bytes()[:8] if matching_content == 'header' else self.original.read_bytes()
                    partial.write_bytes(contents)
                else:
                    partial = folder / (plan['product'] + '_ASIN_01.zip.partial')
                    with ZipFile(partial, 'w') as archive:
                        archive.write(entry['source'], entry['target'])
                    contents = partial.read_bytes()

                failed = self.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
                self.assertIn('缺少本批可核验的身份记录', failed['error'])
                self.assertEqual(partial.read_bytes(), contents)

                kept = self.root / (plan['job_id'] + '-unregistered')
                partial.rename(kept)
                completed = self.pipeline.retry_package(plan['job_id'], background=False)
                self.assertEqual(completed['status'], 'images-ready' if action == 'images' else 'packaged', completed)
                self.assertEqual(kept.read_bytes(), contents)

    def test_old_unregistered_slot_partials_need_a_complete_matching_file(self):
        for action in ('images', 'package'):
            with self.subTest(action=action):
                plan = self.slot_plan(action)
                plan.pop('partial_receipt_format')
                durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
                stage = self.slot_stage(plan)
                payload = stage / STAGE_PAYLOAD
                folder = payload / 'ASIN图片' if action == 'images' else payload
                folder.mkdir(parents=True)
                durable_json(stage / STAGE_OWNER, {'job_id': plan['job_id'], 'signature': plan['signature']})
                if action == 'images':
                    partial = folder / (plan['entries'][0]['target'] + '.partial')
                    complete = self.original.read_bytes()
                    prefix = complete[:8]
                else:
                    partial = folder / (plan['product'] + '_ASIN_01.zip.partial')
                    stream = BytesIO()
                    write_batch(AppendOnly(stream), plan['entries'], lambda row: Path(row['source']))
                    complete = stream.getvalue()
                    prefix = complete[:64]
                partial.write_bytes(prefix)
                failed = self.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
                self.assertEqual(partial.read_bytes(), prefix)

                partial.write_bytes(complete)
                completed = self.pipeline.retry_package(plan['job_id'], background=False)
                self.assertEqual(completed['status'], 'images-ready' if action == 'images' else 'packaged', completed)
                self.assertFalse(stage.exists())

    def test_slot_zero_byte_outputs_recover_and_preserve_replaced_partials(self):
        for action, status in (('package', 'packaged'), ('images', 'images-ready')):
            with self.subTest(action=action):
                plan = self.slot_plan(action)
                self.hard_exit(plan, 'before-slot-zip-data' if action == 'package' else 'before-slot-image-data')
                job_id = plan['job_id']
                stage = self.slot_stage(plan)
                partial, = stage.rglob('*.partial')
                self.assertEqual(partial.stat().st_size, 0)
                receipt = load_json(self.pipeline.task_path(job_id) / PARTIAL_RECEIPT)
                self.assertEqual(receipt['owner'], {'job_id': job_id, 'signature': plan['signature']})
                self.assertEqual(receipt['relative_path'], partial.relative_to(stage).as_posix())

                parked = self.root / f'{job_id}-original-partial'
                partial.rename(parked)
                partial.touch()
                refused = self.pipeline.retry_package(job_id, background=False)
                self.assertEqual(refused['status'], 'package-failed', refused)
                self.assertIn('临时输出文件身份已变化', refused['error'])
                self.assertTrue(partial.is_file())

                partial.unlink()
                parked.rename(partial)
                completed = self.pipeline.retry_package(job_id, background=False)
                self.assertEqual(completed['status'], status, completed)
                self.assertFalse(stage.exists())

    def test_registered_short_slot_zip_still_requires_the_exact_content_prefix(self):
        plan = self.slot_plan()
        self.hard_exit(plan, 'during-short-slot-zip')
        stage = self.slot_stage(plan)
        partial, = stage.rglob('*.partial')
        data = partial.read_bytes()
        self.assertEqual(len(data), 8)
        partial.write_bytes(b'x' * len(data))
        failed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertEqual(partial.read_bytes(), b'x' * len(data))

        partial.write_bytes(data)
        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'packaged', completed)
        self.assertFalse(stage.exists())

    def test_interrupted_partial_preparation_does_not_leave_unregistered_canonical_files(self):
        plan = self.slot_plan()
        self.hard_exit(plan, 'before-slot-partial-placement')
        stage = self.slot_stage(plan)
        self.assertEqual(list(stage.rglob('*.partial')), [])
        orphan, = self.output.glob('.slot-partial-init-*')
        self.assertEqual((orphan / 'unpublished').stat().st_size, 0)
        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'packaged', completed)
        self.assertFalse(stage.exists())
        self.assertTrue(orphan.is_dir())

    def test_slot_zip_disk_failure_before_first_bytes_reclaims_the_owned_partial(self):
        plan = self.slot_plan()
        with patch('archive_stage.write_batch', side_effect=OSError('synthetic disk space failure')):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn('synthetic disk space failure', failed['error'])
        self.assertFalse(self.slot_stage(plan).exists())
        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'packaged', completed)

    def test_slot_partial_image_requires_a_matching_prefix_and_preserves_unknown_items(self):
        plan = self.slot_plan('images')
        self.hard_exit(plan, 'during-slot-image')
        job_id = plan['job_id']
        stage = self.slot_stage(plan)
        images = stage / STAGE_PAYLOAD / 'ASIN图片'
        partial, = images.glob('*.partial')
        original_prefix = partial.read_bytes()
        complete = images / plan['entries'][0]['target']
        complete.write_bytes(self.original.read_bytes())
        partial.write_bytes(b'x' * len(original_prefix))

        failed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn(str(partial), failed['error'])
        self.assertIn('移出保留项', failed['error'])
        self.assertEqual(partial.read_bytes(), b'x' * len(original_prefix))
        self.assertFalse(complete.exists())
        self.assertTrue((stage / STAGE_OWNER).is_file())

        partial.write_bytes(original_prefix)
        detached_source = self.root / self.original.name
        self.original.rename(detached_source)
        with self.assertRaisesRegex(InputError, '临时文件已保留'):
            self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(partial.read_bytes(), original_prefix)
        detached_source.rename(self.original)
        completed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(completed['status'], 'images-ready', completed)
        self.assertFalse(stage.exists())

    def test_slot_append_only_zip_reclaims_only_a_verified_partial(self):
        plan = self.slot_plan()
        self.hard_exit(plan, 'during-slot-zip')
        stage = self.slot_stage(plan)
        partial, = (stage / STAGE_PAYLOAD).glob('*.partial')
        original_prefix = partial.read_bytes()
        partial.write_bytes(b'x' * len(original_prefix))
        job_id = plan['job_id']
        failed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn(str(partial), failed['error'])
        self.assertEqual(partial.read_bytes(), b'x' * len(original_prefix))

        partial.write_bytes(original_prefix)
        completed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(completed['status'], 'packaged', completed)
        self.assertFalse(stage.exists())
        with ZipFile(completed['zip_files'][0]) as archive:
            self.assertEqual(archive.read(plan['entries'][0]['target']), self.original.read_bytes())

    def test_slot_legacy_seekable_partial_is_kept_until_its_zip_can_be_verified(self):
        plan = self.slot_plan()
        plan.pop('zip_writer')
        plan.pop('partial_receipt_format')
        durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
        stage = self.slot_stage(plan)
        payload = stage / STAGE_PAYLOAD
        payload.mkdir(parents=True)
        durable_json(stage / STAGE_OWNER, {'job_id': plan['job_id'], 'signature': plan['signature']})
        partial = payload / 'images-001.zip.partial'
        partial.write_bytes(b'PK foreign bytes')
        failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn(str(partial), failed['error'])
        self.assertEqual(partial.read_bytes(), b'PK foreign bytes')

        with ZipFile(partial, 'w') as archive:
            entry = plan['entries'][0]
            archive.write(entry['source'], entry['target'])
        completed = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(completed['status'], 'packaged', completed)
        self.assertFalse(stage.exists())

    def test_review_replay_uses_original_receipt_without_changing_later_attempt(self):
        plan = self.plan()
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'images-ready', task)
        job_id = task['task_id']
        journal = self.pipeline.task_path(job_id) / 'task.json'
        preview_a = self.pipeline.preview_output(job_id)
        result_a = self.pipeline.pack_output(preview_a['preview_id'], background=False)
        self.assertEqual(result_a['status'], 'packaged', result_a)

        output_file = Path(task['images_dir']) / 'SYNTH00001.MAIN.png'
        Image.new('RGB', (10, 8), 'blue').save(output_file)
        preview_b = self.pipeline.preview_output(job_id)
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            result_b = self.pipeline.pack_output(preview_b['preview_id'])
        self.assertEqual(result_b['status'], 'running', result_b)
        while_b_running = journal.read_bytes()

        replay = self.pipeline.pack_output(preview_a['preview_id'], background=False)
        self.assertEqual(replay['status'], 'packaged', replay)
        self.assertEqual(replay['pack_preview_id'], preview_a['preview_id'])
        self.assertEqual(replay['zip_files'], result_a['zip_files'])
        self.assertEqual(journal.read_bytes(), while_b_running)
        worker, = workers
        worker.run()

        complete_b = self.pipeline.task(job_id)
        self.assertEqual(complete_b['status'], 'packaged', complete_b)
        self.assertEqual(complete_b['pack_preview_id'], preview_b['preview_id'])
        while_b_complete = journal.read_bytes()
        older = self.pipeline.pack_output(preview_a['preview_id'], background=False)
        self.assertEqual(older['zip_files'], result_a['zip_files'])
        self.assertEqual(journal.read_bytes(), while_b_complete)
        with ZipFile(older['zip_files'][0]) as zip_a, ZipFile(complete_b['zip_files'][0]) as zip_b:
            self.assertNotEqual(zip_a.read(output_file.name), zip_b.read(output_file.name))
        Path(older['zip_files'][0]).write_bytes(b'locally changed old ZIP')
        with self.assertRaisesRegex(InputError, '已有 ZIP 无法核验'):
            self.pipeline.pack_output(preview_a['preview_id'], background=False)
        self.assertEqual(journal.read_bytes(), while_b_complete)


if __name__ == '__main__':
    unittest.main()
