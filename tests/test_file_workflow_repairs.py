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
        self.assertEqual(by_name[manual.name]['color'], 'Blue')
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
from pipeline_v34 import Pipeline
from session_v34 import Sessions
rename = Path.rename
def stop_after_staging(path, target):
    rename(path, target)
    if path == Path(sys.argv[4]) and Path(target).name.startswith('.__glassbox_v3_'):
        os._exit(73)
with patch.object(Path, 'rename', stop_after_staging):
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
def stop_at_last_name(root, old, new):
    move(root, old, new)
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
from pipeline_v34 import Pipeline
from session_v34 import Sessions
rename = Path.rename
def stop_after_target(path, target):
    rename(path, target)
    if Path(target) == Path(sys.argv[4]):
        os._exit(73)
with patch.object(Path, 'rename', stop_after_target):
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
