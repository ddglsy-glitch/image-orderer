"""Regression tests for source inventory, path lengths and copy color evidence."""

import errno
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

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

import catalog_data
from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
from pipeline_v3 import transition
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import archive_directory
from session_v34 import Sessions


class FileWorkflowRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-file-workflows-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.root / 'locks')))
        self.output = self.root / 'output'
        self.output.mkdir()
        self.sessions = Sessions(self.root / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.drops = Drops(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)

    def image(self, folder, filename, color='red'):
        folder.mkdir(exist_ok=True, parents=True)
        file = folder / filename
        Image.new('RGB', (5, 4), color).save(file)
        return file

    def test_existing_drop_preview_keeps_approved_order_when_natural_keys_tie(self):
        import re

        source = self.root / 'photos'
        self.image(source, 'Red-3.jpg')
        opened = self.sessions.open_root(source)
        sid = opened['session_id']
        short = self.image(source, 'Red-1.jpg', 'pink')
        padded = self.image(source, 'Red-01.jpg', 'purple')

        def old_natural(value):
            return [int(part) if part.isdecimal() else part.casefold() for part in re.split(r'(\d+)', value)]

        with patch('drops_v34.natural', side_effect=old_natural):
            legacy = self.drops.preview([str(short), str(padded)], sid)
        current = self.drops.preview([str(short), str(padded)], sid)
        plan = self.sessions.workspace / 'drop-previews-v34' / (current['preview_id'] + '.json')
        self.assertEqual([Path(row['source_path']).name for row in load_json(plan)['rows']], [padded.name, short.name])

        applied = self.drops.apply(legacy['preview_id'])['session']
        self.assertEqual([Path(row['source_path']).name for row in applied['files']], ['Red-3.jpg', short.name, padded.name])
        self.assertEqual([row['position'] for row in applied['files']], [1, None, None])

    def test_suffix_discloses_replacements_and_syncs_only_matching_drafts_and_rows(self):
        source = self.root / 'suffix'
        replaced = self.image(source, 'Red 1.png')
        unchanged = self.image(source, 'Red 2.png')
        old = self.drops.apply(self.drops.preview([str(replaced)])['preview_id'])['session']
        mixed = self.sessions.open_root(source)
        replaced.rename(self.root / 'original.held')
        self.image(source, replaced.name, 'blue')
        active = self.sessions.open_root(source)
        plan = self.preparation.prepare('suffix', root=source, session_id=active['session_id'])
        warnings = plan.get('suffix_draft_warnings', [])
        self.assertEqual(len(warnings), 2)
        for state in (old, mixed):
            self.assertTrue(any(state['session_id'] in item and str(replaced) in item for item in warnings))
        receipt = self.preparation.plans / (plan['preview_id'] + '.json')
        legacy = dict(plan)
        legacy.pop('suffix_draft_warnings')
        durable_json(receipt, legacy)
        with self.assertRaisesRegex(InputError, '草稿.*重新预览'):
            self.preparation.start(plan['preview_id'], background=False)
        self.assertTrue(replaced.exists())
        durable_json(receipt, plan)
        done = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(done['status'], 'renamed', done.get('error'))
        affected = [active['session_id'], mixed['session_id']]
        self.assertCountEqual(done['affected_session_ids'], affected)
        self.assertEqual(done['suffix_draft_warnings'], warnings)
        self.assertEqual(self.sessions.load(old['session_id']), old)
        mixed_paths = [r['source_path'] for r in self.sessions.load(mixed['session_id'])['files']]
        self.assertCountEqual(mixed_paths, [str(replaced), str(unchanged.with_stem(unchanged.stem + '-'))])
        record_path = Path(done['rename_record'])
        record = load_json(record_path)
        self.assertCountEqual(record.pop('affected_session_ids'), affected)
        # An applied receipt from the older format can recover without reopening the drafts.
        durable_json(record_path, record)
        durable_json(record_path.with_name('task.json'), {**done, 'status': 'prepare-failed', 'error': 'interrupted'})
        restored = self.preparation.task(done['task_id'])
        self.assertEqual(restored['status'], 'renamed')
        self.assertCountEqual(restored['affected_session_ids'], affected)
        undone = self.preparation.undo(done['task_id'])
        self.assertCountEqual(undone['affected_session_ids'], affected)
        self.assertTrue(replaced.is_file() and unchanged.is_file())

    def test_only_operations_requiring_an_archive_refuse_a_volume_root(self):
        from pipeline_v3 import Pipeline as OriginalPipeline

        source = self.root / 'volume'
        first = self.image(source, 'Red-1.png')
        extra = self.image(source, 'Red-2.png')
        report = self.root / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        state = self.sessions.open_root(source, product_override='ME42')
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(extra) else row for row in state['files']]})
        # Give the disposable source the same inside-source archive layout as a drive root.
        with patch('session_v3.archive_directory', return_value=source / '-未选用图片'):
            for pipeline in (self.pipeline, OriginalPipeline(self.sessions)):
                with self.subTest(engine=type(pipeline)), self.assertRaisesRegex(InputError, '卷根目录'):
                    pipeline.prepare(sid, 'organize')
            with patch('plan_v32.require_external_archive', create=True):
                legacy = self.pipeline.prepare(sid, 'organize')
            declined = self.pipeline.start(legacy['preview_id'], background=False)
            self.assertEqual(declined['status'], 'organize-failed', declined)
            self.assertIn('卷根目录', declined['error'])
            self.assertFalse((source / '-未选用图片').exists())
            self.assertTrue(first.exists() and extra.exists())
            slots = self.pipeline.exports.prepare(sid, 'images', slots=['MAIN'], output_root=self.output)
            self.assertEqual(self.pipeline.start(slots['preview_id'], background=False)['status'], 'images-ready')
            rename = self.pipeline.prepare(sid, 'organize', operation='rename-only',
                                           targets=[{'id': state['files'][0]['id'], 'name': 'Red-manual.png'}])
            self.assertEqual(self.pipeline.start(rename['preview_id'], background=False)['status'], 'organized')
            self.assertTrue((source / 'Red-manual.png').is_file() and extra.is_file())
            self.assertFalse((source / '-未选用图片').exists())
        from session_v3 import require_external_archive
        volume_root = Path(source.anchor)
        archive = archive_directory(volume_root) / 'test-batch'
        with self.assertRaisesRegex(InputError, '卷根目录'):
            require_external_archive(volume_root, archive, [{'new': str(archive / extra.name)}])

    def test_legacy_collision_scan_only_lists_destination_parents_and_blocks_all_occupants(self):
        from rename_files import check_plan

        root = self.root / 'legacy'
        photo = self.image(root / 'selected', 'Red.png')
        blue = self.image(root / 'unrelated' / 'deeper', 'Blue.png')
        directory = photo.with_name('taken.png')
        directory.mkdir()
        other = photo.with_name('other.PNG')
        other.write_bytes(b'non-image occupant')
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                    'operation': 'rename-only', 'folder_name': root.name,
                    'files': [{'path': p.relative_to(root).as_posix(), 'size': p.stat().st_size, 'sha256': sha256(p)}
                              for p in (photo, blue, other)],
                    'renames': [{'source': 'selected/Red.png', 'target': 'selected/red.png'}]}
        junction = root / 'linked'
        if os.name == 'nt':
            import _winapi
            outside = self.image(self.root / 'external', 'Black.png')
            _winapi.CreateJunction(str(outside.parent), str(junction))
            self.addCleanup(junction.rmdir)
        scandir = os.scandir
        visited = []

        def observe(path):
            visited.append(Path(path))
            return scandir(path)

        with patch('os.scandir', side_effect=observe), patch.object(Path, 'rglob', autospec=True, side_effect=Path.rglob) as recursive:
            _, moves = check_plan(root, manifest)
        self.assertEqual(moves[0]['new'], 'selected/red.png')
        recursive.assert_not_called()
        self.assertEqual(visited.count(root / 'unrelated'), 1)
        self.assertEqual(visited.count(root / 'unrelated' / 'deeper'), 1)
        self.assertNotIn(junction, visited)
        for name in ('Taken.png', 'other.png'):
            manifest['renames'][0]['target'] = 'selected/' + name
            with self.subTest(name=name), self.assertRaisesRegex(InputError, '占用'):
                check_plan(root, manifest)

    def test_organize_leaves_relative_image_links_in_place(self):
        folder = self.root / 'ME42 photos'
        regular = self.image(folder, 'Red-1.jpg')
        payload = self.image(folder, 'image-target.jpg', 'darkred').rename(folder / 'source.bin')
        linked = folder / 'Red-2.jpg'
        try:
            linked.symlink_to(payload.name)
        except OSError as exc:
            if os.name == 'nt' and exc.winerror == 1314:
                self.skipTest('Windows account cannot create test symlinks')
            raise
        original_bytes = payload.read_bytes()
        report = self.root / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        state = self.sessions.open_root(folder)
        sid = state['session_id']
        row = next(row for row in state['files'] if row['source_path'] == str(linked))
        self.assertEqual(row['position'], 2)

        # No file move is needed with both images in their current slots.
        safe = self.pipeline.prepare(sid, 'organize')
        self.assertEqual(safe['entries'], [])
        self.assertEqual(self.pipeline.start(safe['preview_id'], background=False)['status'], 'organized')
        exported = self.pipeline.exports.prepare(sid, 'package', colors=['Red'], slots=['PT01'], output_root=self.output)
        zipped = self.pipeline.start(exported['preview_id'], background=False)
        self.assertEqual(zipped['status'], 'packaged')
        with ZipFile(zipped['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.PT01.jpg'])
            self.assertEqual(archive.read('B000000001.PT01.jpg'), original_bytes)

        state = self.sessions.load(sid)
        self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(linked) else row for row in state['files']
        ]})
        with self.assertRaisesRegex(InputError, '图片符号链接'):
            self.pipeline.prepare(sid, 'organize')

        # The prior preview path had this same schema and approved the link as a move.
        with patch('plan_v32.require_movable_picture'):
            frozen = self.pipeline.prepare(sid, 'organize')
        self.assertEqual([entry['old'] for entry in frozen['entries']], [str(linked)])
        state_file = self.sessions.file(sid)
        before = state_file.read_bytes()
        run = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), '--workspace',
             str(self.sessions.workspace), 'run', '--preview-id', frozen['preview_id']],
            capture_output=True, text=True, encoding='utf-8', timeout=30,
        )
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        task = json.loads(run.stdout)
        self.assertIn('图片符号链接', task['error'])
        self.assertEqual((task['status'], task['recovery_status']), ('organize-failed', 'prepared'))
        self.assertFalse(Path(frozen['archive_root']).exists())
        self.assertEqual(state_file.read_bytes(), before)
        self.assertEqual(linked.readlink(), Path(payload.name))
        self.assertEqual(linked.read_bytes(), original_bytes)
        self.assertTrue(regular.is_file())

    def test_direct_drop_rejects_external_file_link_for_selection_and_supplement(self):
        folder = self.root / 'ME42 originals'
        neighbor = self.image(folder, 'Blue-1.jpg', 'blue')
        target = self.image(self.root / 'outside', 'Red (1).jpg')
        link = folder / 'Red-1.jpg'
        state = self.sessions.open_root(folder)
        draft = self.sessions.file(state['session_id'])
        saved_draft = draft.read_bytes()
        try:
            link.symlink_to(target)
        except OSError as exc:
            if os.name == 'nt' and exc.winerror == 1314:
                self.skipTest('Windows account cannot create test symlinks')
            raise
        destination = link.readlink()
        originals = [(p, p.stat().st_ino, sha256(p)) for p in (target, neighbor)]
        for sid in (None, state['session_id']):
            for paths in ([link], [neighbor, link]):
                with self.subTest(sid=sid, count=len(paths)), self.assertRaisesRegex(InputError, '图片目录之外'):
                    self.drops.preview(list(map(str, paths)), sid)
        self.assertEqual(link.readlink(), destination)
        for path, inode, digest in originals:
            self.assertEqual((path.stat().st_ino, sha256(path)), (inode, digest))
        self.assertEqual(draft.read_bytes(), saved_draft)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_inside_file_link_keeps_its_named_entry_for_selected_slots_and_append(self):
        folder = self.root / 'ME42 photos'
        neighbor = self.image(folder, 'Blue-1.jpg', 'blue')
        target = self.image(folder, 'temporary.jpg').rename(folder / 'payload.bin')
        link = folder / 'Red-1.jpg'
        try:
            link.symlink_to(target.name)
        except OSError as exc:
            if os.name == 'nt' and exc.winerror == 1314:
                self.skipTest('Windows account cannot create test symlinks')
            raise
        report = self.root / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        snapshots = {p: (p.stat().st_ino, sha256(p)) for p in (neighbor, target)}
        selected = self.drops.apply(self.drops.preview([str(link), str(neighbor)])['preview_id'])['session']
        sid = selected['session_id']
        self.assertEqual(Path(selected['root']), folder)
        self.assertEqual({Path(r['source_path']) for r in selected['files']}, {link, neighbor})
        export = self.pipeline.exports.prepare(sid, 'package', colors=['Red'], slots=['MAIN'], output_root=self.output)
        done = self.pipeline.start(export['preview_id'], background=False)
        self.assertEqual(done['status'], 'packaged', done)
        with ZipFile(done['zip_files'][0]) as archive:
            self.assertEqual(archive.read('B000000001.MAIN.jpg'), target.read_bytes())
        selected = self.sessions.load(sid)
        alias = next(r for r in selected['files'] if Path(r['source_path']) == link)
        with self.assertRaisesRegex(InputError, '图片符号链接'):
            self.pipeline.prepare(sid, 'organize', operation='rename-only', targets=[{'id': alias['id'], 'name': 'changed.jpg'}])
        single = self.drops.apply(self.drops.preview([str(neighbor)])['preview_id'])['session']
        append = self.drops.preview([str(link)], single['session_id'])
        self.assertEqual((append['added_count'], append['copy_count']), (1, 0))
        added = self.drops.apply(append['preview_id'])['session']
        self.assertEqual({Path(r['source_path']) for r in added['files']}, {link, neighbor})
        self.assertEqual(link.readlink(), Path(target.name))
        for path, fingerprint in snapshots.items():
            self.assertEqual((path.stat().st_ino, sha256(path)), fingerprint)

    def test_uncommitted_legacy_direct_selection_requires_redrop_but_can_replay_completed_selection(self):
        target = self.image(self.root / 'outside', 'Red (1).jpg')
        preview = self.drops.preview([str(target)])
        file = self.sessions.workspace / 'drop-previews-v34' / (preview['preview_id'] + '.json')
        old = load_json(file)
        del old['input_path_version']
        durable_json(file, old)
        with self.assertRaisesRegex(InputError, '重新拖入'):
            self.drops.apply(preview['preview_id'])
        self.assertFalse(self.sessions.file(old['session_id']).exists())
        self.assertTrue(target.exists())
        fresh = self.drops.preview([str(target)])
        complete = self.drops.apply(fresh['preview_id'])['session']
        file = file.with_name(fresh['preview_id'] + '.json')
        saved = load_json(file)
        del saved['input_path_version']
        durable_json(file, saved)
        self.assertEqual(self.drops.apply(fresh['preview_id'])['session']['session_id'], complete['session_id'])

    @unittest.skipUnless(os.name == 'nt', 'Windows directory junctions')
    def test_recursive_inventory_prunes_junctions_and_can_open_an_explicit_junction_root(self):
        import _winapi
        from source_scan import recursive_files

        root = self.root / 'scan'
        inside = self.image(root / 'child', 'Red-1.png')
        outside = self.image(self.root / 'external', 'Blue-1.png', 'blue')
        external = root / 'other'
        loop = root / 'back'
        _winapi.CreateJunction(str(outside.parent), str(external))
        _winapi.CreateJunction(str(root), str(loop))
        try:
            from itertools import islice
            self.assertEqual(list(islice(recursive_files(root, {'.png'}), 3)), [inside])
            state = self.sessions.open_root(root)
            self.assertEqual([Path(row['source_path']) for row in state['files']], [inside])
            selected = self.sessions.open_root(external)
            self.assertEqual(Path(selected['root']), outside.parent)
            self.assertEqual([Path(row['source_path']) for row in selected['files']], [outside])
        finally:
            loop.rmdir()
            external.rmdir()

    def test_ordinary_preview_checks_the_complete_utf16_component_before_writing_a_plan(self):
        from pipeline_v3 import Pipeline as OriginalPipeline
        from pipeline_v31 import Pipeline as LegacyPipeline

        root = self.root / 'originals'
        source = self.image(root, 'Red-1.png')
        state = self.sessions.open_root(root)
        sid = state['session_id']
        maximum = '𠮷' * 123 + 'ABC'
        engines = (self.pipeline, LegacyPipeline(self.sessions), OriginalPipeline(self.sessions))
        for label in (maximum + 'D', maximum):
            state = self.sessions.update(sid, {'revision': state['revision'], 'layout': [
                {**state['files'][0], 'color': label, 'position': 1}]})
            for engine in engines:
                with self.subTest(engine=type(engine).__module__, full_units=len(label.encode('utf-16le'))//2 + 6):
                    previous = set(engine.previews.glob('*.json'))
                    if label != maximum:
                        with self.assertRaisesRegex(InputError, '文件名过长'):
                            engine.prepare(sid, 'organize')
                        self.assertEqual(set(engine.previews.glob('*.json')), previous)
                    else:
                        plan = engine.prepare(sid, 'organize')
                        self.assertEqual(Path(plan['entries'][0]['new']).name, label + '-1.png')
                    self.assertTrue(source.is_file())
        original = source.read_bytes()
        plan = self.pipeline.prepare(sid, 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)
        self.assertEqual((root / (maximum + '-1.png')).read_bytes(), original)

    def test_device_aliases_in_normal_advanced_and_suffix_previews(self):
        from pipeline_v3 import Pipeline as OriginalPipeline
        from pipeline_v31 import Pipeline as LegacyPipeline
        from rename_files import valid_name

        invalid = ('cOm¹.jpg', 'LPT² .extra.png', 'COM³.bmp', 'conIN$.png', 'CONout$ .jpg', 'aux .png')
        legal = ('COM⁴.png', 'COM10.png', 'LPT0.png', '.LPT¹.png', 'COM¹-front.png', 'CONOUT$x.png')
        for name in invalid:
            with self.subTest(name=name), self.assertRaisesRegex(InputError, '保留文件名'):
                valid_name(name)
        for name in legal:
            valid_name(name)

        root = self.root / 'photos'
        source = self.image(root, 'CO.png')
        state = self.sessions.open_root(root)
        sid = state['session_id']
        state = self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**state['files'][0], 'color': 'lPt² .front', 'position': 1}]})
        uid = state['files'][0]['id']
        for engine in (self.pipeline, LegacyPipeline(self.sessions), OriginalPipeline(self.sessions)):
            previous = set(engine.previews.glob('*.json'))
            with self.subTest(engine=type(engine).__module__, mode='organize'), self.assertRaisesRegex(InputError, '保留文件名'):
                engine.prepare(sid, 'organize')
            with self.subTest(engine=type(engine).__module__, mode='rename-only'), self.assertRaisesRegex(InputError, '保留文件名'):
                engine.prepare(sid, 'organize', operation='rename-only', targets=[{'id': uid, 'name': 'COM¹.png'}])
            self.assertEqual(set(engine.previews.glob('*.json')), previous)
            plan = engine.prepare(sid, 'organize', operation='rename-only', targets=[{'id': uid, 'name': legal[4]}])
            self.assertEqual(Path(plan['entries'][0]['new']).name, legal[4])
        with self.assertRaisesRegex(InputError, '保留文件名'):
            self.preparation.prepare('suffix', root=root, suffix='M¹')
        self.assertTrue(source.is_file())

    def test_rename_previews_refuse_dangling_links_and_accept_a_batch_swap(self):
        from pipeline_v3 import Pipeline as OriginalPipeline
        from pipeline_v31 import Pipeline as LegacyPipeline

        root = self.root / 'photos'
        first = self.image(root, 'Red-7.png')
        second = self.image(root, 'Red-8.png', 'blue')
        state = self.sessions.open_root(root, paths=[first, second], session_id='sel-' + 'a' * 32)
        sid = state['session_id']
        dangling = root / 'Red-1.png'
        missing = Path('missing-image')
        try:
            dangling.symlink_to(missing)
        except OSError as exc:
            if os.name == 'nt' and exc.winerror == 1314:
                self.skipTest('Windows account cannot create test symlinks')
            raise
        real_bytes = [photo.read_bytes() for photo in (first, second)]
        uid, other = [row['id'] for row in state['files']]
        for engine in (self.pipeline, LegacyPipeline(self.sessions), OriginalPipeline(self.sessions)):
            previous = set(engine.previews.glob('*.json'))
            for kwargs in ({}, {'operation': 'rename-only', 'targets': [{'id': uid, 'name': dangling.name}]}):
                with self.subTest(engine=type(engine).__module__, operation=kwargs.get('operation')), self.assertRaisesRegex(InputError, '占用'):
                    engine.prepare(sid, 'organize', **kwargs)
                self.assertEqual(set(engine.previews.glob('*.json')), previous)
                self.assertEqual(dangling.readlink(), missing)
            plan = engine.prepare(sid, 'organize', operation='rename-only', targets=[
                {'id': uid, 'name': second.name}, {'id': other, 'name': first.name}])
            self.assertEqual(len(plan['entries']), 2)
        done = engine.start(plan['preview_id'], background=False)
        self.assertEqual(done['status'], 'organized', done)
        self.assertEqual([second.read_bytes(), first.read_bytes()], real_bytes)
        self.assertFalse(dangling.exists())
        self.assertEqual(dangling.readlink(), missing)

    def test_directory_link_move_uses_the_real_allowed_scope(self):
        root = self.root / 'scope'
        inside = self.image(root / 'real', 'Red-1.png')
        outside = self.image(self.root / 'outside', 'Red-1.png')
        choices = ((inside, root / 'inside-link', True), (outside, root / 'outside-link', False))
        for file, alias, allowed in choices:
            with self.subTest(inside_scope=allowed):
                try:
                    alias.symlink_to(file.parent, target_is_directory=True)
                except OSError as exc:
                    if os.name == 'nt' and exc.winerror == 1314:
                        self.skipTest('Windows account cannot create test symlinks')
                    raise
                old = alias / file.name
                new = alias / 'Renamed.png'
                info = file.stat()
                entry = {'old': str(old), 'new': str(new), 'temporary': None, 'file_id': [info.st_dev, info.st_ino],
                         'size': info.st_size, 'sha256': sha256(file)}
                record = {'status': 'prepared', 'allowed_roots': [str(root)], 'entries': [entry]}
                journal = self.root / ('move-' + alias.name + '.json')
                if allowed:
                    transition(record, journal, 'new')
                    self.assertTrue(new.is_file())
                    self.assertTrue(file.with_name(new.name).is_file())
                else:
                    with self.assertRaisesRegex(InputError, '文件超出本任务范围'):
                        transition(record, journal, 'new')
                    self.assertFalse(journal.exists())
                    self.assertFalse(new.exists())
                    self.assertTrue(file.is_file())

    def test_unreadable_descendant_cannot_yield_an_incomplete_preview_or_open(self):
        source = self.root / 'photos'
        blocked = source / 'nested material'
        visible = self.image(source, 'Red-1.png')
        hidden = self.image(blocked, 'Red-2.png', 'green')
        state = self.sessions.open_root(source)
        plan = self.preparation.prepare('suffix', root=source)
        scandir = os.scandir

        def inaccessible(path):
            if Path(path) == blocked:
                raise PermissionError(errno.EACCES, 'synthetic access denied', str(path))
            return scandir(path)

        with patch('source_scan.os.scandir', side_effect=inaccessible):
            for operation in (
                lambda: self.drops.preview([str(source)]),
                lambda: self.preparation.prepare('suffix', root=source),
                lambda: self.sessions.open_root(source),
                lambda: self.sessions.verify(state),
            ):
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(OSError, '无法完整读取图片目录') as raised:
                        operation()
                    self.assertIn(str(blocked), str(raised.exception))
            with self.assertRaisesRegex(OSError, '无法完整读取图片目录'):
                self.preparation.start(plan['preview_id'], background=False)
        self.assertTrue(visible.is_file() and hidden.is_file())

    def test_vanished_nonphoto_temporary_is_ignored_but_a_vanished_photo_is_reported(self):
        source = self.root / 'photos'
        image = self.image(source, 'Red-1.png')
        (source / 'notes.txt').write_text('still present', encoding='utf-8')
        temporary = source / '.__GLASSBOX_V3_synthetic_0.TMP.tmp'
        temporary.write_text('retired during scan', encoding='utf-8')
        missing = {temporary}
        inaccessible = []
        stat = Path.stat

        def vanished(path, **kwargs):
            if path in missing:
                inaccessible.append(path)
                raise FileNotFoundError(errno.ENOENT, 'synthetic file disappeared after directory listing', str(path))
            return stat(path, **kwargs)

        with patch.object(Path, 'stat', vanished):
            state = self.sessions.open_root(source)
            self.sessions.verify(state)
            self.assertEqual(self.drops.preview([str(source)])['added_count'], 1)
            self.assertEqual(inaccessible, [])
            preparation = self.preparation.prepare('suffix', root=source)
            self.assertEqual(preparation['skipped_non_images'], 1)
            self.assertIn(temporary, inaccessible)
            missing.add(image)
            for operation in (
                lambda: self.sessions.open_root(source),
                lambda: self.drops.preview([str(source)]),
                lambda: self.preparation.prepare('suffix', root=source),
            ):
                with self.assertRaisesRegex(OSError, '无法完整读取图片目录') as raised:
                    operation()
                self.assertIn(str(image), str(raised.exception))

    def test_long_source_component_supports_merge_selection_and_archive(self):
        folder = self.root / ('A' * 251 + '1')
        alternate = self.root / ('A' * 251 + '2')
        red = self.image(folder, 'Red-1.png')
        blue = self.image(alternate, 'Blue-1.png', 'blue')
        old_digest = sha256(red)
        plan = self.preparation.prepare('merge', sources=[folder, alternate], output_root=self.output)
        prepared = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(prepared['status'], 'merge-ready', prepared)
        self.assertEqual(sha256(Path(prepared['destination']) / red.name), old_digest)

        selected = self.drops.preview([str(red), str(blue)])
        copied = self.drops.apply(selected['preview_id'])['session']
        self.assertEqual({Path(row['source_path']).name for row in copied['files']}, {red.name, blue.name})
        self.assertEqual(archive_directory(alternate.parent / 'ordinary').name, 'ordinary-未选用图片')
        self.assertNotEqual(archive_directory(folder), archive_directory(alternate))

        extra = self.image(folder, 'extra.png', 'green')
        extra_digest = sha256(extra)
        state = self.sessions.open_root(folder)
        plan = self.pipeline.prepare(state['session_id'], 'organize')
        organized = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(organized['status'], 'organized', organized)
        archived = Path(plan['archive_root']) / extra.name
        self.assertEqual(archived.parent.parent, archive_directory(folder))
        self.assertEqual(sha256(archived), extra_digest)
        self.assertEqual(sha256(red), old_digest)
        self.sessions.verify(self.sessions.load(state['session_id']))

    def test_corrected_source_color_wins_over_filename_only_for_the_same_photo(self):
        report = self.root / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\nME42-Blue-S\tB000000002\n', encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        source = self.image(self.root / 'ME42 source', 'Red-1.png', 'blue')
        target_photo = self.image(self.root / 'ME42 target', 'Red-2.png', 'red')
        target = self.sessions.open_root(target_photo.parent)
        source_draft = self.sessions.open_root(source.parent)
        self.sessions.update(source_draft['session_id'], {'revision': source_draft['revision'],
            'layout': [{**source_draft['files'][0], 'color': 'Blue'}]})
        plan = self.drops.preview([str(source)], target['session_id'])
        merged = self.drops.apply(plan['preview_id'])['session']
        added = next(row for row in merged['files'] if row['source_path'] != str(target_photo))
        self.assertEqual((added['color'], added['position']), ('Blue', None))
        self.sessions.update(merged['session_id'], {'revision': merged['revision'], 'layout': [
            {**row, 'position': 1} if row['id'] == added['id'] else row for row in merged['files']]})
        preview = self.pipeline.exports.prepare(merged['session_id'], 'package', colors=['Blue'],
                                                slots=['MAIN'], output_root=self.output)
        result = self.pipeline.start(preview['preview_id'], background=False)
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B000000002.MAIN.png'])
            self.assertEqual(package.read(package.namelist()[0]), source.read_bytes())
        saved = source.rename(self.root / 'approved-original.png')
        source.write_bytes(saved.read_bytes())
        self.assertNotEqual(source.stat().st_ino, saved.stat().st_ino)
        other = self.image(self.root / 'ME42 other', 'Blue-2.png')
        sid = self.sessions.open_root(other.parent)['session_id']
        changed = self.drops.apply(self.drops.preview([str(source)], sid)['preview_id'])['session']
        self.assertEqual(next(r for r in changed['files'] if r['source_path'] != str(other))['color'], 'Red')

    def test_new_color_choices_saved_by_retained_desktops_follow_the_same_source(self):
        from session_v3 import Sessions as V30
        from session_v31 import Sessions as V31
        from session_v32 import Sessions as V32
        from session_v33 import Sessions as V33

        for version in (V30, V31, V32, V33):
            with self.subTest(version=version.__module__):
                source = self.image(self.root / version.__module__, 'Red-1.png')
                legacy = version(self.sessions.workspace)
                draft = legacy.open_root(source.parent)
                legacy.update(draft['session_id'], {'revision': draft['revision'],
                    'layout': [{**draft['files'][0], 'color': 'Blue'}]})
                reopened = self.sessions.open_root(source.parent)
                self.assertEqual(reopened['files'][0]['color'], 'Blue')

    def test_external_supplement_uses_reliable_and_recent_manually_confirmed_colors(self):
        report = self.root / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\nME42-Blue-S\tB000000002\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        root = self.root / 'ME42 photos'
        self.image(root, 'Red-1.png')
        target = self.sessions.open_root(root)
        source = self.root / 'supplement'
        reliable = self.image(source, 'Red-2-7.png', 'green')
        manual = self.image(source, 'Red-3-custom.png', 'gold')
        self.sessions.remember_colors(
            [{'destination': str(path), 'sha256': sha256(path), 'color': 'Blue'} for path in (reliable, manual)],
            'historical-suffix',
        )
        prior = self.sessions.open_root(source)
        by_name = {Path(row['source_path']).name: row for row in prior['files']}
        self.assertIsNone(by_name[manual.name]['color'])
        self.assertEqual(by_name[manual.name]['color_candidates'], ['Blue'])
        layout = [{**row, 'color': 'Red', 'position': None} if row['id'] == by_name[manual.name]['id']
                  else row for row in prior['files']]
        self.sessions.update(prior['session_id'], {'revision': prior['revision'], 'layout': layout})

        plan = self.drops.preview([str(source)], target['session_id'])
        state = self.drops.apply(plan['preview_id'])['session']
        by_name = {Path(row['source_path']).name: row for row in state['files']}
        self.assertEqual([by_name[path.name]['color'] for path in (reliable, manual)], ['Red', 'Red'])
        positions = {reliable.name: 2, manual.name: 3}
        layout = [{**row, 'position': positions.get(name, row['position'])} for name, row in by_name.items()]
        self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': layout})
        slot_plan = self.pipeline.exports.prepare(
            state['session_id'], colors=['Red'], slots=['PT01', 'PT02'], output_root=self.output)
        exported = self.pipeline.start(slot_plan['preview_id'], background=False)
        self.assertEqual(exported['status'], 'packaged', exported)
        with ZipFile(exported['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.PT01.png', 'B000000001.PT02.png'])
            self.assertEqual(archive.read('B000000001.PT01.png'), reliable.read_bytes())
            self.assertEqual(archive.read('B000000001.PT02.png'), manual.read_bytes())

    def test_suffix_chain_can_vacate_occupied_names_and_refuses_foreign_occupants(self):
        source = self.root / 'suffix chain'
        first = self.image(source, 'Red.jpg')
        second = self.image(source, 'Red-.jpg', 'navy')
        final = source / 'Red--.jpg'
        state = self.sessions.open_root(source)
        originals = [(p.stat().st_ino, p.read_bytes()) for p in (first, second)]
        positions = {r['id']: r['position'] for r in state['files']}

        final.mkdir()
        with self.assertRaisesRegex(InputError, '被其他文件占用'):
            self.preparation.prepare('suffix', root=source)
        self.assertTrue(final.is_dir())
        final.rmdir()
        plan = self.preparation.prepare('suffix', root=source)
        self.assertEqual({(r['source'], r['destination']) for r in plan['rows']},
                         {(str(first), str(second)), (str(second), str(final))})
        final.write_bytes(b'synthetic extra file added after preview')
        with self.assertRaisesRegex(InputError, '清单已变化'):
            self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(final.read_bytes(), b'synthetic extra file added after preview')
        self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (first, second)], originals)
        final.unlink()

        plan = self.preparation.prepare('suffix', root=source)
        task = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'renamed', task)
        self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (second, final)], originals)
        saved = self.sessions.load(state['session_id'])
        self.assertEqual({r['id']: r['position'] for r in saved['files']}, positions)
        self.assertEqual({Path(r['source_path']) for r in saved['files']}, {second, final})
        first.write_bytes(b'synthetic occupant at the old name')
        with self.assertRaisesRegex(InputError, '被其他文件占用'):
            self.preparation.undo(task['task_id'])
        self.assertEqual(first.read_bytes(), b'synthetic occupant at the old name')
        self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (second, final)], originals)
        first.unlink()
        self.assertEqual(self.preparation.undo(task['task_id'])['status'], 'undone')
        self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (first, second)], originals)
        self.assertFalse(final.exists())

    def test_flat_transition_indexes_exact_names_once_per_phase(self):
        import pipeline_v3

        root = self.root / 'flat'
        entries = []
        for index in range(12):
            photo = self.image(root, f'Original-{index}.png')
            info = photo.stat()
            entries.append({'old': str(photo), 'new': str(root / f'Final-{index}.png'), 'temporary': None,
                            'file_id': [info.st_dev, info.st_ino], 'size': info.st_size, 'sha256': sha256(photo)})
        record = {'entries': entries, 'allowed_roots': [str(root)], 'status': 'prepared'}
        journal = self.root / 'flat-journal.json'
        listing = Path.iterdir
        for direction in ('new', 'old'):
            calls = []
            def list_directory(parent):
                calls.append(parent)
                return listing(parent)
            with (patch.object(Path, 'iterdir', list_directory),
                  patch.object(pipeline_v3, 'sha256', wraps=sha256) as digests):
                transition(record, journal, direction)
            self.assertLessEqual(calls.count(root), 2)
            self.assertLessEqual(digests.call_count, 3 * len(entries))
            for row in entries:
                path = Path(row[direction])
                self.assertEqual((path.stat().st_ino, path.stat().st_size, sha256(path)),
                                 (row['file_id'][1], row['size'], row['sha256']))

    def test_transition_precommits_all_staging_paths_and_resumes_a_second_interruption(self):
        from picture_move import move_picture_verified

        source = self.root / 'write-ahead'
        photos = [self.image(source, f'Red ({n}).png') for n in range(4)]
        entries = []
        for path in photos:
            info = path.stat()
            entries.append({'old': str(path), 'new': str(path.with_name(path.stem + '-new.png')),
                            'file_id': [info.st_dev, info.st_ino], 'sha256': sha256(path),
                            'size': info.st_size, 'temporary': None})
        record = {'entries': entries, 'allowed_roots': [str(source)], 'status': 'prepared'}
        journal = self.root / 'move-record.json'
        durable_json(journal, record)

        # Simulate process stops immediately after a final move, then after
        # re-staging that completed file while restoring the batch.
        for direction, stop in (('new', len(photos) + 1), ('old', 1)):
            moves = []
            def interrupt(current, target, entry):
                if not moves:
                    saved = load_json(journal)
                    self.assertEqual(saved['status'], 'moving')
                    self.assertTrue(all(row['temporary'] for row in saved['entries']))
                move_picture_verified(current, target, entry)
                moves.append(target)
                if len(moves) == stop:
                    raise OSError('synthetic stop after a move')
            with (patch('pipeline_v3.durable_json', wraps=durable_json) as writes,
                  patch('pipeline_v3.move_picture_verified', side_effect=interrupt),
                  self.assertRaisesRegex(OSError, 'synthetic stop')):
                transition(load_json(journal), journal, direction)
            self.assertEqual(writes.call_count, 1)

        with patch('pipeline_v3.durable_json', wraps=durable_json) as writes:
            transition(load_json(journal), journal, 'old')
        self.assertEqual(writes.call_count, 0)
        for path, entry in zip(photos, entries):
            self.assertEqual(([path.stat().st_dev, path.stat().st_ino], sha256(path)),
                             (entry['file_id'], entry['sha256']))
            self.assertFalse(Path(entry['new']).exists())

        # Previous journals only named the individual temporaries already
        # reached by the staging loop. Keep that evidence during recovery.
        legacy = load_json(journal)
        for row in legacy['entries'][1:]:
            row['temporary'] = None
        durable_json(journal, legacy)
        first = legacy['entries'][0]
        move_picture_verified(Path(first['old']), Path(first['temporary']), first)
        transition(load_json(journal), journal, 'old')
        self.assertTrue(all(p.stat().st_ino == row['file_id'][1] for p, row in zip(photos, entries)))

        # A name recorded for a future move can acquire a foreign occupant.
        # The verified original must be restored without touching that occupant.
        def occupy_last(path, value):
            durable_json(path, value)
            Path(value['entries'][-1]['temporary']).write_bytes(b'synthetic foreign file')
        with (patch('pipeline_v3.durable_json', side_effect=occupy_last),
              self.assertRaisesRegex(InputError, '临时文件名已存在')):
            transition(load_json(journal), journal, 'new')
        interrupted = load_json(journal)
        foreign = Path(interrupted['entries'][-1]['temporary'])
        transition(interrupted, journal, 'old')
        self.assertEqual(foreign.read_bytes(), b'synthetic foreign file')
        for path, entry in zip(photos, entries):
            self.assertEqual((path.stat().st_ino, sha256(path)), (entry['file_id'][1], entry['sha256']))

    def test_cli_open_saves_verified_suffix_colors_and_slots_on_first_write(self):
        source = self.root / 'initial colors'
        blue_name = self.image(source, 'Blue-1.png', 'blue')
        self.image(source, 'Red-1.png')
        state = self.sessions.open_root(source)
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'color': 'Red', 'position': 2} if row['source_path'] == str(blue_name) else row
            for row in state['files']
        ]})
        suffix = self.preparation.prepare('suffix', root=source, suffix='-proof', session_id=sid)
        self.assertEqual(self.preparation.start(suffix['preview_id'], background=False)['status'], 'renamed')
        self.assertTrue((source / 'Blue-1-proof.png').is_file())
        before = set(self.sessions.session_paths())
        worker = r"""
import os
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import session_v3
from workflow_v34 import main
save = session_v3.durable_json
def exit_after_first_draft(path, value):
    first = path.name == 'session.json' and not path.exists()
    save(path, value)
    if first:
        os._exit(73)
sys.argv = ['workflow_v34', *sys.argv[2:]]
with patch.object(session_v3, 'durable_json', exit_after_first_draft):
    raise SystemExit(main())
"""
        args = [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), '--workspace',
                str(self.sessions.workspace), 'open', '--root', str(source)]
        pending = subprocess.run(args, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(pending.returncode, 2, pending.stdout + pending.stderr)
        review = json.loads(pending.stdout)['reorder_review']
        self.assertEqual(review['changes'][0]['after'], ['Blue-1-proof.png'])
        self.assertEqual(set(self.sessions.session_paths()), before)
        run = subprocess.run([*args, '--confirm-reorder', review['review_id']],
                             capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
        journal, = set(self.sessions.session_paths()) - before
        saved = load_json(journal)
        expected = [('Blue-1-proof.png', 'Red', 1), ('Red-1-proof.png', 'Red', 2)]
        self.assertEqual([(Path(row['source_path']).name, row['color'], row['position']) for row in saved['files']],
                         expected)
        self.assertEqual((saved['active_color'], saved['revision'], saved['content_revision']), ('Red', 0, 0))
        reopened = Sessions(self.sessions.workspace).load(saved['session_id'])
        self.assertEqual(reopened, saved)

    def test_shared_draft_follows_ordinary_and_suffix_moves_without_opening_between_batches(self):
        root = self.root / 'Shared source'
        photo = self.image(root, 'Red (1).png')
        digest = sha256(photo)
        saved = self.sessions.open_root(root)
        sid = saved['session_id']
        self.sessions.update(sid, {'revision': saved['revision'],
                                  'layout': [{**saved['files'][0], 'position': 5}]})
        selected = self.drops.apply(self.drops.preview([str(photo)])['preview_id'])['session']
        batch = self.pipeline.prepare(selected['session_id'], 'organize')
        self.assertEqual(self.pipeline.start(batch['preview_id'], background=False)['status'], 'organized')
        prep = self.preparation.prepare('suffix', root=root, suffix='-7')
        renamed = self.preparation.start(prep['preview_id'], background=False)
        self.assertEqual(renamed['status'], 'renamed')
        resumed = Sessions(self.sessions.workspace).load(sid)
        path = root / 'Red-1-7.png'
        self.assertEqual([(row['source_path'], row['position']) for row in resumed['files']], [(str(path), 5)])
        self.assertEqual(sha256(path), digest)
        batch = self.pipeline.prepare(sid, 'organize')
        self.assertEqual(self.pipeline.start(batch['preview_id'], background=False)['status'], 'organized')
        self.assertEqual(sha256(root / 'Red-5.png'), digest)

    def test_archived_only_draft_cannot_organize_back_into_a_substituted_root(self):
        parent = self.root / 'Parent'
        child = parent / 'angles'
        original = self.image(child, 'Red (1).png')
        self.image(parent, 'Blue-1.png', 'blue')
        digest, file_id = sha256(original), original.stat().st_ino
        state = self.sessions.open_root(child)
        sid = state['session_id']
        whole = self.sessions.open_root(parent)
        self.sessions.update(whole['session_id'], {'revision': whole['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in whole['files']
        ]})
        archived = self.pipeline.prepare(whole['session_id'], 'organize')
        self.assertEqual(self.pipeline.start(archived['preview_id'], background=False)['status'], 'organized')
        stored = Path(self.sessions.load(sid)['files'][0]['source_path'])
        self.assertEqual((stored.stat().st_ino, sha256(stored)), (file_id, digest))
        self.assertFalse(original.exists())
        for legacy in (False, True):
            if legacy:
                old = self.sessions.load(sid)
                old.pop('root_file_id')
                durable_json(self.sessions.file(sid), old)
            frozen = self.pipeline.prepare(sid, 'organize')
            parked = child.rename(parent / 'original angles')
            child.mkdir()
            bystander = child / 'notes.txt'
            bystander.write_bytes(b'unrelated replacement directory')
            if not legacy:
                with self.subTest(stage='preview'), self.assertRaisesRegex(InputError, '原图目录.*替换'):
                    self.pipeline.prepare(sid, 'organize')
            failed = self.pipeline.start(frozen['preview_id'], background=False)
            self.assertEqual(failed['status'], 'organize-failed', failed)
            self.assertIn('原图目录', failed['error'])
            self.assertFalse((self.pipeline.task_path(frozen['job_id']) / 'organize-record.json').exists())
            self.assertEqual(list(child.iterdir()), [bystander])
            self.assertEqual(bystander.read_bytes(), b'unrelated replacement directory')
            self.assertEqual((stored.stat().st_ino, sha256(stored)), (file_id, digest))
            child.rename(parent / f'kept replacement {legacy}')
            parked.rename(child)
        fresh = self.pipeline.prepare(sid, 'organize')
        execute = self.pipeline._execute_locked
        def verify_pin(*args, **kwargs):
            if os.name == 'nt':
                with self.assertRaises(PermissionError):
                    child.rename(parent / 'rename while committing')
            return execute(*args, **kwargs)
        with patch.object(self.pipeline, '_execute_locked', side_effect=verify_pin):
            restored = self.pipeline.start(fresh['preview_id'], background=False)
        self.assertEqual(restored['status'], 'organized', restored)
        target = child / 'Red-1.png'
        self.assertEqual((target.stat().st_ino, sha256(target)), (file_id, digest))
        self.assertFalse(stored.exists())

    def test_child_draft_can_deliver_an_exact_original_from_its_parents_archive(self):
        parent = self.root / 'Parent source'
        child = parent / 'angles'
        sibling = parent / 'other angles'
        red = self.image(child, 'Red (1).png')
        unrelated = self.image(sibling, 'Red (2).png', 'darkred')
        self.image(parent, 'Blue-1.png', 'blue')
        digest, unrelated_digest = sha256(red), sha256(unrelated)
        report = self.root / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        saved = self.sessions.open_root(child)
        sid = saved['session_id']
        self.sessions.update(sid, {'revision': saved['revision'],
                                  'layout': [{**saved['files'][0], 'position': 5}]})
        whole = self.sessions.open_root(parent)
        self.sessions.update(whole['session_id'], {'revision': whole['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in whole['files']
        ]})
        parent_plan = self.pipeline.prepare(whole['session_id'], 'organize')
        self.assertEqual(self.pipeline.start(parent_plan['preview_id'], background=False)['status'], 'organized')
        archive = Path(parent_plan['archive_root'])
        copied = archive / child.name / red.name
        other = archive / sibling.name / unrelated.name
        reopened = Sessions(self.sessions.workspace).load(sid)
        self.assertEqual([(row['source_path'], row['position']) for row in reopened['files']], [(str(copied), 5)])
        self.assertEqual(self.sessions.allowed(reopened), [child, copied])
        self.sessions.confirm_product(sid, 'ME42')
        for destination in (archive.parent, archive, copied.parent):
            with self.subTest(destination=destination):
                with self.assertRaisesRegex(InputError, '备用目录之外'):
                    self.pipeline.prepare(sid, 'images', output_root=destination)
                with self.assertRaisesRegex(InputError, '备用目录之外'):
                    self.pipeline.exports.prepare(sid, 'images', slots=['PT04'], output_root=destination)
        # An ordinary preview saved before this check must stop before moving originals.
        with patch('plan_v32.require_output_outside_sources'):
            unsafe = self.pipeline.prepare(sid, 'images', output_root=copied.parent)
        rejected = self.pipeline.start(unsafe['preview_id'], background=False)
        self.assertEqual(rejected['status'], 'organize-failed', rejected)
        self.assertIn('备用目录之外', rejected['error'])
        self.assertEqual(sha256(copied), digest)
        self.assertFalse(Path(unsafe['delivery_root']).exists())
        package = self.pipeline.exports.prepare(sid, colors=['Red'], slots=['PT04'], output_root=self.output)
        finished = self.pipeline.start(package['preview_id'], background=False)
        self.assertEqual(finished['status'], 'packaged', finished)
        with ZipFile(finished['zip_files'][0]) as archive_file:
            self.assertEqual(archive_file.namelist(), ['B000000001.PT04.png'])
            self.assertEqual(archive_file.read('B000000001.PT04.png'), copied.read_bytes())

        def fail_while_staged(record, journal, direction, **kwargs):
            if direction == 'new':
                return transition(record, journal, direction, fault_after=1)
            return transition(record, journal, direction, **kwargs)

        plan = self.pipeline.prepare(sid, 'organize')
        with patch('pipeline_v3.transition', side_effect=fail_while_staged):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['recovery_status'], 'rolled-back', failed)
        self.assertEqual(sha256(copied), digest)
        plan = self.pipeline.prepare(sid, 'organize')
        self.assertEqual(self.pipeline.start(plan['preview_id'], background=False)['status'], 'organized')
        self.assertEqual(sha256(child / 'Red-5.png'), digest)
        self.assertEqual(sha256(other), unrelated_digest)
        self.assertFalse(copied.exists())

    def test_archive_draft_rename_rebinds_child_and_preserves_its_zip_and_neighbors(self):
        def cli(*args):
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                 '--workspace', str(self.sessions.workspace), *map(str, args)],
                capture_output=True, text=True, encoding='utf-8', timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        parent = self.root / 'Parent source'
        child = parent / 'angles'
        original = self.image(child, 'Red (1).png')
        neighbor = self.image(parent / 'other', 'Red (2).png', 'darkred')
        original_bytes = original.read_bytes()
        self.image(parent, 'Blue-1.png', 'blue')
        report = self.root / 'mapping.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)

        saved = cli('open', '--root', child)
        sid = saved['session_id']
        self.sessions.update(sid, {'revision': saved['revision'],
                                  'layout': [{**saved['files'][0], 'position': 5}]})
        cli('confirm-product', '--session', sid, '--sku', 'ME42')
        parent_state = cli('open', '--root', parent)
        parent_sid = parent_state['session_id']
        self.sessions.update(parent_sid, {'revision': parent_state['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in parent_state['files']
        ]})
        organized = cli('run', '--session', parent_sid, '--only-organize')
        self.assertEqual(organized['status'], 'organized')
        archive, = map(Path, organized['archive_roots'])
        archived = archive / original.relative_to(parent)
        renamed = archived.with_name('Red approved.png')
        outside = archive / neighbor.relative_to(parent)
        neighbor_identity = outside.stat().st_ino, sha256(outside)
        sidecar = archived.parent / 'notes.txt'
        sidecar.write_bytes(b'keep')
        self.assertEqual(self.sessions.load(sid)['files'][0]['source_path'], str(archived))

        archive_state = cli('open', '--root', archive)
        row = next(row for row in archive_state['files'] if row['source_path'] == str(archived))
        order = self.root / 'approved rename.json'
        confirmed = self.sessions.export(archive_state, confirmed=True)
        confirmed.update(operation='rename-only', rename_targets=[{'id': row['id'], 'name': renamed.name}])
        durable_json(order, confirmed)
        named = cli('run', '--order', order)
        self.assertEqual(named['status'], 'organized')

        rebound = Sessions(self.sessions.workspace).load(sid)
        self.assertEqual([(row['source_path'], row['position']) for row in rebound['files']], [(str(renamed), 5)])
        self.assertEqual(self.sessions.allowed(rebound), [child, renamed])
        self.assertEqual(rebound['archive_roots'], [])
        finished = cli('slot-run', '--session', sid, '--color', 'Red', '--slot', 'PT04', '--output-root', self.output)
        self.assertEqual(finished['status'], 'packaged', finished)

        cli('undo', '--task', named['task_id'])
        restored = Sessions(self.sessions.workspace).load(sid)
        self.assertEqual([(row['source_path'], row['position']) for row in restored['files']], [(str(archived), 5)])
        self.assertEqual(self.sessions.allowed(restored), [child, archived])
        self.assertEqual((outside.stat().st_ino, sha256(outside)), neighbor_identity)
        self.assertEqual(sidecar.read_bytes(), b'keep')
        with ZipFile(finished['zip_files'][0]) as result:
            self.assertEqual(result.namelist(), ['B000000001.PT04.png'])
            self.assertEqual(result.read('B000000001.PT04.png'), original_bytes)

        archived.rename(archived.with_name('Manual change.png'))
        retained = Sessions(self.sessions.workspace).load(sid)
        self.assertEqual(retained['files'][0]['source_path'], str(archived))
        self.assertEqual(retained['revision'], restored['revision'])
        with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
            self.sessions.verify(retained)

    def test_old_page_rename_in_archive_rebinds_only_registered_photos_and_supports_undo(self):
        def cli(entry, *args):
            result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / entry), *map(str, args),
                                     '--workspace', str(self.sessions.workspace)],
                                    capture_output=True, text=True, encoding='utf8', timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        def rename(owner, source, target):
            manifest = self.root / 'legacy-rename.json'
            files = [{'path': p.relative_to(owner).as_posix(), 'size': p.stat().st_size, 'sha256': sha256(p)}
                     for p in owner.rglob('*.png')]
            durable_json(manifest, {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                                    'operation': 'rename-only', 'folder_name': owner.name, 'files': files, 'renames': [
                                        {'source': source.relative_to(owner).as_posix(),
                                         'target': target.relative_to(owner).as_posix()}]})
            job = cli('workflow.py', 'rename', '--root', owner, '--order', manifest)
            self.assertEqual(job['status'], 'renamed')
            return job['rename_record']

        report = self.root / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\nME42-Blue-S\tB000000002\n', encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        for entry_point in ('batch', 'container'):
            with self.subTest(entry_point=entry_point):
                root = self.root / entry_point / 'ME42'
                child = root / 'angles'
                original = self.image(child, 'Red (1).png')
                data = original.read_bytes()
                self.image(root, 'Blue-1.png', 'blue')
                neighbor = self.image(root / 'other', 'Red (2).png', 'darkred')
                child_sid = cli('workflow_v34.py', 'open', '--root', child)['session_id']
                parent = cli('workflow_v34.py', 'open', '--root', root)
                sid = parent['session_id']
                self.sessions.update(sid, {'revision': parent['revision'], 'layout': [
                    {**row, 'position': None} if row['color'] == 'Red' else row for row in parent['files']]})
                done = cli('workflow_v34.py', 'run', '--session', sid, '--only-organize')
                archive = Path(done['archive_roots'][0])
                old = archive / original.relative_to(root)
                new = old.with_name('Red approved.png')
                other = archive / neighbor.relative_to(root)
                neighbor_identity = other.stat().st_ino, sha256(other)
                archive_sid = cli('workflow_v34.py', 'open', '--root', old.parent)['session_id']
                child_state = self.sessions.load(child_sid)
                self.assertEqual(self.sessions.allowed(child_state), [child, old])
                photo_id = next(row['id'] for row in self.sessions.load(sid)['files'] if row['source_path'] == str(old))
                record = rename(archive if entry_point == 'batch' else archive.parent, old, new)

                # A real move outside the registered batch and a byte-identical replacement
                # at the expected target provide neither an approved path nor the original file.
                unrelated = archive.parent / 'unregistered sibling'
                unrelated.mkdir()
                parked = new.rename(unrelated / 'before.png')
                wrong = unrelated / new.name
                foreign_record = rename(unrelated, parked, wrong)
                new.write_bytes(data)
                self.assertNotEqual(new.stat().st_ino, wrong.stat().st_ino)
                unresolved = Sessions(self.sessions.workspace).load(sid)
                self.assertEqual(next(row['source_path'] for row in unresolved['files'] if row['id'] == photo_id), str(old))
                self.assertEqual(Sessions(self.sessions.workspace).load(child_sid)['files'][0]['source_path'], str(old))
                with self.assertRaises(InputError):
                    self.sessions.verify(unresolved)
                cli('workflow.py', 'undo', '--record', foreign_record)
                new.unlink()
                parked.rename(new)

                parent = Sessions(self.sessions.workspace).load(sid)
                parent_row = next(row for row in parent['files'] if row['id'] == photo_id)
                self.assertEqual((parent_row['source_path'], parent_row['position']), (str(new), None))
                self.assertEqual(parent['archive_roots'], [str(archive)])
                child_state = self.sessions.load(child_sid)
                self.assertEqual(self.sessions.allowed(child_state), [child, new])
                self.assertEqual(self.sessions.load(archive_sid)['files'][0]['source_path'], str(new))
                self.sessions.update(sid, {'revision': parent['revision'], 'layout': [
                    {**row, 'position': 5} if row['id'] == photo_id else row for row in parent['files']]})
                packed = cli('workflow_v34.py', 'slot-run', '--session', sid, '--slot', 'PT04', '--color', 'Red',
                             '--output-root', self.output)
                with ZipFile(packed['zip_files'][0]) as opened:
                    self.assertEqual(opened.namelist(), ['B000000001.PT04.png'])
                    self.assertEqual(opened.read(opened.namelist()[0]), data)
                self.assertEqual(cli('workflow.py', 'undo', '--record', record)['status'], 'undone')
                restored = next(row for row in self.sessions.load(sid)['files'] if row['id'] == photo_id)
                self.assertEqual((restored['source_path'], restored['position']), (str(old), 5))
                self.assertEqual(self.sessions.allowed(self.sessions.load(child_sid)), [child, old])
                self.assertEqual(self.sessions.load(archive_sid)['files'][0]['source_path'], str(old))
                self.assertEqual((other.stat().st_ino, sha256(other)), neighbor_identity)

    def test_child_naming_undo_recovers_in_the_parent_archive_and_preserves_neighbors(self):
        parent = self.root / 'Parent source'
        child = parent / 'angles'
        red = self.image(child, 'Red (1).png')
        self.image(parent, 'Blue-1.png', 'blue')
        digest = sha256(red)
        local = self.sessions.open_root(child)
        sid = local['session_id']
        child_plan = self.pipeline.prepare(sid, 'organize')
        self.assertEqual(self.pipeline.start(child_plan['preview_id'], background=False)['status'], 'organized')
        whole = self.sessions.open_root(parent)
        self.sessions.update(whole['session_id'], {'revision': whole['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in whole['files']
        ]})
        parent_plan = self.pipeline.prepare(whole['session_id'], 'organize')
        self.assertEqual(self.pipeline.start(parent_plan['preview_id'], background=False)['status'], 'organized')
        archive = Path(parent_plan['archive_root']) / child.name
        moved = archive / 'Red-1.png'
        expected = archive / red.name
        self.assertEqual(self.sessions.allowed(self.sessions.load(sid)), [child, moved])
        neighbor = archive / 'unrelated.txt'
        neighbor.write_bytes(b'preserve another local file')
        self.image(archive, expected.name, 'blue')
        unrelated_digest = sha256(expected)
        with self.assertRaisesRegex(InputError, '目标名称已被其他文件占用'):
            self.pipeline.undo(child_plan['job_id'])
        self.assertEqual(sha256(expected), unrelated_digest)
        parked = expected.with_name('unrelated.png')
        expected.rename(parked)
        script = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import pipeline_v3
from pipeline_v34 import Pipeline
from session_v34 import Sessions
move_picture = pipeline_v3.move_picture_verified
def stop_after_staging(path, target, entry):
    move_picture(path, target, entry)
    if path == Path(sys.argv[4]) and Path(target).name.startswith('.__glassbox_v3_'):
        os._exit(73)
with patch.object(pipeline_v3, 'move_picture_verified', stop_after_staging):
    Pipeline(Sessions(sys.argv[2])).undo(sys.argv[3])
raise AssertionError('naming undo did not reach temporary filename')
"""
        run = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', script, str(SCRIPTS), str(self.sessions.workspace),
             child_plan['job_id'], str(moved)], capture_output=True, text=True, encoding='utf-8', timeout=30,
        )
        self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
        undo_record = load_json(self.pipeline.task_path(child_plan['job_id']) / 'name-undo-v31.json')
        self.assertEqual(sha256(Path(undo_record['entries'][0]['temporary'])), digest)
        self.assertEqual(self.pipeline.task(child_plan['job_id'])['naming_undo_status'], 'needs-recovery')
        restored = self.pipeline.undo(child_plan['job_id'])
        self.assertEqual(restored['files'][0]['source_path'], str(expected))
        self.assertEqual(self.sessions.allowed(Sessions(self.sessions.workspace).load(sid)), [child, expected])
        self.assertEqual(sha256(expected), digest)
        self.assertEqual(sha256(parked), unrelated_digest)
        self.assertEqual(neighbor.read_bytes(), b'preserve another local file')

    def test_child_advanced_rename_in_parent_archive_restricts_targets_and_recovers(self):
        self._exercise_child_archived_rename('detail-final.png')

    @unittest.skipUnless(os.name == 'nt', 'Exercises Windows case-insensitive path equality')
    def test_child_advanced_case_only_rename_recovers_and_restores_exact_spelling(self):
        self._exercise_child_archived_rename('red (1).png')

    @unittest.skipUnless(os.name == 'nt', 'Exercises exact filenames on a case-insensitive source volume')
    def test_shared_draft_rebinds_committed_case_changes_for_scoped_output_once(self):
        product = self.root / 'ME42 photos'
        self.image(product, 'Red (7).png')
        blue = self.image(product, 'Blue.png', 'blue')
        lower = blue.with_name('blue.png')
        self.assertEqual(blue, lower)
        original_id = blue.stat().st_ino
        original_hash = sha256(blue)
        report = self.root / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\nME42-Blue-S\tB000000002\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        whole = self.sessions.open_root(product)
        sid = whole['session_id']
        saved = self.sessions.update(sid, {'revision': whole['revision'], 'layout': [
            {**row, 'position': 5 if row['color'] == 'Blue' else 1} for row in whole['files']
        ]})
        prior_blue = next(row for row in saved['files'] if row['color'] == 'Blue')
        selected = self.drops.apply(self.drops.preview([str(blue)])['preview_id'])['session']
        plan = self.pipeline.prepare(selected['session_id'], 'organize', operation='rename-only',
                                     targets=[{'id': selected['files'][0]['id'], 'name': lower.name}])
        finished = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(finished['status'], 'organized', finished)
        self.assertIn(lower.name, [path.name for path in product.iterdir()])

        resumed = Sessions(self.sessions.workspace).load(sid)
        self.assertEqual(resumed['revision'], saved['revision'] + 1)
        self.assertIn({**prior_blue, 'source_path': str(lower)}, resumed['files'])
        frozen = self.sessions.file(sid).read_bytes()
        self.assertEqual(self.sessions.load(sid), resumed)
        self.assertEqual(self.sessions.file(sid).read_bytes(), frozen)
        preview = self.pipeline.prepare(sid, 'images', output_root=self.output,
                                        scope={'mode': 'colors', 'colors': ['Red']})
        output = self.pipeline.start(preview['preview_id'], background=False)
        self.assertEqual(output['status'], 'images-ready', output)
        self.assertEqual([path.name for path in Path(output['images_dir']).iterdir()], ['B000000001.MAIN.png'])
        self.assertIn(lower.name, [path.name for path in product.iterdir()])
        self.assertEqual((lower.stat().st_ino, sha256(lower)), (original_id, original_hash))
        after_output = self.sessions.load(sid)
        self.assertIn({**prior_blue, 'source_path': str(lower)}, after_output['files'])

        self.pipeline.undo(plan['job_id'])
        restored = self.sessions.load(sid)
        self.assertEqual(restored['revision'], after_output['revision'] + 1)
        self.assertIn(prior_blue, restored['files'])
        self.assertIn(blue.name, [path.name for path in product.iterdir()])
        intermediate = blue.rename(blue.with_name('temporary.png'))
        manual = intermediate.rename(blue.with_name('BLUE.png'))
        self.assertEqual(self.sessions.load(sid), restored)
        self.assertIn(manual.name, [path.name for path in product.iterdir()])
        self.assertEqual((manual.stat().st_ino, sha256(manual)), (original_id, original_hash))

    def test_legacy_cli_rename_rebinds_a_draft_only_after_committing(self):
        stop_before_commit = r"""
import os
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import rename_files
import workflow_v34
move = rename_files._move
def stop_at_last_name(root, old, new, entry):
    move(root, old, new, entry)
    if new == 'approved.png':
        os._exit(73)
sys.argv.pop(1)
with patch.object(rename_files, '_move', stop_at_last_name):
    raise SystemExit(workflow_v34.main())
"""
        interpreter = [sys.executable, '-B', '-X', 'utf8']
        cli = [*interpreter, str(SCRIPTS / 'workflow_v34.py')]
        options = ['--workspace', str(self.sessions.workspace)]
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                product = self.root / f'photos-{interrupted}'
                red = self.image(product, 'Red (7).png')
                blue = self.image(product, 'Blue-1.png', 'blue')
                notes = product / 'notes.txt'
                notes.write_bytes(b'untouched sidecar')
                digest = sha256(red)
                blue_identity = blue.stat().st_ino, sha256(blue)
                opened = self.sessions.open_root(product)
                sid = opened['session_id']
                saved = self.sessions.update(sid, {'revision': opened['revision'], 'layout': [
                    {**row, 'position': 6 if row['color'] == 'Red' else 2} for row in opened['files']
                ]})
                red_row = next(row for row in saved['files'] if row['color'] == 'Red')
                blue_row = next(row for row in saved['files'] if row['color'] == 'Blue')
                target = product / 'approved.png'
                order = self.root / f'legacy-{interrupted}.json'
                durable_json(order, {
                    'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                    'folder_name': product.name, 'operation': 'rename-only',
                    'files': [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                              for path in (red, blue)],
                    'renames': [{'source': red.name, 'target': target.name}],
                })
                previous = set(self.pipeline.tasks.glob('*/rename-record.json'))
                command = [*interpreter, '-c', stop_before_commit, str(SCRIPTS)] if interrupted else cli
                run = subprocess.run([*command, *options, 'rename', '--root', str(product), '--order', str(order)],
                                     capture_output=True, text=True, encoding='utf-8', timeout=30)
                self.assertEqual(run.returncode, 73 if interrupted else 0, run.stdout + run.stderr)
                record, = set(self.pipeline.tasks.glob('*/rename-record.json')) - previous
                self.assertEqual(sha256(target), digest)
                reopened = Sessions(self.sessions.workspace).load(sid)
                if interrupted:
                    self.assertEqual(load_json(record)['status'], 'moving')
                    self.assertEqual(reopened, saved)
                    with self.assertRaisesRegex(InputError, '原图目录有未完成的改名恢复'):
                        self.pipeline.prepare(sid, 'organize')
                else:
                    self.assertEqual(json.loads(run.stdout)['status'], 'renamed')
                    self.assertEqual(reopened['revision'], saved['revision'] + 1)
                    self.assertIn({**red_row, 'source_path': str(target)}, reopened['files'])
                    self.assertIn(blue_row, reopened['files'])
                    self.assertEqual(self.sessions.load(sid), reopened)
                    check = self.pipeline.prepare(sid, 'organize', scope={'mode': 'colors', 'colors': ['Red']})
                    self.assertEqual([row['old'] for row in check['entries']], [str(target)])
                undone = subprocess.run([*cli, *options, 'undo', '--record', str(record)],
                                        capture_output=True, text=True, encoding='utf-8', timeout=30)
                self.assertEqual(undone.returncode, 0, undone.stdout + undone.stderr)
                self.assertEqual(json.loads(undone.stdout)['status'], 'undone')
                restored = Sessions(self.sessions.workspace).load(sid)
                self.assertEqual(restored['files'], saved['files'])
                self.assertEqual(restored['revision'], saved['revision'] + (0 if interrupted else 2))
                self.assertEqual(sha256(red), digest)
                self.assertEqual((blue.stat().st_ino, sha256(blue)), blue_identity)
                self.assertEqual(notes.read_bytes(), b'untouched sidecar')

    def _exercise_child_archived_rename(self, target_name):
        parent = self.root / 'Parent source'
        child = parent / 'angles'
        original = self.image(child, 'Red (1).png')
        self.image(parent, 'Blue-1.png', 'blue')
        original_hash = sha256(original)
        saved = self.sessions.open_root(child)
        sid = saved['session_id']
        self.sessions.update(sid, {'revision': saved['revision'],
                                  'layout': [{**saved['files'][0], 'position': 5}]})
        whole = self.sessions.open_root(parent)
        self.sessions.update(whole['session_id'], {'revision': whole['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in whole['files']
        ]})
        parent_plan = self.pipeline.prepare(whole['session_id'], 'organize')
        self.assertEqual(self.pipeline.start(parent_plan['preview_id'], background=False)['status'], 'organized')
        archive = Path(parent_plan['archive_root']) / child.name
        archived = archive / original.name
        renamed = archive / target_name
        occupied = self.image(archive, 'occupied.png' if archived == renamed else target_name, 'green')
        foreign_hash = sha256(occupied)
        bystander = archive / 'notes.txt'
        bystander.write_bytes(b'keep this file')
        resumed = self.sessions.load(sid)
        uid = resumed['files'][0]['id']

        def preview(name=target_name):
            return self.pipeline.prepare(sid, 'organize', operation='rename-only',
                                         targets=[{'id': uid, 'name': name}])

        with self.assertRaisesRegex(InputError, '目标名被未处理文件占用'):
            preview(occupied.name)
        parked = archive / 'existing file.png'
        occupied.rename(parked)
        interrupted = preview()
        self.assertEqual(interrupted['shared_rename_targets'], {uid: str(renamed)})
        self.assertIn(str(archived), interrupted['allowed_roots'])
        self.assertEqual(interrupted['entries'][0]['new'], str(renamed))
        self.assertNotIn(str(archive), interrupted['allowed_roots'])
        worker = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import pipeline_v3
from pipeline_v34 import Pipeline
from session_v34 import Sessions
move_picture = pipeline_v3.move_picture_verified
def stop_after_target(path, target, entry):
    move_picture(path, target, entry)
    if Path(target) == Path(sys.argv[4]):
        os._exit(73)
with patch.object(pipeline_v3, 'move_picture_verified', stop_after_target):
    Pipeline(Sessions(sys.argv[2])).start(sys.argv[3], background=False)
raise AssertionError('rename did not reach the confirmed target')
"""
        run = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), str(self.sessions.workspace),
             interrupted['preview_id'], str(renamed)], capture_output=True, text=True, encoding='utf-8', timeout=30,
        )
        self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
        self.assertIn(renamed.name, [path.name for path in archive.iterdir()])
        self.assertEqual(sha256(renamed), original_hash)
        self.assertEqual(self.pipeline.task(interrupted['job_id'])['recovery_status'], 'needs-recovery')
        with self.assertRaisesRegex(InputError, '原图目录有未完成的改名恢复') as blocked:
            self.sessions.require_recovered_sources([archived])
        self.assertNotIn('记录暂无法核对', str(blocked.exception))
        recovered = self.pipeline.undo(interrupted['job_id'])
        self.assertEqual(recovered['files'][0]['source_path'], str(archived))
        self.assertEqual(sha256(archived), original_hash)
        self.assertNotIn(renamed.name, [path.name for path in archive.iterdir()])
        plan = preview()
        finished = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(finished['status'], 'organized', finished)
        changed = self.sessions.load(sid)
        self.assertEqual([(row['source_path'], row['position']) for row in changed['files']], [(str(renamed), 5)])
        self.assertEqual(self.sessions.allowed(changed), [child, renamed])
        self.assertIn(renamed.name, [path.name for path in archive.iterdir()])
        restored = self.pipeline.undo(plan['job_id'])
        self.assertEqual(self.sessions.allowed(restored), [child, archived])
        self.assertIn(archived.name, [path.name for path in archive.iterdir()])
        self.assertNotIn(renamed.name, [path.name for path in archive.iterdir()])
        self.assertEqual(sha256(archived), original_hash)
        self.assertEqual(sha256(parked), foreign_hash)
        self.assertEqual(bystander.read_bytes(), b'keep this file')
