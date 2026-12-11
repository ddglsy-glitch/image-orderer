"""Exercise ordinary and extended Windows paths against the same disposable sources."""
import hashlib
import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts'))
sys.path.insert(0, str(SCRIPTS))
from catalog_v31 import Reports
from image_zip import InputError
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
import root_journal
from session_v3 import archive_directory
from session_v34 import Sessions
from task_journal import file_claim


def extended(path):
    value = str(path.absolute())
    return Path('\\\\?\\UNC\\' + value[2:] if value.startswith('\\\\') else '\\\\?\\' + value)


def legacy_hash(path):
    return hashlib.sha256(str(path.resolve()).casefold().encode('utf8')).hexdigest()


@contextmanager
def simulated_remote_target(link):
    """Only the reported target is remote; no filesystem call may follow the link."""
    remote = Path(r'\\example.invalid\synthetic')
    readlink = Path.readlink

    def reported(path):
        return remote if path == link else readlink(path)

    def guarded(method):
        def call(path, *args, **kwargs):
            if (path.is_relative_to(link) or path.is_relative_to(remote)) and kwargs.get('follow_symlinks', True):
                raise AssertionError('followed a link before checking the reported drive: ' + str(path))
            return method(path, *args, **kwargs)
        return call

    with ExitStack() as mocks:
        mocks.enter_context(patch.object(Path, 'readlink', reported))
        for name in ('resolve', 'stat', 'is_dir', 'is_file', 'exists', 'iterdir', 'open', 'mkdir'):
            mocks.enter_context(patch.object(Path, name, guarded(getattr(Path, name))))
        yield


@unittest.skipUnless(os.name == 'nt', 'Win32 namespace alias')
class WindowsPathIdentityTests(unittest.TestCase):
    def test_source_root_lock_admits_local_paths_before_touching_the_registry(self):
        import path_identity
        for root, mapped in ((r'\\example.invalid\images', False), (r'\\?\UNC\example.invalid\images', False),
                             (r'Q:\photos', True), (r'\\?\Q:\photos', True)):
            with (self.subTest(root=root), patch.object(path_identity, '_drive_type', return_value=4) as drive,
                  patch.object(root_journal, 'active_directory', side_effect=AssertionError('unexpected registry access')),
                  patch.object(root_journal, '_lock_keys', side_effect=AssertionError('unexpected identity probe')),
                  patch.object(Path, 'resolve', side_effect=AssertionError('unexpected resolve')),
                  patch.object(Path, 'lstat', side_effect=AssertionError('unexpected filesystem probe'))):
                with self.assertRaisesRegex(InputError, '本地'):
                    with self.sessions.lock_root(root):
                        self.fail('unexpected lock')
                self.assertEqual(drive.call_count, int(mapped))
        with self.sessions.lock_root(self.source) as ordinary, self.sessions.lock_root(extended(self.source)) as alias:
            self.assertTrue(ordinary and alias)

    def test_network_delivery_is_rejected_before_any_filesystem_probe(self):
        import path_identity
        from output_mapping import output_directory_id
        from pipeline_v31 import Pipeline as V31

        drive_type, resolve, stat = path_identity._drive_type, Path.resolve, Path.stat
        remote = [Path(r'\\example.invalid\delivery'), Path(r'\\?\UNC\example.invalid\delivery'),
                  Path(r'Z:\delivery'), Path(r'\\?\Z:\delivery')]

        def checked(method):
            def call(path, *args, **kwargs):
                if any(path.is_relative_to(blocked) for blocked in remote):
                    self.fail('Attempted to inspect a network destination: ' + str(path))
                return method(path, *args, **kwargs)
            return call

        prep = Preparation(self.sessions, self.pipeline)
        original = self.photo.read_bytes()
        with (patch.object(path_identity, '_drive_type', side_effect=lambda root: 4 if root[:2].upper() == 'Z:' else drive_type(root)),
              patch.object(Path, 'resolve', checked(resolve)), patch.object(Path, 'stat', checked(stat))):
            for destination in remote:
                operations = [self.sessions.set_output,
                    lambda dst: self.pipeline.prepare(self.sid, 'images', output_root=dst),
                    lambda dst: V31(self.sessions).prepare(self.sid, 'package', output_root=dst),
                    lambda dst: self.pipeline.exports.prepare(self.sid, 'images', output_root=dst),
                    lambda dst: prep.prepare('merge', sources=[self.source, self.other], output_root=dst),
                    lambda dst: output_directory_id({'output_root': str(dst)}, allow_legacy=True)]
                for operation in operations:
                    with self.subTest(destination=destination, operation=operation), self.assertRaisesRegex(InputError, '本地'):
                        operation(destination)
        self.assertEqual(self.photo.read_bytes(), original)
        self.assertFalse(list(self.output.iterdir()))

    def test_folder_scan_checks_a_leaf_link_target_before_following_it(self):
        from source_scan import recursive_files

        link = self.source / 'linked.png'
        link.symlink_to(self.photo)
        self.assertIn(link, list(recursive_files(self.source, {'.png'})))
        readlink, original_stat = Path.readlink, Path.stat

        def reported_target(path):
            return Path(r'\\example.invalid\photos\Red.png') if path == link else readlink(path)

        def forbid_follow(path, *args, **kwargs):
            if path == link and kwargs.get('follow_symlinks', True):
                raise AssertionError('followed a link before checking the reported drive')
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, 'readlink', reported_target), patch.object(Path, 'stat', forbid_follow):
            with self.assertRaisesRegex(InputError, '本地'):
                list(recursive_files(self.source, {'.png'}))

    def test_legacy_page_checks_output_drive_before_creating_parent_directories(self):
        from catalog_data import publish_page
        from path_identity import _drive_type

        template = SCRIPTS.parent / 'assets/image-orderer-v2.html'
        catalog = self.sessions.catalog()
        remote = [Path(r'\\example.invalid\delivery\preview.html'), Path(r'Z:\delivery\preview.html')]
        with (patch('path_identity._drive_type', side_effect=lambda drive: 4 if drive[:2].upper() == 'Z:' else _drive_type(drive)),
              patch.object(Path, 'mkdir', side_effect=AssertionError('output path was used before admission'))):
            for output in remote:
                with self.subTest(output=output), self.assertRaisesRegex(InputError, '本地'):
                    publish_page(template, output, catalog, workspace=self.sessions.workspace)
        output = self.output / 'new folder' / 'preview.html'
        self.assertEqual(publish_page(template, output, catalog, workspace=self.sessions.workspace), output)
        self.assertTrue(output.is_file())

    def test_reviewed_images_and_zip_children_are_admitted_before_following_links(self):
        plan = self.pipeline.prepare(self.sid, 'images', output_root=self.output)
        task = self.pipeline.start(plan['preview_id'], background=False)
        images = Path(task['images_dir'])
        source = next(images.iterdir())
        link = source.with_name('B000000001.PT02.png')
        link.symlink_to(source)
        preview = self.pipeline.preview_output(task['task_id'])
        self.assertIn(link.name, preview['files'])
        with simulated_remote_target(link), self.assertRaisesRegex(InputError, '本地'):
            self.pipeline.preview_output(task['task_id'])
        with simulated_remote_target(link), self.assertRaisesRegex(InputError, '本地'):
            self.pipeline.pack_output(preview['preview_id'], background=False)
        final = images.parent / ('ZIP-' + preview['preview_id'][:12])
        final.symlink_to(self.other, target_is_directory=True)
        with simulated_remote_target(final), self.assertRaisesRegex(InputError, '本地'):
            self.pipeline.pack_output(preview['preview_id'], background=False)
        self.assertEqual(list(self.other.glob('*.zip')), [])
        original = images.rename(images.with_name('saved images'))
        images.symlink_to(original, target_is_directory=True)
        with simulated_remote_target(images), self.assertRaisesRegex(InputError, '本地'):
            self.pipeline.preview_output(task['task_id'])

    def test_ordinary_image_copy_checks_source_and_destination_before_creating_a_partial(self):
        from pipeline_v32 import copy_verified

        source = self.other / 'working source.png'
        source.symlink_to(self.photo)
        destination = self.output / 'copy.png'
        row = self.sessions.load(self.sid)['files'][0]
        with simulated_remote_target(source), self.assertRaisesRegex(InputError, '本地'):
            copy_verified(source, destination, row)
        self.assertEqual(list(self.output.iterdir()), [])
        destination.symlink_to(self.photo)
        with simulated_remote_target(destination), self.assertRaisesRegex(InputError, '本地'):
            copy_verified(self.photo, destination, row)
        self.assertEqual(list(self.output.iterdir()), [destination])

    def test_ordinary_stage_cleanup_and_retained_zip_recovery_admit_each_child(self):
        import archive_stage
        from pipeline_v31 import Pipeline as Retained

        stage = archive_stage.ArchiveStage(self.output, 'synthetic', 'ME42', [], lambda row: self.photo)
        stage.stage.symlink_to(self.other, target_is_directory=True)
        with simulated_remote_target(stage.stage), self.assertRaisesRegex(InputError, '本地'):
            stage.discard()
        stage.stage.unlink()
        folder = self.output / 'batch'
        folder.mkdir()
        recovery = folder / 'ZIP-恢复'
        recovery.symlink_to(self.other, target_is_directory=True)
        retained = Retained(self.sessions)
        task = {'task_id': 'v3-' + '1' * 24}
        with simulated_remote_target(recovery), self.assertRaisesRegex(InputError, '本地'):
            retained._ordinary_zip_delivery(task, folder, stage, publication=None)

    def test_slot_retry_and_published_receipt_admit_stage_and_delivery_links(self):
        plan = self.pipeline.exports.prepare(self.sid, 'package', output_root=self.output)
        stage = self.output / ('.building-' + plan['job_id'])
        stage.symlink_to(self.other, target_is_directory=True)
        with simulated_remote_target(stage):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertIn('本地', failed['error'])
        stage.unlink()
        task = self.pipeline.retry_package(plan['job_id'], background=False)
        self.assertEqual(task['status'], 'packaged')
        journal = self.pipeline.task_path(plan['job_id']) / 'task.json'
        final = Path(plan['delivery_root'])
        archive = Path(task['zip_files'][0])
        before = archive.read_bytes()
        saved = final.rename(final.with_name('saved publication'))
        final.symlink_to(saved, target_is_directory=True)
        with simulated_remote_target(final), self.assertRaisesRegex(InputError, '本地'):
            self.pipeline.exports.recover_published(journal, task)
        final.unlink()
        saved.rename(final)
        self.photo.unlink()
        recovered = self.pipeline.exports.recover_published(journal, task)
        self.assertEqual(recovered['zip_files'], task['zip_files'])
        self.assertEqual(archive.read_bytes(), before)

    def test_drop_rejects_unc_and_mapped_inputs_before_resolving_them(self):
        from drops_v34 import _inputs

        for text in (r'\\example.invalid\photos\Red.png', r'\\?\UNC\example.invalid\photos\Red.png',
                     r'\\.\UNC\example.invalid\photos\Red.png', r'Z:\photos\Red.png'):
            with self.subTest(text=text), patch('path_identity._drive_type', return_value=4, create=True), \
                    patch.object(Path, 'resolve', side_effect=AssertionError('unexpected filesystem resolution')):
                with self.assertRaisesRegex(InputError, '本地'):
                    _inputs([text], self.sessions.workspace)
                with self.assertRaisesRegex(InputError, '本地'):
                    self.sessions.source_directory(text)
        self.assertEqual(_inputs([str(extended(self.source))], self.sessions.workspace), [extended(self.source)])

    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.base = Path(temp).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.source = self.base / 'ME42'
        self.other = self.base / 'ME420'
        self.output = self.base / 'delivery'
        self.sub = self.source / 'sub'
        self.sub.mkdir(parents=True)
        self.other.mkdir()
        self.output.mkdir()
        self.photo = self.source / 'Red 01.png'
        Image.new('RGB', (4, 5), 'red').save(self.photo)
        (self.other / self.photo.name).write_bytes(self.photo.read_bytes())
        self.sessions = Sessions(self.base / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        report = self.base / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tB000000001\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.sid = self.sessions.open_root(self.source)['session_id']

    def test_frozen_output_and_merge_ranges(self):
        archive = archive_directory(self.source)
        archive.mkdir()
        before = self.photo.read_bytes()
        for destination in (extended(self.source), extended(self.sub), extended(archive),
                            extended(self.sub.with_name('SUB'))):
            self.assertTrue(destination.is_dir())
            for prepare in (self.pipeline.prepare, self.pipeline.exports.prepare):
                with self.subTest(destination=destination, kind=prepare), self.assertRaisesRegex(InputError, '原图和备用目录之外'):
                    prepare(self.sid, 'images', output_root=destination)
        prep = Preparation(self.sessions, self.pipeline)
        for roots, output, error in (([self.source, extended(self.source)], self.output, '源目录重复'),
                                     ([extended(self.sub), self.source], self.output, '源目录互相包含'),
                                     ([self.source, self.other], extended(self.sub), '源目录之外')):
            with self.subTest(roots=roots, output=output), self.assertRaisesRegex(InputError, error):
                prep.prepare('merge', sources=roots, output_root=output)
        # Simulate a saved pre-fix preview approved with an output folder inside the source.
        safe = prep.prepare('merge', sources=[self.source, self.other], output_root=self.output)
        old_output = extended(self.sub)
        old_final = old_output / Path(safe['destination']).name
        historical = dict(safe, output_root=str(old_output), destination=str(old_final),
                          rows=[{**row, 'destination': str(old_final / Path(row['destination']).name)}
                                for row in safe['rows']])
        historical.pop('output_root_id', None)
        durable_json(prep.plans / (safe['preview_id'] + '.json'), historical)
        with self.assertRaises(InputError):
            prep.start(safe['preview_id'], background=False)
        self.assertEqual(self.photo.read_bytes(), before)
        self.assertFalse(list(self.sub.iterdir()))
        slot = self.pipeline.exports.prepare(self.sid, 'images', output_root=extended(self.other))
        done = self.pipeline.start(slot['preview_id'], background=False)
        self.assertEqual(done['status'], 'images-ready', done)
        self.assertEqual((Path(done['images_dir']) / 'B000000001.MAIN.png').read_bytes(), before)

    def test_alias_lease_blocks_parent_child_and_new_suffix_in_both_directions(self):
        missing = self.sub / 'later' / 'new'
        paths = [self.source, self.sub, extended(missing), extended(self.other)]
        check = """
import json, sys
sys.path.insert(0, sys.argv[1])
from root_journal import transaction
results = []
for path in sys.argv[2:]:
    with transaction(path, required=False) as owned:
        results.append(owned)
print(json.dumps(results))
"""
        def claims():
            out = subprocess.check_output([sys.executable, '-B', '-c', check, str(SCRIPTS), *map(str, paths)], timeout=15)
            return json.loads(out)
        for held in (extended(self.source), extended(self.sub.with_name('SUB')), missing):
            with self.subTest(held=held), root_journal.transaction(held):
                self.assertEqual(claims(), [False, False, False, True])
        with root_journal.transaction(extended(missing)):
            missing.mkdir(parents=True)
            self.assertEqual(claims(), [False, False, False, True])
        self.assertEqual(claims(), [True] * 4)

    def test_manual_product_through_both_spellings_and_scoped_drops(self):
        from drops_v34 import Drops
        from session_v3 import path_key

        report = self.base / 'two-products.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tB000000001\nME91-Red-M\tB000000091\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        drops = Drops(self.sessions)
        for i in range(2):
            folder = self.base / f'ME42 view {i}'
            folder.mkdir()
            front = folder / 'Red 01.png'
            other = folder / 'Red 02.png'
            front.write_bytes(self.photo.read_bytes())
            Image.new('RGB', (6, 5), 'pink').save(other)
            first, alternate = (folder, extended(folder)) if i == 0 else (extended(folder), folder)
            state = self.sessions.open_root(first)
            sid = state['session_id']
            self.assertEqual(state['product'], 'ME42')
            self.sessions.confirm_product(sid, 'ME91')
            show = drops.preview([str(alternate)])
            self.assertEqual(show['kind'], 'resume')
            self.assertEqual(show['recent']['session_id'], sid)
            resumed = drops.apply(show['preview_id'], 'resume')['session']
            self.assertEqual((resumed['session_id'], resumed['product']), (sid, 'ME91'))
            selected = drops.preview([str(alternate / front.name), str(first / other.name)])
            self.assertEqual((selected['kind'], selected['copy_count']), ('select', 0))
            subset = drops.apply(selected['preview_id'])['session']
            self.assertEqual((subset['input_mode'], subset['product'], len(subset['files'])), ('selected-files', 'ME91', 2))
            one = drops.apply(drops.preview([str(alternate / other.name)])['preview_id'])['session']
            self.assertEqual((one['product'], len(one['files'])), ('ME91', 1))
            for opened in (one, self.sessions.open_root(alternate)):
                self.assertEqual(opened['product'], 'ME91')
                plan = self.pipeline.exports.prepare(opened['session_id'], 'images', output_root=self.output)
                task = self.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(task['status'], 'images-ready', task)
                self.assertEqual([p.name for p in Path(task['images_dir']).iterdir()], ['B000000091.MAIN.png'])

            new = alternate / 'Red 03.png'
            key = path_key(first / new.name)
            self.assertEqual(path_key(new), key)
            new.write_bytes(self.photo.read_bytes())
            appended = drops.preview([str(alternate)], sid)
            self.assertEqual((appended['copy_count'], appended['added_count'], appended['duplicates']), (0, 1, 2))
            current = drops.apply(appended['preview_id'])['session']
            added = [r for r in current['files'] if path_key(r['source_path']) == key]
            self.assertEqual(len(added), 1)
            self.assertEqual(added[0]['source_path'], str(first / new.name))
            self.assertIsNone(added[0]['position'])
            new.rename(new.with_name('renamed.png'))
            self.assertEqual(path_key(new), key)
            self.assertEqual(path_key(first / new.name), key)

    def test_source_cannot_contain_workspace_through_its_other_spelling(self):
        from drops_v34 import Drops

        drops = Drops(self.sessions)
        original = self.sessions.file(self.sid).read_bytes()
        beside_workspace = self.base / 'extra.png'
        beside_workspace.write_bytes(self.photo.read_bytes())
        previews = self.sessions.workspace / 'drop-previews-v34'
        for root in (self.base, extended(self.base), extended(self.sessions.workspace)):
            for call in (lambda: self.sessions.open_root(root), lambda: drops.preview([str(root)]),
                         lambda: drops.preview([str(root)], self.sid)):
                with self.subTest(root=root), self.assertRaisesRegex(InputError, '包含工作流自身'):
                    call()
        with self.assertRaisesRegex(InputError, '包含工作流自身'):
            drops.preview([str(extended(beside_workspace))])
        self.assertEqual(list(previews.glob('*.json')), [])
        self.assertEqual(self.sessions.file(self.sid).read_bytes(), original)
        self.assertEqual(drops.preview([str(extended(self.other))])['kind'], 'open')


    def test_shared_rename_rebinds_each_draft_using_its_own_namespace(self):
        ordinary = self.sessions.load(self.sid)
        alternate = self.sessions.open_root(extended(self.source))
        arc_sid = alternate['session_id']
        name = self.photo.name
        before = self.photo.read_bytes()
        batch = self.pipeline.prepare(arc_sid, 'organize')
        completed = self.pipeline.start(batch['preview_id'], background=False)
        self.assertEqual(completed['status'], 'organized', completed)

        def assert_drafts(filename):
            for saved in (ordinary, alternate):
                current = self.sessions.load(saved['session_id'])
                row, = current['files']
                self.assertEqual(row['source_path'], str(Path(saved['root']) / filename))
                self.assertEqual((row['id'], row['file_id'], row['position']),
                                 (saved['files'][0]['id'], saved['files'][0]['file_id'], 1))
                self.sessions.verify(current)
                self.assertEqual(Path(row['source_path']).read_bytes(), before)

        assert_drafts('Red-1.png')
        self.pipeline.undo(completed['task_id'])
        assert_drafts(name)
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('suffix', root=self.source, suffix='-large')
        result = prep.start(plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'renamed', result)
        assert_drafts(self.photo.stem + '-large.png')
        prep.undo(result['task_id'])
        assert_drafts(name)

    def test_alias_local_photo_from_old_copy_preview_requires_a_fresh_drop(self):
        from drops_v34 import Drops
        drops = Drops(self.sessions)
        added = self.source / 'Red 02.png'
        added.write_bytes(self.photo.read_bytes())
        preview = drops.preview([str(extended(added))], self.sid)
        self.assertEqual(preview['copy_count'], 0)
        file = self.sessions.workspace / 'drop-previews-v34' / (preview['preview_id'] + '.json')
        old = json.loads(file.read_text(encoding='utf8'))
        destination = self.source / ('补图-' + old['preview_id'][:10])
        row, = old['rows']
        old.update(copy_count=1, copy_to=str(destination))
        row.update(source_path=str(extended(added)), copy=True, destination=str(destination / added.name))
        durable_json(file, old)
        draft = self.sessions.file(self.sid).read_bytes()
        with self.assertRaisesRegex(InputError, '请重新拖入'):
            drops.apply(preview['preview_id'])
        self.assertFalse(destination.exists())
        self.assertEqual(self.sessions.file(self.sid).read_bytes(), draft)


    def test_existing_v1_owners_and_pending_markers(self):
        active = root_journal.active_directory()
        active.mkdir(parents=True, exist_ok=True)
        for spelling in (self.source, extended(self.source)):
            marker = active / (legacy_hash(spelling) + '.owner')
            with file_claim(marker.with_suffix('.lock')) as locked:
                self.assertTrue(locked)
                marker.write_text(json.dumps([legacy_hash(p) for p in spelling.parents]), encoding='ascii')
                with root_journal.transaction(extended(self.sub) if spelling == self.source else self.sub, required=False) as owned:
                    self.assertFalse(owned)
                marker.unlink()
        # An older process checking only its literal hashes must also see the new owner's OS lock.
        with root_journal.transaction(self.source):
            for spelling in (self.source, extended(self.source)):
                marker = active / (legacy_hash(spelling) + '.owner')
                self.assertTrue(marker.is_file())
                self.assertIn(legacy_hash(spelling.parent), json.loads(marker.read_text(encoding='ascii')))
                with file_claim(marker.with_suffix('.lock')) as free:
                    self.assertFalse(free)

        for alias_first in (True, False):
            root = extended(self.source) if alias_first else self.source
            opposite = self.source if alias_first else extended(self.source)
            for kind in ('drop', 'rename'):
                folder = self.base / kind
                folder.mkdir(exist_ok=True)
                path = folder / ('drop-pending.json' if kind == 'drop' else 'organize-record.json')
                original = extended(path) if alias_first else path
                alternate = path if alias_first else extended(path)
                record = {'root': str(root), 'entries': [], 'status': 'moving'}
                original.write_text(json.dumps(record), encoding='utf8')
                if kind == 'drop':
                    directory = root_journal.state_directory() / 'pending-drops-v1'
                    reference = {'journal': str(original), 'root': str(root), 'preview_id': 'synthetic'}
                    scan = root_journal.require_no_registered_drops
                else:
                    directory = root_journal.pending_directory()
                    reference = root_journal._rename_reference(original, record)
                    scan = root_journal.require_no_registered_renames
                directory.mkdir(exist_ok=True)
                marker = directory / (legacy_hash(original) + f'.{kind}-pending')
                marker.write_text(json.dumps(reference), encoding='utf8')
                with self.subTest(kind=kind, alias_first=alias_first):
                    scan(None, [self.other])
                    for overlap in (opposite.parent, opposite, opposite / 'missing' / 'child'):
                        with self.assertRaisesRegex(InputError, '有未完成'):
                            scan(None, [overlap])
                    if kind == 'drop':
                        root_journal.track_drop(alternate, opposite, 'synthetic', finished=True)
                    else:
                        root_journal.track_rename(alternate, dict(record, status='applied'))
                    self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
