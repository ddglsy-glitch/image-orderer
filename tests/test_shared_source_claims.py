"""Use private synthetic directories and separate processes to check the Windows registry."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / 'app' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, sha256
import picture_move
from pipeline_v3 import Pipeline as OriginalPipeline
from pipeline_v34 import Pipeline
from rename_files import apply_plan, durable_json, undo
from root_journal import pending_directory, registered_drop_stage, track_drop
from session_v3 import identity
from session_v34 import Sessions
import source_claims


@unittest.skipUnless(os.name == 'nt', 'Windows machine-wide source claims')
class SharedSourceClaimsTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory(prefix='io-synthetic-machine-'))
        self.base = Path(temp).resolve()
        self.machine = self.base / 'machine'
        self.source = self.base / 'source'
        self.child_folder = self.source / 'child'
        self.other = self.base / 'other'
        self.account_a = self.base / 'profile-A'
        self.account_b = self.base / 'profile-B'
        self.job_a = self.base / 'private-workspace-A' / 'job'
        self.job_b = self.base / 'private-workspace-B' / 'job'
        for path in (self.machine, self.child_folder, self.other, self.job_a, self.job_b):
            path.mkdir(parents=True)
        self.mutex = r'Global\ImageOrderer-synthetic-' + uuid4().hex
        self.enterContext(patch.object(source_claims, 'MUTEX_NAME', self.mutex))
        self.enterContext(patch.object(source_claims, 'program_data', return_value=self.machine))
        self.enterContext(patch.object(source_claims, 'enabled', return_value=True))
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.account_a)))

    def child(self, journal, root, profile, mode):
        script = """
from pathlib import Path
from unittest.mock import patch
import os
import sys
scripts, machine, mutex, journal, root, profile, mode = sys.argv[1:]
sys.path.insert(0, scripts)
from image_zip import InputError
import source_claims as claims
with patch.object(claims, 'program_data', return_value=Path(machine)), \
     patch.object(claims, 'enabled', return_value=True), \
     patch.object(claims, 'MUTEX_NAME', mutex), \
     patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=profile):
    try:
        if mode == 'observe':
            print('starting', flush=True)
        with claims.reserve(Path(journal), [Path(root)]):
            if mode == 'hold':
                print('checked', flush=True)
                sys.stdin.readline()
        if mode == 'crash':
            os._exit(51)
        print('admitted', flush=True)
    except InputError as error:
        print(error, flush=True)
        sys.exit(52)
"""
        child = subprocess.Popen([
            sys.executable, '-B', '-X', 'utf8', '-c', script, str(SCRIPTS), str(self.machine),
            self.mutex, str(journal), str(root), str(profile), mode,
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding='utf-8')
        self.addCleanup(self._close_child, child)
        return child

    @staticmethod
    def _close_child(child):
        if child.poll() is None:
            child.terminate()
        child.communicate(timeout=10)

    def test_mutex_admission_and_persistent_reservations_span_mock_profiles(self):
        first = self.job_a / 'organize-record.json'
        second = self.job_b / 'rename-record.json'
        writer = self.child(first, self.child_folder, self.account_a, 'hold')
        ready = writer.stdout.readline().strip()
        if not ready:
            self.fail(writer.communicate(timeout=15)[1])
        self.assertEqual(ready, 'checked')
        other = self.child(second, self.source, self.account_b, 'observe')
        self.assertEqual(other.stdout.readline().strip(), 'starting')
        writer.stdin.write('\n')
        writer.stdin.flush()
        output, error = writer.communicate(timeout=15)
        self.assertEqual((writer.returncode, output.strip()), (0, 'admitted'), error)
        output, error = other.communicate(timeout=15)
        self.assertEqual(other.returncode, 52, error)
        self.assertIn(source_claims.OVERLAP_ERROR, output)
        self.assertNotIn('private-workspace', output)

        source_claims.release(first)
        crashed = self.child(first, self.source, self.account_a, 'crash')
        _, error = crashed.communicate(timeout=15)
        self.assertEqual(crashed.returncode, 51, error)
        with patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.account_b)):
            with self.assertRaisesRegex(InputError, '等待恢复'):
                with source_claims.reserve(second, [self.child_folder]):
                    self.fail('the foreign marker still owns the descendant')
            with source_claims.reserve(second, [self.other]):
                pass
            source_claims.release(second)
        source_claims.release(first)
        with source_claims.reserve(second, [self.child_folder]):
            pass
        source_claims.release(second)

    def test_private_rename_and_shared_drop_register_without_revealing_paths(self):
        journal = self.job_a / 'rename-record.json'
        record = {'root': str(self.source), 'status': 'moving', 'entries': [
            {'old': 'Red-front.png', 'new': 'Red-1.png', 'file_id': [1, 2], 'size': 3, 'sha256': 'synthetic'}
        ]}
        durable_json(journal, record)
        marker, = source_claims.registry_directory().glob('*.claim')
        stored = marker.read_text(encoding='utf-8')
        self.assertEqual(set(json.loads(stored)), {'roots', 'lineage'})
        for private in (str(self.source), 'Red-front.png', 'private-workspace', 'synthetic'):
            self.assertNotIn(private, stored)
        with patch.object(source_claims, 'account_key', return_value='another-account'):
            with self.assertRaisesRegex(InputError, '等待恢复'):
                with source_claims.reserve(journal, [self.source]):
                    self.fail('a shared journal path does not make the second account its owner')
            source_claims.release(journal)
        self.assertTrue(marker.is_file())
        drop = self.job_b / 'drop-pending.json'
        with patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.account_b)):
            with self.assertRaisesRegex(InputError, '等待恢复'):
                track_drop(drop, self.child_folder, 'synthetic-drop')
        durable_json(journal, dict(record, status='applied'))
        stage = self.child_folder / ('.glassbox-drop-' + '1' * 32)
        with patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.account_b)):
            track_drop(drop, self.child_folder, 'synthetic-drop', stage=stage)
        self.assertTrue(registered_drop_stage(stage, 'synthetic-drop'))
        self.assertFalse(registered_drop_stage(stage.with_name('a-different-folder'), 'synthetic-drop'))
        with self.assertRaisesRegex(InputError, '等待恢复'):
            durable_json(journal, record)
        self.assertEqual(json.loads(journal.read_text(encoding='utf-8'))['status'], 'applied')
        with patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.account_b)):
            track_drop(drop, self.child_folder, 'synthetic-drop', finished=True)
        self.assertFalse(list(source_claims.registry_directory().glob('*.claim')))

    def test_old_staged_renames_release_shared_claim_after_recovery_in_a_fresh_profile(self):
        cases = (('ordinary-3.0', False), ('old-page', False),
                 ('ordinary-3.0', True), ('old-page', True))
        for kind, release_delayed in cases:
            with self.subTest(kind=kind, release_delayed=release_delayed):
                label = kind + ('-delayed' if release_delayed else '')
                workspace = self.base / label
                root = self.source / label
                root.mkdir()
                photo = root / 'Red (1).png'
                Image.new('RGB', (4, 3), 'red').save(photo)
                original = identity(photo)
                digest = sha256(photo)

                def interrupted_stage(source, destination, entry):
                    picture_move.move_picture_verified(source, destination, entry)
                    if destination.name.startswith('.__glassbox_'):
                        raise SystemExit(51)

                with patch.object(source_claims, 'enabled', return_value=False):
                    if kind == 'ordinary-3.0':
                        sessions = Sessions(workspace)
                        initial = OriginalPipeline(sessions)
                        sid = sessions.open_root(root)['session_id']
                        plan = initial.prepare(sid, 'organize')
                        job_id = plan['job_id']
                        record = initial.task_path(job_id) / 'organize-record.json'
                        mover = 'pipeline_v3.move_picture_verified'
                        with patch(mover, side_effect=interrupted_stage):
                            with self.assertRaises(SystemExit):
                                initial.start(plan['preview_id'], background=False)
                    else:
                        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                                    'operation': 'rename-only', 'folder_name': root.name,
                                    'files': [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': digest}],
                                    'renames': [{'source': photo.name, 'target': 'Red-1.png'}]}
                        record = workspace / 'rename-record.json'
                        mover = 'rename_files.move_picture_verified'
                        with patch(mover, side_effect=interrupted_stage):
                            with self.assertRaises(SystemExit):
                                apply_plan(root, manifest, workspace)

                self.assertFalse(photo.exists())
                staged, = root.glob('*.tmp')
                self.assertEqual(identity(staged), original)
                marker = source_claims.registry_directory() / source_claims._marker_name(record, None)
                self.assertFalse(marker.exists())

                def move_with_claim(source, destination, entry):
                    if source.parent == root:
                        self.assertTrue(marker.is_file())
                    return picture_move.move_picture_verified(source, destination, entry)

                def release_unavailable(*, create=True):
                    if not create:
                        raise PermissionError('synthetic transient registry ACL')
                    return registry_directory(create=create)

                registry_directory = source_claims.registry_directory
                if release_delayed:
                    account = self.base / ('fresh-' + label)
                    release_failure = patch.object(source_claims, 'registry_directory', side_effect=release_unavailable)
                else:
                    account = self.account_b
                    release_failure = nullcontext()

                with patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(account)):
                    self.assertFalse(list(pending_directory().glob('*.rename-pending')))
                    with release_failure, patch(mover, side_effect=move_with_claim):
                        if kind == 'ordinary-3.0':
                            Pipeline(Sessions(workspace)).undo(job_id)
                        else:
                            self.assertEqual(undo(record)['status'], 'undone')
                    self.assertEqual((identity(photo), sha256(photo)), (original, digest))
                    self.assertFalse(staged.exists())
                    if release_delayed:
                        self.assertTrue(marker.is_file())
                        self.assertEqual(len(list(pending_directory().glob('*.rename-pending'))), 1)
                        new = Pipeline(Sessions(self.job_b / label))
                        draft = new.sessions.open_root(root)
                        next_plan = new.prepare(draft['session_id'], 'organize')
                        self.assertTrue(next_plan['entries'])
                    self.assertFalse(list(pending_directory().glob('*.rename-pending')))
                    self.assertFalse(marker.exists())
                    subsequent = self.job_b / 'fresh-rename-record.json'
                    with source_claims.reserve(subsequent, [root]):
                        pass
                    source_claims.release(subsequent)

    def test_refused_shared_drop_does_not_block_read_only_exports(self):
        root = self.base / 'ME42 photos'
        root.mkdir()
        original = root / 'Red-1.png'
        incoming = self.other / 'Red-2.png'
        Image.new('RGB', (4, 3), 'red').save(original)
        Image.new('RGB', (4, 3), 'pink').save(incoming)
        output = self.base / 'deliveries'
        output.mkdir()
        sessions = Sessions(self.base / 'workspace')
        sessions.set_output(output)
        report = self.base / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf-8')
        reports = Reports(sessions)
        reports.apply(reports.preview(report)['preview_id'])
        sid = sessions.open_root(root)['session_id']
        pending = sessions.file(sid).with_name('drop-pending.json')
        drops, pipeline = Drops(sessions), Pipeline(sessions)
        preview = drops.preview([str(incoming)], sid)
        self.assertEqual(preview['copy_count'], 1)
        before = (identity(original), sha256(original))

        with patch.object(source_claims, 'registry_directory', side_effect=PermissionError('synthetic ACL')):
            with self.assertRaisesRegex(InputError, 'ProgramData'):
                drops.apply(preview['preview_id'])
            self.assertNotIn('drop_recovery_warning', sessions.load(sid))
            self.assertFalse(pending.exists())
            self.assertEqual(list(root.iterdir()), [original])
            plan = pipeline.exports.prepare(sid, 'package', slots=['MAIN'])
            exported = pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(exported['status'], 'packaged', exported)
            self.assertTrue(Path(exported['zip_files'][0]).is_file())

        copied = drops.apply(preview['preview_id'])
        self.assertEqual(copied['added_count'], 1)
        self.assertEqual((identity(original), sha256(original)), before)
        self.assertFalse(pending.exists())
        self.assertFalse(list(source_claims.registry_directory().glob('*.claim')))

    def test_unavailable_shared_storage_fails_before_the_rename_journal_changes(self):
        journal = self.job_a / 'rename-record.json'
        record = {'root': str(self.source), 'status': 'moving', 'entries': [{'old': 'a.png', 'new': 'b.png'}]}
        with patch.object(source_claims, 'registry_directory', side_effect=PermissionError('synthetic ACL')):
            with self.assertRaisesRegex(InputError, 'ProgramData'):
                durable_json(journal, record)
            self.assertFalse(journal.exists())
            private_copy = self.job_a / 'drop-pending.json'
            track_drop(private_copy, self.source, 'private-copy', shared=False)
            track_drop(private_copy, self.source, 'private-copy', shared=False, finished=True)
