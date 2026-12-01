"""Synthetic recovery of legacy filename undo and reviewed ZIP terminal receipts."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from image_zip import InputError, load_json, sha256
from local_app_v31 import LocalServer as LegacyServer
from pipeline_v31 import Pipeline as LegacyPipeline
import pipeline_v32
from pipeline_v34 import Pipeline
from rename_files import durable_json
from session_v34 import Sessions
from task_journal import worker_active


LEGACY_UNDO = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch
scripts, workspace, job_id, boundary = sys.argv[1:]
sys.path.insert(0, scripts)
from image_zip import load_json
import pipeline_v3
from pipeline_v31 import Pipeline, naming_undo_entries
from rename_files import durable_json
from session_v34 import Sessions
from task_journal import claim_transition

sessions = Sessions(workspace)
pipeline = Pipeline(sessions)
task = pipeline.task(job_id)
state = sessions.load(task['session_id'])
directory = pipeline.task_path(job_id)
original_record = directory / 'organize-record.json'
record = load_json(original_record)
claim_transition(directory / 'task.json', task, dict(task, undo_worker_pid=os.getpid()), durable_json)
entries = naming_undo_entries(state, record)
undo = {'entries': entries, 'allowed_roots': [str(root) for root in sessions.allowed(state)], 'status': 'prepared'}
path = directory / 'name-undo-v31.json'
durable_json(path, undo)
original_move = pipeline_v3.move_picture_verified

def stop_after_rename(name, destination, entry):
    result = original_move(name, destination, entry)
    if boundary == 'temporary' and destination.suffix == '.tmp':
        os._exit(73)
    if boundary == 'restored' and str(destination) in {entry['new'] for entry in entries}:
        os._exit(73)
    return result

with patch.object(pipeline_v3, 'move_picture_verified', stop_after_rename):
    pipeline_v3.transition(undo, path, 'new')
by_id = {row['id']: row for row in state['files']}
for entry in entries:
    by_id[entry['id']]['source_path'] = entry['new']
state['revision'] += 1
state['history'].remove(job_id)
state['last_job'] = state['history'][-1] if state['history'] else None
sessions.persist(state)
if boundary == 'after-record':
    undo['status'] = 'undone'
    durable_json(path, undo)
    record['status'] = 'names-undone'
    durable_json(original_record, record)
if boundary in {'after-draft', 'after-record'}:
    os._exit(73)
raise AssertionError('worker did not reach the required boundary')
"""


LEGACY_ZIP_COPY = r'''
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token = sys.argv[1:]
sys.path.insert(0, scripts)
import image_zip
from pipeline_v3 import package_order
from pipeline_v31 import Pipeline
from rename_files import durable_json
from session_v31 import Sessions, content_signature

def stop_old_copy(self, plan, state, task):
    job = self.task_path(task['task_id'])
    task.update(status='running', stage='packaging', output_mode='zip',
                export_signature=content_signature(state), output_root=plan['output_root'],
                delivery_root=plan['delivery_root'])
    durable_json(job / 'task.json', task)
    order = package_order(state)
    durable_json(job / 'asin-output-plan.json', image_zip.make_plan(state['root'], order, plan['mapping']))
    folder, report = image_zip.build(state['root'], order, plan['mapping'], job / 'packages')
    package, = report['packages']
    source = (folder / package['name']).read_bytes()
    destination = Path(plan['delivery_root'])
    destination.mkdir()
    with (destination / 'ME42_ASIN_01.zip.partial').open('xb') as partial:
        partial.write(source[:len(source) // 2])
        partial.flush()
        os.fsync(partial.fileno())
        os._exit(73)

with patch.object(Pipeline, '_package', stop_old_copy):
    Pipeline(Sessions(workspace)).start(token, background=False)
raise AssertionError('legacy worker did not interrupt its external ZIP copy')
'''


STOP_V31_AFTER_ZIP_DELIVERY = r'''
import os
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import pipeline_v31
from archive_stage import ArchiveStage
from session_v34 import Sessions

save = pipeline_v31.durable_json
def stop_after_publish(path, value):
    if path.name == 'task.json' and value.get('status') == 'packaged':
        os._exit(73)
    return save(path, value)

def stop_before_publish(stage, folder, **kwargs):
    os._exit(73)

pipeline = pipeline_v31.Pipeline(Sessions(sys.argv[2]))
if len(sys.argv) > 4 and sys.argv[4] == 'before':
    with patch.object(ArchiveStage, 'publish', stop_before_publish):
        pipeline.start(sys.argv[3], background=False)
else:
    with patch.object(pipeline_v31, 'durable_json', stop_after_publish):
        pipeline.start(sys.argv[3], background=False)
raise AssertionError('ZIP worker did not reach publication')
'''


class LegacyUndoAndReviewReceiptsTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix='image-orderer-legacy-review-')
        self.addCleanup(fixture.cleanup)
        self.base = Path(fixture.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.photos, self.output, self.workspace = [self.base / name for name in ('ME42 photos', 'output', 'workspace')]
        self.photos.mkdir()
        self.output.mkdir()
        self.photo = self.photos / 'Red (7).png'
        Image.new('RGB', (9, 7), 'red').save(self.photo)
        self.original_hash = sha256(self.photo)
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.sid = self.sessions.open_root(self.photos)['session_id']

    def test_legacy_undo_resumes_each_rename_and_commit_boundary(self):
        legacy = LegacyPipeline(self.sessions)
        for boundary in ('temporary', 'restored', 'after-draft', 'after-record'):
            with self.subTest(boundary=boundary):
                prepared = legacy.prepare(self.sid, 'images', output_root=self.output)
                packed = legacy.start(prepared['preview_id'], background=False)
                self.assertEqual(packed['status'], 'images-ready', packed)
                job_id = packed['task_id']
                child = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', '-c', LEGACY_UNDO, str(SCRIPTS), str(self.workspace),
                     job_id, boundary],
                    capture_output=True, encoding='utf8', check=False, timeout=30,
                )
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                path = self.pipeline.task_path(job_id) / 'name-undo-v31.json'
                record = load_json(path)
                self.assertNotIn('job_id', record)
                self.assertNotIn('session_id', record)
                self.assertEqual(self.pipeline.task(job_id)['naming_undo_status'], 'needs-recovery')
                before = self.sessions.load(self.sid)['revision']
                runner = self.pipeline if boundary in {'temporary', 'after-draft'} else legacy
                result = runner.undo(job_id)
                change = 1 if boundary in {'temporary', 'restored'} else 0
                self.assertEqual(result['revision'], before + change)
                self.assertEqual(sha256(self.photo), self.original_hash)
                self.assertFalse((self.photos / 'Red-1.png').exists())
                self.assertFalse(list(self.photos.glob('*.tmp')))
                self.assertNotIn(job_id, result['history'])
                done = self.pipeline.task(job_id)
                self.assertEqual(done['naming_undo_status'], 'undone')
                self.assertEqual(done['status'], 'images-ready')
                image = Path(done['images_dir']) / 'SYNTH00001.MAIN.png'
                self.assertEqual(sha256(image), self.original_hash)

    def slot_images(self):
        plan = self.pipeline.exports.prepare(self.sid, 'images', colors=['Red'], slots=['MAIN', 'PT01'],
                                             output_root=self.output)
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'images-ready', task)
        return plan, task

    @unittest.skipUnless(os.name == 'nt', 'requires Windows replacement sharing modes')
    def test_legacy_review_recovers_in_the_live_server_and_direct_cli(self):
        with LegacyServer(self.workspace) as server:
            legacy = server.pipeline
            plan = legacy.prepare(self.sid, 'images', output_root=self.output)
            images = legacy.start(plan['preview_id'], background=False)
            self.assertEqual(images['version'], '3.1.0')
            self.assertEqual(images['status'], 'images-ready')
            job_id = images['task_id']
            journal = legacy.task_path(job_id) / 'task.json'
            save = pipeline_v32.durable_json
            for reader in ('server', 'cli'):
                with self.subTest(reader=reader), ExitStack() as handles:
                    preview = legacy.preview_output(job_id)
                    workers = []
                    with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
                        accepted = legacy.pack_output(preview['preview_id'])
                    self.assertEqual(accepted['status'], 'running')
                    self.assertIn(preview['preview_id'], legacy.reviewed_pack_jobs)
                    self.assertTrue(worker_active(journal, 'reviewed'))

                    def lock_terminal(path, value):
                        if path == journal and value['status'] == 'packaged':
                            handles.enter_context(journal.open('rb'))
                            self.assertEqual(legacy.task(job_id)['status'], 'running')
                            self.assertEqual(self.pipeline.task(job_id)['status'], 'running')
                        return save(path, value)

                    with patch.object(pipeline_v32, 'durable_json', lock_terminal):
                        workers[0].run()
                    stale = load_json(journal)
                    self.assertEqual(stale['status'], 'running')
                    self.assertEqual(stale['worker_pid'], os.getpid())
                    self.assertFalse(worker_active(journal, 'reviewed'))
                    self.assertNotIn(preview['preview_id'], legacy.reviewed_pack_jobs)
                    handles.close()
                    if reader == 'server':
                        recovered = legacy.task(job_id)
                    else:
                        status = subprocess.run(
                            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v31.py'),
                             'status', '--workspace', str(self.workspace)],
                            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
                        )
                        self.assertEqual(status.returncode, 0, status.stderr + status.stdout)
                        recovered = next(item for item in json.loads(status.stdout)['recent_tasks']
                                         if item['task_id'] == job_id)
                    self.assertEqual(recovered['status'], 'packaged', recovered)
                    self.assertEqual(recovered['pack_preview_id'], preview['preview_id'])
                    self.assertEqual(self.pipeline.task(job_id), recovered)
                    with ZipFile(recovered['zip_files'][0]) as archive:
                        self.assertEqual(archive.read('SYNTH00001.MAIN.png'),
                                         (Path(images['images_dir']) / 'SYNTH00001.MAIN.png').read_bytes())

    def test_legacy_zip_copy_retry_preserves_the_interrupted_and_unrelated_files(self):
        legacy = LegacyPipeline(self.sessions)
        content = self.photo.read_bytes()
        for reader in ('legacy-cli', 'current'):
            with self.subTest(reader=reader):
                plan = legacy.prepare(self.sid, 'package', output_root=self.output)
                child = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', '-c', LEGACY_ZIP_COPY, str(SCRIPTS),
                     str(self.workspace), plan['preview_id']],
                    capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
                )
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                job_id = plan['job_id']
                delivery = Path(plan['delivery_root'])
                partial = delivery / 'ME42_ASIN_01.zip.partial'
                internal, = (legacy.task_path(job_id) / 'packages').glob('*/images-001.zip')
                prefix = partial.read_bytes()
                self.assertGreater(len(prefix), 50)
                self.assertTrue(internal.read_bytes().startswith(prefix))
                interrupted = (partial.stat().st_ino, partial.stat().st_mtime_ns, prefix)
                recovery = delivery / 'ZIP-恢复'
                if reader == 'legacy-cli':
                    result = subprocess.run(
                        [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v31.py'),
                         'retry', '--task', job_id, '--workspace', str(self.workspace)],
                        capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    packaged = json.loads(result.stdout)
                else:
                    foreign = delivery / 'unrelated.txt'
                    foreign.write_bytes(b'outside this batch')
                    recovery.mkdir()
                    occupied = recovery / 'existing.txt'
                    occupied.write_bytes(b'keep this')
                    blocked = self.pipeline.retry_package(job_id, background=False)
                    self.assertEqual(blocked['status'], 'package-failed')
                    self.assertEqual(occupied.read_bytes(), b'keep this')
                    occupied.unlink()
                    recovery.rmdir()
                    packaged = self.pipeline.retry_package(job_id, background=False)
                    self.assertEqual(foreign.read_bytes(), b'outside this batch')
                self.assertEqual(packaged['status'], 'packaged', packaged)
                self.assertEqual(packaged['version'], '3.1.0')
                self.assertEqual(Path(packaged['zip_output']), recovery)
                self.assertEqual((partial.stat().st_ino, partial.stat().st_mtime_ns, partial.read_bytes()), interrupted)
                archive_path, = map(Path, packaged['zip_files'])
                self.assertEqual(archive_path, recovery / 'ME42_ASIN_01.zip')
                with ZipFile(archive_path) as archive:
                    self.assertEqual(archive.read('SYNTH00001.MAIN.png'), content)
                self.assertEqual(legacy.task(job_id), packaged)
                self.assertEqual(self.pipeline.task(job_id), packaged)
                self.assertFalse(list(self.output.glob('.building-zip-' + job_id + '*')))

    @unittest.skipUnless(os.name == 'nt', 'Exercises a Windows sharing lock on an already published ZIP')
    def test_legacy_transient_zip_lock_keeps_the_original_delivery_receipt(self):
        import ctypes
        from ctypes import wintypes

        legacy = LegacyPipeline(self.sessions)
        plan = legacy.prepare(self.sid, 'package', output_root=self.output)
        child = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_V31_AFTER_ZIP_DELIVERY, str(SCRIPTS),
             str(self.workspace), plan['preview_id']],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        job_id = plan['job_id']
        delivery = Path(plan['delivery_root'])
        original, = delivery.glob('*.zip')
        receipt = legacy.task_path(job_id) / 'ordinary-zip-receipt.json'
        before = receipt.read_bytes()
        zip_digest = sha256(original)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        open_file.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        handle = open_file(str(original), 0x80000000, 0, None, 3, 0x80, None)
        self.assertNotIn(handle, (None, ctypes.c_void_p(-1).value))
        try:
            with self.assertRaises(PermissionError):
                original.read_bytes()
            failed = self.pipeline.retry_package(job_id, background=False)
            self.assertEqual(failed['status'], 'package-failed', failed)
            self.assertEqual(receipt.read_bytes(), before)
            self.assertEqual(list(delivery.iterdir()), [original])
        finally:
            close(handle)
        with patch('archive_stage.verified_delivery', side_effect=InputError('temporary incomplete ZIP read')):
            failed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(list(delivery.iterdir()), [original])
        recovered = self.pipeline.task(job_id)
        self.assertEqual((recovered['status'], recovered['zip_files']), ('packaged', [str(original)]))
        self.assertEqual(sha256(original), zip_digest)
        self.assertEqual(receipt.read_bytes(), before)

    def test_legacy_image_failure_preserves_unregistered_stage_files_and_mapping(self):
        from pipeline_v31 import copy_verified

        legacy = LegacyPipeline(self.sessions)
        mapping = {'Red': ['SYNTH00001']}
        mapping_path = self.base / 'temporary-mapping.json'
        durable_json(mapping_path, mapping)
        frozen_mapping = mapping_path.read_bytes()
        plan = legacy.prepare(self.sid, 'images', output_root=self.output,
                              mapping_override=mapping, mapping_path=mapping_path)
        parked = self.output / 'independent-notes.txt'
        sidecar_data = b'created by another local application'
        notes = []

        def fail_after_copy(source, destination, expected):
            copy_verified(source, destination, expected)
            note = Path(destination).with_name(parked.name)
            note.write_bytes(sidecar_data)
            notes.append(note)
            raise OSError('synthetic error writing intermediate output')

        with patch('pipeline_v31.copy_verified', side_effect=fail_after_copy):
            failed = legacy.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn('暂存', failed['error'])
        note, = notes
        self.assertEqual(note.read_bytes(), sidecar_data)
        blocked = legacy.retry_package(plan['job_id'], background=False)
        self.assertEqual(blocked['status'], 'package-failed', blocked)
        self.assertEqual(note.read_bytes(), sidecar_data)
        note.rename(parked)
        durable_json(mapping_path, {'Red': ['SYNTH00002']})
        blocked = legacy.retry_package(plan['job_id'], background=False)
        self.assertEqual(blocked['status'], 'package-failed', blocked)
        self.assertIn('映射数据发生变化', blocked['error'])
        mapping_path.write_bytes(frozen_mapping)
        recovered = legacy.retry_package(plan['job_id'], background=False)
        self.assertEqual(recovered['status'], 'images-ready', recovered)
        self.assertEqual(Path(recovered['images_dir']), Path(plan['delivery_root']) / 'ASIN图片')
        self.assertEqual(sha256(Path(recovered['images_dir']) / 'SYNTH00001.MAIN.png'), self.original_hash)
        self.assertEqual(parked.read_bytes(), sidecar_data)
        self.assertFalse(list(self.output.glob('.building-images-' + plan['job_id'] + '*')))

    def test_legacy_zip_retry_publishes_the_exact_stage_from_the_saved_receipt(self):
        legacy = LegacyPipeline(self.sessions)
        plan = legacy.prepare(self.sid, 'package', output_root=self.output)
        child = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_V31_AFTER_ZIP_DELIVERY, str(SCRIPTS),
             str(self.workspace), plan['preview_id'], 'before'],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        job_id = plan['job_id']
        delivery = Path(plan['delivery_root'])
        receipt = legacy.task_path(job_id) / 'ordinary-zip-receipt.json'
        before = receipt.read_bytes()
        staged = self.output / ('.building-zip-' + job_id) / 'payload'
        self.assertFalse(delivery.exists())
        stage_id = staged.stat().st_ino
        parked = staged.with_name('original-payload')
        staged.rename(parked)
        refused = legacy.retry_package(job_id, background=False)
        self.assertEqual(refused['status'], 'package-failed', refused)
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse(delivery.exists())
        parked.rename(staged)
        recovered = legacy.retry_package(job_id, background=False)
        self.assertEqual(recovered['status'], 'packaged', recovered)
        self.assertEqual(delivery.stat().st_ino, stage_id)
        self.assertEqual(receipt.read_bytes(), before)

    def test_current_and_legacy_can_replay_a_pre_upgrade_receipt(self):
        legacy = LegacyPipeline(self.sessions)
        plan = legacy.prepare(self.sid, 'images', output_root=self.output)
        task = legacy.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'images-ready')
        job_id = task['task_id']
        preview = legacy.preview_output(job_id)
        token = preview['preview_id']
        journal = legacy.task_path(job_id) / 'task.json'
        receipt = journal.with_name('pack-' + token + '.json')
        folder = Path(task['delivery_root']) / ('ZIP-' + token[:12])
        folder.mkdir()
        old_zip = folder / 'ME42_ASIN_01.zip'
        image = Path(task['images_dir']) / 'SYNTH00001.MAIN.png'
        with ZipFile(old_zip, 'w') as archive:
            archive.write(image, image.name)
        # This is the original 3.1 receipt format before ZIP digests were recorded.
        durable_json(receipt, preview)
        durable_json(journal, dict(task, status='packaged', pack_preview_id=token,
                                   zip_output=str(folder), zip_files=[str(old_zip)]))
        self.assertEqual(legacy.pack_output(token, background=False)['zip_files'], [str(old_zip)])
        Image.new('RGB', (8, 6), 'blue').save(image)
        current = self.pipeline.preview_output(job_id)
        newer = self.pipeline.pack_output(current['preview_id'], background=False)
        self.assertEqual(newer['status'], 'packaged')
        self.assertEqual(newer['version'], '3.1.0')
        before = journal.read_bytes(), receipt.read_bytes(), sha256(old_zip)

        for pipeline in (legacy, self.pipeline):
            replayed = pipeline.pack_output(token, background=False)
            self.assertEqual(replayed['status'], 'packaged')
            self.assertEqual(replayed['zip_files'], [str(old_zip)])
            self.assertNotEqual(replayed['zip_files'], newer['zip_files'])
        self.assertEqual((journal.read_bytes(), receipt.read_bytes(), sha256(old_zip)), before)

    def test_replaying_latest_review_checks_delivered_zip_without_original_files(self):
        _, images = self.slot_images()
        token = self.pipeline.preview_output(images['task_id'])['preview_id']
        completed = self.pipeline.pack_output(token, background=False)
        self.assertEqual(completed['status'], 'packaged')
        archive = Path(completed['zip_files'][0])
        job = self.pipeline.task_path(images['task_id'])
        journal, receipt = job / 'task.json', job / ('pack-' + token + '.json')
        saved_journal, saved_receipt = journal.read_bytes(), receipt.read_bytes()
        original = archive.read_bytes()
        self.photo.rename(self.base / 'moved-original.png')
        Path(images['images_dir']).rename(self.base / 'moved-images')

        def replay(expected):
            result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                                     'output-package', '--workspace', str(self.workspace), '--preview-id', token],
                                    capture_output=True, encoding='utf8', timeout=20)
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            return json.loads(result.stdout)

        self.assertEqual(replay(0)['zip_files'], [str(archive)])
        parked = self.base / 'parked.zip'
        archive.rename(parked)
        self.assertTrue(replay(2)['error'])
        self.assertFalse(archive.exists())
        with ZipFile(archive, 'w') as replaced:
            with ZipFile(parked) as old:
                for member in old.namelist():
                    replaced.writestr(member, old.read(member))
            replaced.comment = b'different archive, same members'
        different = archive.read_bytes()
        self.assertTrue(replay(2)['error'])
        self.assertEqual(archive.read_bytes(), different)
        archive.unlink()
        parked.rename(archive)
        durable_json(receipt, {key: value for key, value in load_json(receipt).items() if key != 'packages'})
        self.assertIn('原交付摘要', replay(2)['error'])
        receipt.write_bytes(saved_receipt)
        self.assertEqual(replay(0)['zip_files'], [str(archive)])
        self.assertEqual((journal.read_bytes(), receipt.read_bytes(), archive.read_bytes()),
                         (saved_journal, saved_receipt, original))

    def test_naming_undo_preserves_unregistered_new_photos(self):
        for entry in ('workflow_v31.py', 'workflow_v34.py'):
            with self.subTest(entry=entry):
                root = self.base / entry / 'ME42'
                root.mkdir(parents=True)
                original = root / self.photo.name
                original.write_bytes(self.photo.read_bytes())
                fresh = root / 'Green new.png'

                def cli(command, *args, expected=0):
                    proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / entry),
                                           command, '--workspace', str(self.workspace), *args],
                                          capture_output=True, encoding='utf8', timeout=20)
                    self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
                    return json.loads(proc.stdout)

                sid = cli('open', '--root', root)['session_id']
                task = cli('run', '--session', sid, '--only-organize')
                self.assertEqual(task['status'], 'organized')
                Image.new('RGB', (3, 4), 'green').save(fresh)
                new_identity = fresh.stat().st_ino, sha256(fresh)
                original.write_bytes(b'occupied by an unrelated file')
                self.assertTrue(cli('undo', '--task', task['task_id'], expected=2)['error'])
                self.assertEqual(original.read_bytes(), b'occupied by an unrelated file')
                original.unlink()
                restored = cli('undo', '--task', task['task_id'])
                self.assertEqual(sha256(original), self.original_hash)
                self.assertEqual([row['source_path'] for row in restored['files']], [str(original)])
                self.assertEqual((fresh.stat().st_ino, sha256(fresh)), new_identity)

    def test_review_completed_in_live_process_recovers_after_final_status_write_failure(self):
        _, task = self.slot_images()
        job_id = task['task_id']
        journal = self.pipeline.task_path(job_id) / 'task.json'
        preview = self.pipeline.preview_output(job_id)['preview_id']
        other = Pipeline(Sessions(self.workspace))
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            accepted = self.pipeline.pack_output(preview)
        self.assertEqual(accepted['status'], 'running')
        self.assertIn(preview, self.pipeline.reviewed_pack_jobs)
        save = pipeline_v32.durable_json

        def fail_final_write(path, value):
            if path == journal and value.get('status') == 'packaged':
                if preview in self.pipeline.reviewed_pack_jobs:
                    self.assertEqual(self.pipeline.task(job_id)['status'], 'running')
                    self.assertEqual(other.task(job_id)['status'], 'running')
                raise PermissionError('synthetic terminal journal lock')
            return save(path, value)

        worker, = workers
        with patch.object(pipeline_v32, 'durable_json', fail_final_write):
            worker.run()
            with self.assertRaisesRegex(PermissionError, 'terminal journal lock'):
                self.pipeline.task(job_id)
        self.assertNotIn(preview, self.pipeline.reviewed_pack_jobs)
        still_running = load_json(journal)
        self.assertEqual(still_running['status'], 'running')
        self.assertEqual(still_running['worker_pid'], os.getpid())
        zip_path, = (Path(task['delivery_root']) / ('ZIP-' + preview[:12])).glob('*.zip')
        previous_output = zip_path.stat().st_ino, zip_path.stat().st_mtime_ns, sha256(zip_path)
        receipt = journal.with_name('pack-' + preview + '.json')
        original_receipt = receipt.read_bytes()

        status = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'status',
             '--workspace', str(self.workspace), '--session', self.sid],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(status.returncode, 0, status.stderr + status.stdout)
        recovered = next(item for item in json.loads(status.stdout)['recent_tasks'] if item['task_id'] == job_id)
        self.assertEqual(recovered['status'], 'packaged', recovered)
        self.assertEqual(other.task(job_id), recovered)
        self.assertEqual(recovered['zip_files'], [str(zip_path)])
        self.assertEqual((zip_path.stat().st_ino, zip_path.stat().st_mtime_ns, sha256(zip_path)), previous_output)
        self.assertEqual(receipt.read_bytes(), original_receipt)
        self.assertEqual(self.pipeline.task(job_id), recovered)

    def test_live_review_missing_a_publication_does_not_replace_previous_zip(self):
        _, task = self.slot_images()
        job_id = task['task_id']
        first = self.pipeline.preview_output(job_id)
        old = self.pipeline.pack_output(first['preview_id'], background=False)
        second = self.pipeline.preview_output(job_id)
        journal = self.pipeline.task_path(job_id) / 'task.json'
        save = pipeline_v32.durable_json

        def fail_terminal(path, value):
            if path == journal and value.get('status') == 'review-pack-failed':
                raise PermissionError('synthetic terminal lock')
            return save(path, value)

        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            self.pipeline.pack_output(second['preview_id'])
        with (patch('archive_stage.ArchiveStage.build', side_effect=OSError('synthetic write failure')),
              patch.object(pipeline_v32, 'durable_json', fail_terminal)):
            workers[0].run()
        failure = self.pipeline.task(job_id)
        self.assertEqual(failure['status'], 'review-pack-failed', failure)
        self.assertEqual(failure['zip_files'], old['zip_files'])
        self.assertTrue(Path(old['zip_files'][0]).is_file())

    def test_replaying_an_older_slot_zip_retains_the_frozen_display_metadata(self):
        plan, task = self.slot_images()
        job_id = task['task_id']
        first = self.pipeline.preview_output(job_id)
        archive_a = self.pipeline.pack_output(first['preview_id'], background=False)
        file = Path(task['images_dir']) / 'SYNTH00001.MAIN.png'
        Image.new('RGB', (8, 6), 'blue').save(file)
        second = self.pipeline.preview_output(job_id)
        archive_b = self.pipeline.pack_output(second['preview_id'], background=False)
        journal = self.pipeline.task_path(job_id) / 'task.json'
        before = journal.read_bytes()

        with patch.object(self.pipeline, 'task', side_effect=AssertionError('historical replay queried the active B status')):
            replay = self.pipeline.pack_output(first['preview_id'], background=False)
        self.assertEqual(replay['operation'], 'export-only')
        self.assertEqual((replay['colors'], replay['slots'], replay['missing']),
                         (plan['colors'], plan['slots'], plan['missing']))
        self.assertEqual(replay['zip_files'], archive_a['zip_files'])
        self.assertNotEqual(replay['zip_files'], archive_b['zip_files'])
        self.assertEqual(journal.read_bytes(), before)
        with ZipFile(replay['zip_files'][0]) as archive:
            self.assertEqual(archive.read(file.name), self.photo.read_bytes())


if __name__ == '__main__':
    unittest.main()
