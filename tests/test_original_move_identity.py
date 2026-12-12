"""Synthetic concurrent edits at approved original-file move boundaries."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

import picture_move
from catalog_v31 import Reports
from image_zip import InputError, load_json, sha256
from pipeline_v3 import Pipeline as OriginalPipeline
from pipeline_v31 import Pipeline as RetainedPipeline
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import apply_plan, undo
from session_v3 import identity
from session_v34 import Sessions


class OriginalMoveIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='image-orderer-move-identity-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        patcher = patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.home / 'coordination'))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sessions = Sessions(self.home / 'workspace')
        self.pipeline = Pipeline(self.sessions)

    def photos(self, name):
        root = self.home / name
        root.mkdir()
        red, blue = root / 'Red (1).png', root / 'Blue (1).png'
        Image.new('RGB', (3, 4), 'red').save(red)
        Image.new('RGB', (3, 4), 'blue').save(blue)
        return root, (red, blue)

    def legacy_manifest(self, root, photos):
        return {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                'operation': 'rename-only', 'folder_name': root.name,
                'files': [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                          for path in photos],
                'renames': [{'source': path.name, 'target': 'renamed-' + path.name} for path in photos]}

    @staticmethod
    def fat_volume():
        def get_volume_info(*args):
            args[-2].value = 'FAT32'
            return True

        return patch('picture_move._get_volume_info', side_effect=get_volume_info, create=True)

    @unittest.skipUnless(os.name == 'nt', 'Windows volume metadata')
    def test_file_system_guard_applies_only_when_moving_originals(self):
        root, photos = self.photos('ME42 photos')
        other, _ = self.photos('ME42 alternate')
        output = self.home / 'output'
        output.mkdir()
        self.sessions.set_output(output)
        report = self.home / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\nME42-Blue-M\tSYNTH00002\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        originals = {photo: identity(photo) for photo in photos}
        preparation = Preparation(self.sessions, self.pipeline)

        with self.fat_volume() as filesystem:
            draft = self.sessions.open_root(root)
            sid = draft['session_id']
            plan = self.pipeline.exports.prepare(sid, 'package', slots=['MAIN'])
            packaged = self.pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(packaged['status'], 'packaged', packaged)
            merge = preparation.prepare('merge', sources=[root, other], output_root=output)
            merged = preparation.start(merge['preview_id'], background=False)
            self.assertEqual(merged['status'], 'merge-ready', merged)
            self.assertEqual(len(list(Path(merged['destination']).iterdir())), 4)
            filesystem.assert_not_called()

            for engine_type in (OriginalPipeline, RetainedPipeline, Pipeline):
                with self.subTest(engine=engine_type.__module__), self.assertRaisesRegex(InputError, 'FAT32'):
                    engine_type(self.sessions).prepare(sid, 'organize')
            with self.assertRaisesRegex(InputError, 'FAT32'):
                preparation.prepare('suffix', root=root, suffix='-test')
            with self.assertRaisesRegex(InputError, 'FAT32'):
                apply_plan(root, self.legacy_manifest(root, photos), self.home / 'legacy-job')
            self.assertTrue(filesystem.called)
        self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, originals)

    @unittest.skipUnless(os.name == 'nt', 'Windows volume metadata')
    def test_file_system_guard_is_rechecked_on_frozen_execution_and_undo(self):
        root, photos = self.photos('frozen-volume')
        draft = self.sessions.open_root(root)
        sid = draft['session_id']
        originals = {photo: identity(photo) for photo in photos}
        preparation = Preparation(self.sessions, self.pipeline)
        ordinary = self.pipeline.prepare(sid, 'organize')
        suffix_root, suffix_photos = self.photos('frozen-suffix-volume')
        suffix_originals = {photo: identity(photo) for photo in suffix_photos}
        suffix = preparation.prepare('suffix', root=suffix_root, suffix='-test')

        with self.fat_volume():
            for engine, plan, status in ((self.pipeline, ordinary, 'organize-failed'),
                                         (preparation, suffix, 'prepare-failed')):
                with self.subTest(status=status):
                    task = engine.start(plan['preview_id'], background=False)
                    self.assertEqual(task['status'], status, task)
                    self.assertIn('FAT32', task['error'])
        self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, originals)
        self.assertEqual({photo: identity(photo) for photo in suffix_root.iterdir()}, suffix_originals)

        for mode in ('ordinary', 'suffix', 'legacy'):
            with self.subTest(mode=mode):
                if mode == 'ordinary':
                    plan = self.pipeline.prepare(sid, 'organize')
                    result = self.pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(result['status'], 'organized', result)
                    restore = self.pipeline.undo
                    undo_arg = result['task_id']
                elif mode == 'suffix':
                    plan = preparation.prepare('suffix', root=root, suffix='-test')
                    result = preparation.start(plan['preview_id'], background=False)
                    self.assertEqual(result['status'], 'renamed', result)
                    restore = preparation.undo
                    undo_arg = result['task_id']
                else:
                    restore = undo
                    undo_arg, _ = apply_plan(root, self.legacy_manifest(root, photos), self.home / 'legacy-job')
                current = {photo: identity(photo) for photo in root.iterdir()}
                self.assertNotEqual(current.keys(), originals.keys())
                with self.fat_volume(), self.assertRaisesRegex(InputError, 'FAT32'):
                    restore(undo_arg)
                self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, current)
                restore(undo_arg)
                self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, originals)

    @unittest.skipUnless(os.name == 'nt', 'Windows volume metadata')
    def test_incomplete_move_waits_to_restore_originals_on_a_supported_volume(self):
        root, photos = self.photos('recover-volume')
        originals = {photo: identity(photo) for photo in photos}
        sid = self.sessions.open_root(root)['session_id']
        plan = self.pipeline.prepare(sid, 'organize')

        def stop_after_stage(source, destination, entry):
            picture_move.move_picture_verified(source, destination, entry)
            raise SystemExit(73)

        with patch('pipeline_v3.move_picture_verified', side_effect=stop_after_stage):
            with self.assertRaises(SystemExit):
                self.pipeline.start(plan['preview_id'], background=False)
        staged = {photo: identity(photo) for photo in root.iterdir()}
        self.assertNotEqual(staged.keys(), originals.keys())
        self.assertEqual(set(map(tuple, staged.values())), set(map(tuple, originals.values())))

        with self.fat_volume(), self.assertRaisesRegex(InputError, 'FAT32'):
            self.pipeline.undo(plan['job_id'])
        self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, staged)
        self.pipeline.undo(plan['job_id'])
        self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, originals)

    def external_edit(self, statement, *paths):
        command = ['from pathlib import Path', 'from shutil import copyfile', 'import sys',
                   'source, target = map(Path, sys.argv[1:])', statement]
        return subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', '\n'.join(command), *map(str, paths)],
                              capture_output=True, text=True, encoding='utf-8', timeout=15)

    def test_suffix_undo_respects_later_batches_that_reuse_the_same_names(self):
        root, photos = self.photos('suffix-history')
        sources = [path.rename(root / (color + '-1.png')) for path, color in zip(photos, ('Red', 'Blue'))]
        original_ids = {path: identity(path) for path in sources}
        sid = self.sessions.open_root(root)['session_id']
        prep = Preparation(self.sessions, self.pipeline)

        def add_suffix():
            plan = prep.prepare('suffix', root=root, suffix='-')
            return prep.start(plan['preview_id'], background=False)['task_id']

        first = add_suffix()
        plan = self.pipeline.prepare(sid, 'organize')
        middle = self.pipeline.start(plan['preview_id'], background=False)['task_id']
        for newer in (None, 'suffix'):
            last = add_suffix() if newer else None
            before = self.sessions.load(sid)
            with self.assertRaisesRegex(InputError, '先撤销较新'):
                prep.undo(first)
            self.assertEqual(prep.task(first)['status'], 'renamed')
            self.assertEqual(before, self.sessions.load(sid))
            if last:
                prep.undo(last)
        self.pipeline.undo(middle)
        self.assertEqual(prep.undo(first)['status'], 'undone')
        self.assertEqual({path: identity(path) for path in sources}, original_ids)

    def test_old_page_undo_cannot_consume_a_later_rename_back_to_the_initial_name(self):
        root, photos = self.photos('legacy-history')

        def rename_batch(name, pairs):
            manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                        'operation': 'rename-only', 'folder_name': root.name,
                        'files': [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                                  for path in root.iterdir()],
                        'renames': [{'source': old, 'target': new} for old, new in pairs]}
            return apply_plan(root, manifest, self.home / name)[0]

        pairs = [(path.name, 'renamed-' + path.name) for path in photos]
        first = rename_batch('first', pairs)
        second = rename_batch('second', [(new, old) for old, new in pairs])
        with self.assertRaisesRegex(InputError, '先撤销较新'):
            undo(first)
        self.assertEqual(load_json(first)['status'], 'applied')
        self.assertEqual(undo(second)['status'], 'undone')
        self.assertEqual(undo(first)['status'], 'undone')
        self.assertEqual(set(root.iterdir()), set(photos))

    def test_ordinary_undo_tracks_newer_renames_from_a_different_draft(self):
        for engine in (OriginalPipeline, RetainedPipeline, Pipeline):
            with self.subTest(engine=engine.__module__):
                root, photos = self.photos(engine.__module__)
                initial = {photo: identity(photo) for photo in photos}
                first_draft = self.sessions.open_root(root)
                first_engine = engine(self.sessions)
                first = first_engine.start(
                    first_engine.prepare(first_draft['session_id'], 'organize')['preview_id'],
                    background=False)
                self.assertEqual(first['status'], 'organized')
                prep = Preparation(self.sessions, self.pipeline)
                suffix = prep.start(prep.prepare('suffix', root=root, suffix='-')['preview_id'],
                                    background=False)
                self.assertEqual(suffix['status'], 'renamed')
                second_draft = self.sessions.open_root(root)
                second = self.pipeline.start(
                    self.pipeline.prepare(second_draft['session_id'], 'organize')['preview_id'],
                    background=False)
                self.assertEqual(second['status'], 'organized')
                restored_spelling = {photo: identity(photo) for photo in root.iterdir()}
                self.assertEqual(set(restored_spelling), {root / 'Red-1.png', root / 'Blue-1.png'})

                self.assertIsNone(self.pipeline.session_batch_links(first_draft['session_id'])['undo_job'])
                with self.assertRaisesRegex(InputError, '请先撤销较新'):
                    self.pipeline.undo(first['task_id'])
                self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, restored_spelling)
                self.assertEqual(self.pipeline.task(first['task_id'])['status'], 'organized')
                self.assertEqual(self.pipeline.session_batch_links(second_draft['session_id'])['undo_job'],
                                 second['task_id'])

                self.pipeline.undo(second['task_id'])
                prep.undo(suffix['task_id'])
                self.assertEqual(self.pipeline.session_batch_links(first_draft['session_id'])['undo_job'],
                                 first['task_id'])
                self.pipeline.undo(first['task_id'])
                self.assertEqual({photo: identity(photo) for photo in root.iterdir()}, initial)

    def test_legacy_archive_undo_waits_for_newer_batches_that_restore_its_name(self):
        root, (original, _) = self.photos('legacy-archive-history')
        original = original.rename(root / 'Red-1.png')
        expected_id = identity(original)
        draft = self.sessions.open_root(root)
        sid = draft['session_id']
        self.sessions.update(sid, {'revision': draft['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(original) else row for row in draft['files']
        ]})

        legacy_engine = OriginalPipeline(self.sessions)
        legacy_plan = legacy_engine.prepare(sid, 'organize')
        legacy = legacy_engine.start(legacy_plan['preview_id'], background=False)
        self.assertEqual(legacy['status'], 'organized', legacy)
        archived = Path(next(row['new'] for row in legacy_plan['entries'] if row['old'] == str(original)))
        self.assertEqual(archived.name, original.name)
        self.assertEqual(identity(archived), expected_id)

        prep = Preparation(self.sessions, self.pipeline)
        suffix_plan = prep.prepare('suffix', root=archived.parent, suffix='-')
        suffix = prep.start(suffix_plan['preview_id'], background=False)
        self.assertEqual(suffix['status'], 'renamed', suffix)
        newer_draft = self.sessions.open_root(archived.parent)
        newer_plan = self.pipeline.prepare(newer_draft['session_id'], 'organize')
        newer = self.pipeline.start(newer_plan['preview_id'], background=False)
        self.assertEqual(newer['status'], 'organized', newer)
        self.assertEqual(identity(archived), expected_id)

        job_id = legacy['task_id']
        with self.assertRaisesRegex(InputError, '请先撤销较新'):
            self.pipeline.undo(job_id)
        self.assertIsNone(self.pipeline.session_batch_links(sid)['undo_job'])
        self.assertFalse(original.exists())
        self.assertEqual(identity(archived), expected_id)
        self.assertEqual(self.pipeline.task(job_id)['status'], 'organized')

        self.pipeline.undo(newer['task_id'])
        prep.undo(suffix['task_id'])
        self.assertEqual(self.pipeline.session_batch_links(sid)['undo_job'], job_id)
        self.pipeline.undo(job_id)
        self.assertEqual(identity(original), expected_id)
        self.assertFalse(archived.exists())

    def displace(self, source, held):
        expected = identity(source)
        result = self.external_edit('source.rename(target); copyfile(target, source)', source, held)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual(identity(source), expected)
        self.assertEqual(identity(held), expected)
        self.assertEqual(sha256(source), sha256(held))
        return identity(source)

    def test_ordinary_stage_and_final_move_reject_a_different_file_and_recover_known_originals(self):
        for boundary in ('source', 'staged', 'known-name'):
            with self.subTest(boundary=boundary):
                root, photos = self.photos(boundary)
                originals = {path: identity(path) for path in photos}
                state = self.sessions.open_root(root)
                plan = self.pipeline.prepare(state['session_id'], 'organize')
                first, second = plan['entries']
                allowed_source = Path(second['old'])
                known_name = boundary == 'known-name'
                held = Path(second['new']) if known_name else self.home / (boundary + '-held.png')
                displaced = []

                def replace_before_move(source, destination, entry):
                    staged = source.name.startswith('.__glassbox_v3_')
                    if entry['id'] == second['id'] and not displaced and staged == (boundary == 'staged'):
                        self.assertFalse(Path(first['old']).exists())
                        displaced.append((source, self.displace(source, held)))
                    return picture_move.move_picture_verified(source, destination, entry)

                with patch('pipeline_v3.move_picture_verified', side_effect=replace_before_move):
                    failed = self.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(failed['status'], 'organize-failed', failed)
                self.assertEqual(failed['recovery_status'], 'needs-recovery')
                self.assertIn('图片缺失或已改动', failed['error'])
                replacement, foreign_id = displaced[0]
                self.assertEqual(identity(replacement), foreign_id)
                self.assertEqual(identity(Path(first['old'])), originals[Path(first['old'])])
                self.assertFalse(Path(first['new']).exists())
                self.assertEqual(Path(second['new']).exists(), known_name)

                preserved = replacement.rename(self.home / (boundary + '-preserved.png'))
                if not known_name:
                    held.rename(replacement)
                self.pipeline.undo(plan['job_id'])
                self.assertEqual({path: identity(path) for path in photos}, originals)
                self.assertEqual(identity(allowed_source), originals[allowed_source])
                self.assertEqual(identity(preserved), foreign_id)
                self.assertFalse(list(root.glob('.__glassbox_v3_*')))

    def test_legacy_undo_retains_a_replaced_second_source_and_can_resume(self):
        root, photos = self.photos('legacy')
        originals = {path: identity(path) for path in photos}
        targets = ['chosen-red.png', 'chosen-blue.png']
        manifest = {
            'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
            'operation': 'rename-only', 'folder_name': root.name,
            'files': [{'path': p.name, 'size': p.stat().st_size, 'sha256': sha256(p)} for p in photos],
            'renames': [{'source': p.name, 'target': target} for p, target in zip(photos, targets)],
        }
        log, _ = apply_plan(root, manifest, self.home / 'legacy-history')
        replacement = root / targets[1]
        held = self.home / 'legacy-held.png'
        displaced = []

        def replace_before_move(source, destination, entry):
            if source == replacement and not displaced:
                displaced.append(self.displace(source, held))
            return picture_move.move_picture_verified(source, destination, entry)

        with patch('rename_files.move_picture_verified', side_effect=replace_before_move):
            with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
                undo(log)
        self.assertEqual(load_json(log)['status'], 'needs-recovery')
        self.assertEqual(identity(replacement), displaced[0])
        temporary = root / load_json(log)['entries'][0]['temporary']
        self.assertEqual(identity(temporary), originals[photos[0]])

        with self.assertRaisesRegex(InputError, '找不到唯一且未改动'):
            undo(log)
        self.assertEqual(identity(photos[0]), originals[photos[0]])
        self.assertFalse(temporary.exists())
        self.assertEqual(identity(replacement), displaced[0])
        parked = replacement.rename(self.home / 'legacy-preserved.png')
        held.rename(replacement)
        self.assertEqual(undo(log)['status'], 'undone')
        self.assertEqual({path: identity(path) for path in photos}, originals)
        self.assertEqual(identity(parked), displaced[0])

    @unittest.skipUnless(os.name == 'nt', 'Windows handle-bound move')
    def test_windows_handle_prevents_source_replacement_and_refuses_a_new_destination_occupant(self):
        for create_destination in (False, True):
            with self.subTest(create_destination=create_destination):
                root, (source, _) = self.photos('attached' if create_destination else 'locked')
                expected = {'file_id': identity(source), 'size': source.stat().st_size, 'sha256': sha256(source)}
                destination = root / '核验-😀.png'
                held = self.home / 'locked-preflight.png'
                check = picture_move._require_verified
                attempts = []

                def compete_after_verification(stream, path, entry):
                    result = check(stream, path, entry)
                    blocked = self.external_edit(
                        "try:\n    source.rename(target)\nexcept PermissionError as exc:\n    sys.exit(exc.winerror)",
                        source, held,
                    )
                    attempts.append(blocked.returncode)
                    self.assertEqual(blocked.returncode, 32, blocked.stdout + blocked.stderr)
                    if create_destination:
                        posted = self.external_edit("target.write_bytes(b'independent output')", source, destination)
                        self.assertEqual(posted.returncode, 0, posted.stdout + posted.stderr)
                    return result

                with patch('picture_move._require_verified', side_effect=compete_after_verification):
                    if create_destination:
                        with self.assertRaises(FileExistsError):
                            picture_move.move_picture_verified(source, destination, expected)
                        self.assertEqual(identity(source), expected['file_id'])
                        self.assertEqual(destination.read_bytes(), b'independent output')
                    else:
                        picture_move.move_picture_verified(source, destination, expected)
                        self.assertFalse(source.exists())
                        self.assertEqual(identity(destination), expected['file_id'])
                self.assertEqual(attempts, [32])
                self.assertFalse(held.exists())

    def test_move_rechecks_hash_even_when_identity_and_size_still_match(self):
        root, (source, _) = self.photos('changed bytes')
        expected = {'file_id': identity(source), 'size': source.stat().st_size, 'sha256': sha256(source)}
        contents = source.read_bytes()
        changed = contents[:-1] + bytes([contents[-1] ^ 1])
        source.write_bytes(changed)
        self.assertEqual(identity(source), expected['file_id'])
        destination = root / 'approved.png'
        with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
            picture_move.move_picture_verified(source, destination, expected)
        self.assertEqual(source.read_bytes(), changed)
        self.assertFalse(destination.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows directory sharing')
    def test_new_archive_parent_is_pinned_while_its_original_is_hashed(self):
        root, (first, extra) = self.photos('archive-parent')
        state = self.sessions.open_root(root)
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(extra) else row for row in state['files']]})
        plan = self.pipeline.prepare(sid, 'organize')
        moved = next(row for row in plan['entries'] if row['old'] == str(extra))
        archived = Path(moved['new'])
        self.assertFalse(archived.parent.exists())
        original = identity(extra)
        attempts = []
        verify = picture_move._require_verified

        def check_sharing(stream, source, entry):
            if entry.get('id') == moved['id'] and source.name.startswith('.__glassbox_') and archived.parent.exists():
                parked = archived.parent.with_name('renamed-parent')
                try:
                    archived.parent.rename(parked)
                except PermissionError as exc:
                    attempts.append(exc.winerror)
                else:
                    parked.rename(archived.parent)
                    self.fail('The archive parent was released before verifying the source')
            return verify(stream, source, entry)

        with patch.object(picture_move, '_require_verified', side_effect=check_sharing):
            done = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(done['status'], 'organized', done)
        self.assertEqual(len(attempts), 1)
        self.assertIn(attempts[0], (5, 32))
        self.assertEqual(identity(archived), original)

    @unittest.skipUnless(os.name == 'nt', 'Windows volume-local moves')
    def test_volume_boundary_error_restores_staged_originals(self):
        import ctypes
        root, originals = self.photos('volume-boundary')
        first, extra = originals
        proofs = [(identity(p), p.read_bytes()) for p in originals]
        state = self.sessions.open_root(root)
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(extra) else row for row in state['files']]})
        plan = self.pipeline.prepare(sid, 'organize')
        destination = Path(next(entry['new'] for entry in plan['entries'] if entry['old'] == str(extra)))
        set_info = picture_move._set_file_info
        refused = []

        def simulate_volume_boundary(handle, operation, buffer, length):
            if operation == picture_move.FILE_RENAME_INFO_CLASS:
                info = picture_move.FileRenameInfo.from_buffer(buffer)
                offset = picture_move.FileRenameInfo.FileName.offset
                name = ctypes.string_at(ctypes.addressof(buffer) + offset, info.FileNameLength).decode('utf-16-le')
                if name == picture_move._extended_path(destination):
                    refused.append(name)
                    ctypes.set_last_error(17)  # ERROR_NOT_SAME_DEVICE
                    return 0
            return set_info(handle, operation, buffer, length)

        with patch.object(picture_move, '_set_file_info', side_effect=simulate_volume_boundary):
            done = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(done['status'], 'organize-failed')
        self.assertEqual(len(refused), 1)
        self.assertFalse(destination.exists())
        self.assertEqual([(identity(p), p.read_bytes()) for p in originals], proofs)
        self.assertEqual(list(root.glob('.__glassbox_*')), [])
