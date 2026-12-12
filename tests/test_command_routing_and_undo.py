"""Exercise CLI dispatch and batch ordering with synthetic local images."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, sha256
from pipeline_v3 import Pipeline as OriginalPipeline
from pipeline_v31 import Pipeline as OldPipeline
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import atomic_text_writer
from session_v34 import Sessions


class CommandRoutingAndUndoTests(unittest.TestCase):
    def test_preparation_previews_cannot_ignore_a_color_slot_or_additional_source(self):
        blue = self.photos / 'Blue 20.png'
        Image.new('RGB', (3, 2), 'blue').save(blue)
        other = self.base / 'other'
        output = self.base / 'output'
        other.mkdir()
        output.mkdir()
        (other / blue.name).write_bytes(blue.read_bytes())
        sid = self.sessions.open_root(self.photos)['session_id']
        prefix = ('--workspace', self.workspace)
        suffix = ('suffix-preview', '--root', self.photos, '--suffix=-x', '--session', sid)
        merge = ('merge-preview', '--folder', self.photos, '--folder', other, '--output-root', output)
        for script in ('workflow_v33.py', 'workflow_v34.py'):
            for command, extra in ((suffix, ('--color', 'Red')), (suffix, ('--slot', 'PT01')),
                                   (suffix, ('--folder', other)), (merge, ('--root', other)),
                                   (merge, ('--all-colors',)), (merge, ('--only-organize',))):
                with self.subTest(script=script, command=command[0], option=extra[0]):
                    error = self.cli(*prefix, *command, *extra, script=script, expect=2)
                    self.assertIn(extra[0], error['error'])
                    self.assertFalse(list((self.workspace / 'prep-previews-v33').glob('*.json')))
                    self.assertEqual({p.name for p in self.photos.iterdir()}, {blue.name, self.original.name})
                    self.assertFalse(list(output.iterdir()))
        for command in ('preview', 'run', 'slot-preview', 'slot-run'):
            blocked = self.cli(*prefix, command, '--session', sid, '--folder', other, expect=2)
            self.assertIn('--folder', blocked['error'])
        self.assertIn('--color', self.cli(*prefix, 'open', '--root', self.photos, '--color', 'Red', expect=2)['error'])
        exported = self.base / 'draft.json'
        for args, option in ((('export', '--session', sid, '--output', exported, '--slot', 'MAIN'), '--slot'),
                             (('rename', '--root', self.photos, '--order', exported, '--slots', exported), '--slots'),
                             (('package', '--root', self.photos, '--order', exported, '--session', sid), '--session'),
                             (('report-apply', '--preview-id', 'unused', '--color', 'Red'), '--color')):
            self.assertIn(option, self.cli(*prefix, *args, expect=2)['error'])
        self.assertFalse(exported.exists())
        proper = self.cli(*prefix, *suffix)
        task = self.cli(*prefix, 'suffix-run', '--preview-id', proper['preview_id'])
        self.assertEqual(task['status'], 'renamed')
        self.assertEqual({p.name for p in self.photos.iterdir()}, {'Blue 20-x.png', 'Red 20-x.png'})

    def test_draft_commands_check_an_explicit_source_root_before_execution(self):
        other = self.base / 'other product'
        other.mkdir()
        report = self.base / 'products.tsv'
        report.write_text('SKU\tASIN\nME42-Red-M\tB000000091\n', encoding='utf8')
        self.activate_report(report)
        for script in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
            with self.subTest(script=script):
                parent = self.base / Path(script).stem
                root = parent / 'ME42'
                root.mkdir(parents=True)
                output = parent / 'output'
                output.mkdir()
                photo = root / 'Red 20.png'
                photo.write_bytes(self.original.read_bytes())
                state = self.sessions.open_root(root)
                order = parent / 'order.json'
                order.write_text(json.dumps(self.sessions.export(state, confirmed=True)), encoding='utf8')
                workspace = ('--workspace', self.workspace)
                for binding in (('--session', state['session_id']), ('--order', order)):
                    refused = self.cli('run', *workspace, *binding, '--only-organize', '--root', other,
                                       script=script, expect=2)
                    self.assertIn('--root', refused['error'])
                    self.assertTrue(photo.is_file())
                if script in ('workflow_v33.py', 'workflow_v34.py'):
                    args = (*workspace, '--session', state['session_id'], '--output-root', output)
                    self.assertIn('--root', self.cli('slot-run', *args, '--root', other, script=script,
                                                     expect=2)['error'])
                    self.assertFalse(list(output.iterdir()))
                completed = self.cli('run', *workspace, '--session', state['session_id'], '--root', root,
                                     '--only-organize', script=script)
                self.assertEqual(completed['status'], 'organized')
                self.assertEqual((root / 'Red-1.png').read_bytes(), self.original.read_bytes())

    def test_batch_retry_and_undo_refuse_explicit_scope_changes(self):
        blue = self.photos / 'Blue 20.png'
        Image.new('RGB', (2, 3), 'blue').save(blue)
        report = self.base / 'two-colors.tsv'
        report.write_text('SKU\tASIN\nME42-Red-M\tB000000091\nME42-Blue-M\tB000000092\n', encoding='utf8')
        self.activate_report(report)
        state = self.sessions.open_root(self.photos)
        output = self.base / 'output'
        output.mkdir()
        plan = self.pipeline.prepare(state['session_id'], 'package', output_root=output)
        with patch('archive_stage.write_batch', side_effect=OSError('simulated write failure')):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        args = ('--workspace', self.workspace, '--task', failed['task_id'])
        journal = self.workspace / 'tasks' / failed['task_id'] / 'task.json'
        before = journal.read_bytes()
        for cmd in ('retry', 'undo'):
            for script in ('workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
                with self.subTest(cmd=cmd, script=script):
                    refused = self.cli(cmd, *args, '--color', 'Red', script=script, expect=2)
                    self.assertIn('--color', refused['error'])
                    self.assertEqual(journal.read_bytes(), before)
                    self.assertTrue((self.photos / 'Blue-1.png').is_file())
                    self.assertFalse(list(output.rglob('*.zip')))
        retried = self.cli('retry', *args)
        with ZipFile(retried['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {'B000000091.MAIN.png', 'B000000092.MAIN.png'})
        self.cli('undo', *args)
        self.assertTrue(blue.is_file())
        self.assertTrue(self.original.is_file())

    def setUp(self):
        folder = TemporaryDirectory(prefix='image-orderer-route-undo-')
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.workspace = self.base / 'isolated workspace'
        self.photos = self.base / 'ME42 photos'
        self.photos.mkdir()
        self.original = self.photos / 'Red 20.png'
        Image.new('RGB', (3, 2), 'red').save(self.original)
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)

    def cli(self, *args, expect=0, script='workflow_v34.py'):
        program = str(SCRIPTS / script)
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', program, *map(str, args)],
            capture_output=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, expect, process.stdout + process.stderr)
        return json.loads(process.stdout)

    def activate_report(self, source):
        preview = self.cli('report-preview', '--workspace', self.workspace, '--source', source)
        return self.cli('report-apply', '--workspace', self.workspace, '--preview-id', preview['preview_id'])

    def test_current_cli_requires_full_report_confirmation_and_keeps_incremental_import(self):
        full = self.base / 'full report.tsv'
        full.write_text('Seller SKU\tChild ASIN\nME42-Red-S\tSYNTH00001\n', encoding='utf8')
        pointer = self.workspace / 'catalog-current.json'
        args = (f'--workspace={self.workspace}', 'catalog', '--source', full)
        rejected = self.cli(*args, expect=2)
        self.assertIn('report-preview', rejected['error'])
        self.assertIn('report-apply', rejected['error'])
        self.assertFalse(pointer.exists())
        self.assertFalse(list((self.workspace / 'catalogs').glob('*/catalog.json')))

        preview = self.cli('report-preview', '--workspace', self.workspace, '--source', full)
        self.assertFalse(pointer.exists())
        applied = self.cli('report-apply', '--workspace', self.workspace, '--preview-id', preview['preview_id'])
        self.assertEqual(applied['version'], preview['version'])
        before = pointer.read_bytes()

        extra = self.base / 'extra.tsv'
        extra.write_text('Seller SKU\tChild ASIN\nME42-Blue-S\tSYNTH00002\n', encoding='utf8')
        self.cli('catalog', '--workspace', self.workspace, '--source', extra, expect=2)
        self.assertEqual(pointer.read_bytes(), before)
        updated = self.cli('--workspace', self.workspace, 'catalog', '--incremental', '--source', extra)
        catalog = self.sessions.catalog(updated['version'])
        self.assertEqual(catalog['products']['ME42']['colors'], {'Red': ['SYNTH00001'], 'Blue': ['SYNTH00002']})

        legacy_workspace = self.base / 'legacy workspace'
        direct = self.cli('catalog', '--workspace', legacy_workspace, '--source', full, script='workflow.py')
        self.assertEqual(Sessions(legacy_workspace).catalog()['version'], direct['version'])

    def test_legacy_unbound_order_resolves_report_seller_sku_with_temporary_excel(self):
        from openpyxl import Workbook

        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tB000000091\n', encoding='utf8')
        first = self.activate_report(report)
        manifest = self.base / 'legacy.json'
        name = self.original.name
        manifest.write_text(json.dumps({
            'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
            'folder_name': self.photos.name, 'unassigned': [],
            'files': [{'path': name, 'size': self.original.stat().st_size, 'sha256': sha256(self.original)}],
            'groups': [{'id': 'red', 'label': 'Red', 'order': [name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-12-01T00:00:00Z'}],
        }), encoding='utf8')
        workbook = self.base / 'temporary.xlsx'
        book = Workbook()
        book.active.append(('SKU', 'ASIN'))
        book.active.append(('ME42-Red-S', 'B000000092'))
        book.active.append(('ME99-Red-S', 'B000000093'))
        book.save(workbook)
        book.close()
        command = ('package', '--workspace', self.workspace, '--root', self.photos, '--order', manifest)
        for mapping, sku, asin in (((), 'ME42-Red-M', 'B000000091'),
                                   (('--mapping', workbook), 'me42-red-m', 'B000000092')):
            packaged = self.cli(*command, '--sku', sku, *mapping)
            self.assertEqual(packaged['product'], 'ME42')
            with ZipFile(Path(packaged['zip_output']) / packaged['packages'][0]['name']) as archive:
                self.assertEqual(archive.namelist(), [asin + '.MAIN.png'])
                self.assertEqual(archive.read(archive.namelist()[0]), self.original.read_bytes())
        # An external workbook can still contain an explicit product absent from the report.
        unrelated = self.cli(*command, '--sku', 'ME99', '--mapping', workbook)
        self.assertEqual(unrelated['product'], 'ME99')

        conflict = self.base / 'conflict.tsv'
        conflict.write_text('seller-sku\tasin1\nME42-Red-M\tB000000091\nME42-Red-M\tB000000093\n'
                            'ME70-Green-S\tB000000097\n', encoding='utf8')
        self.activate_report(conflict)
        jobs = set((self.workspace / 'tasks').iterdir())
        error = self.cli(*command, '--sku', 'ME42-Red-M', '--mapping', workbook, expect=2)['error']
        self.assertIn('冲突', error)
        self.assertEqual(set((self.workspace / 'tasks').iterdir()), jobs)
        order = json.loads(manifest.read_bytes())
        manifest.write_text(json.dumps({**order, 'catalog_version': first['version']}), encoding='utf8')
        pinned = self.cli(*command, '--sku', 'ME42-Red-M', '--mapping', workbook)
        self.assertEqual(pinned['product'], 'ME42')

    def test_legacy_undo_checks_the_companion_before_moving_or_replaying(self):
        import copy

        order = {
            'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed', 'operation': 'rename-only',
            'folder_name': self.photos.name,
            'files': [{'path': self.original.name, 'size': self.original.stat().st_size, 'sha256': sha256(self.original)}],
            'renames': [{'source': self.original.name, 'target': 'chosen.png'}],
        }
        manifest = self.base / 'legacy.json'
        manifest.write_text(json.dumps(order), encoding='utf8')
        task = self.cli('rename', '--workspace', self.workspace, '--root', self.photos, '--order', manifest)
        journal = Path(task['rename_record'])
        companion = journal.with_name('input-order.json')
        original_bytes = companion.read_bytes()
        receipt = json.loads(journal.read_bytes())
        renamed = self.photos / 'chosen.png'
        approved = renamed.stat().st_ino, sha256(renamed)
        args = ('undo', '--workspace', self.workspace, '--record', journal)

        for has_digest in (True, False):
            if not has_digest:
                receipt.pop('input_order_sha256', None)  # 3.4.0-era journals only bind paths and fingerprints.
                journal.write_text(json.dumps(receipt), encoding='utf8')
            before = journal.read_bytes()
            for change in ('missing', 'source', 'target', 'fingerprint', 'operation', 'folder', 'kind'):
                damaged = copy.deepcopy(order)
                if change == 'missing':
                    companion.unlink(missing_ok=True)
                else:
                    if change == 'source':
                        damaged['renames'][0]['source'] = 'other.png'
                    elif change == 'target':
                        damaged['renames'][0]['target'] = 'different.png'
                    elif change == 'fingerprint':
                        damaged['files'][0]['sha256'] = '0' * 64
                    elif change == 'folder':
                        damaged['folder_name'] = 'another folder'
                    else:
                        damaged[change] = 'draft' if change == 'kind' else 'order-and-rename'
                    companion.write_text(json.dumps(damaged), encoding='utf8')
                with self.subTest(digest=has_digest, change=change):
                    self.assertIn('配套确认清单', self.cli(*args, expect=2)['error'])
                    self.assertEqual((renamed.stat().st_ino, sha256(renamed)), approved)
                    self.assertFalse(self.original.exists())
                    self.assertEqual(journal.read_bytes(), before)
        companion.write_bytes(original_bytes)
        self.assertEqual(self.cli(*args)['status'], 'undone')
        self.assertEqual((self.original.stat().st_ino, sha256(self.original)), approved)
        self.original.rename(self.photos / 'later-work.png')
        self.assertEqual(self.cli(*args)['status'], 'undone')
        self.assertFalse(self.original.exists())

    def test_legacy_failed_preflight_does_not_block_a_fresh_verified_batch(self):
        import rename_files

        for point in ('preflight', 'first-move', 'after-staging'):
            with self.subTest(point=point):
                root = self.base / point
                root.mkdir()
                photos = [root / 'first.png', root / 'second.png']
                for photo in photos:
                    photo.write_bytes(self.original.read_bytes())
                order = {
                    'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                    'operation': 'rename-only', 'folder_name': root.name,
                    'files': [{'path': p.name, 'size': p.stat().st_size, 'sha256': sha256(p)} for p in photos],
                    'renames': [{'source': p.name, 'target': 'chosen-' + p.name} for p in photos],
                }
                job = self.workspace / 'tasks' / ('legacy-' + point)
                held = self.base / ('held-' + point + '.png')
                save, move = rename_files.durable_json, rename_files.move_picture_verified
                def replace(photo):
                    photo.rename(held)
                    photo.write_bytes(held.read_bytes())

                def before_preflight(path, value):
                    save(path, value)
                    if path.name == 'rename-record.json' and value.get('status') == 'prepared' and point == 'preflight':
                        replace(photos[0])

                def before_move(source, target, entry):
                    victim = photos[0] if point == 'first-move' else photos[1]
                    if point != 'preflight' and source == victim and not held.exists():
                        replace(victim)
                    return move(source, target, entry)

                with patch.object(rename_files, 'durable_json', side_effect=before_preflight), patch.object(
                        rename_files, 'move_picture_verified', side_effect=before_move):
                    with self.assertRaises(InputError):
                        rename_files.apply_plan(root, order, job)
                journal = job / 'rename-record.json'
                expected = 'needs-recovery' if point == 'after-staging' else 'rolled-back'
                self.assertEqual(json.loads(journal.read_bytes())['status'], expected)
                if point == 'after-staging':
                    self.assertTrue(photos[0].is_file())  # The independently restorable original is back.
                    with self.assertRaises(InputError):
                        self.sessions.open_root(root)
                    photos[1].rename(self.base / 'foreign.png')
                    held.rename(photos[1])
                    self.assertEqual(rename_files.undo(journal)['status'], 'undone')
                self.assertTrue(self.sessions.open_root(root)['session_id'])

    def test_manifest_rename_targets_require_a_unique_original_identity(self):
        blue = self.photos / 'Blue 20.png'
        Image.new('RGB', (2, 3), 'blue').save(blue)
        for script, scoped, selected in (('workflow.py', False, False), ('workflow_v31.py', False, False),
                                         ('workflow_v32.py', True, False), ('workflow_v33.py', True, False),
                                         ('workflow_v34.py', True, False), ('workflow_v34.py', False, True)):
            state = (Drops(self.sessions).apply(Drops(self.sessions).preview(
                [str(self.original), str(blue)])['preview_id'])['session']
                     if selected else self.sessions.open_root(self.photos))
            if scoped:
                state['scope'] = {'mode': 'colors', 'colors': ['Red']}
            order = self.sessions.export(state, confirmed=True)
            red_row = next(row for row in order['files'] if row['color'] == 'Red')
            blue_row = next(row for row in order['files'] if row['color'] == 'Blue')
            order.update(operation='rename-only', action='organize', rename_targets=[{'id': red_row['id'], 'name': 'changed.png'}])
            path = self.base / 'advanced.json'
            draft = self.sessions.file(state['session_id'])
            original = self.original.read_bytes(), blue.read_bytes(), draft.read_bytes()
            args = ('--workspace', self.workspace, '--order', path, '--only-organize')
            path.write_text(json.dumps(order), encoding='utf8')
            self.assertEqual(Path(self.cli('preview', *args, script=script)['entries'][0]['old']), self.original)
            old_id = blue_row['id']
            for defect in ('duplicate', 'swapped', 'missing'):
                red_row['id'], blue_row['id'] = order['rename_targets'][0]['id'], old_id
                if defect == 'duplicate':
                    blue_row['id'] = red_row['id']
                elif defect == 'swapped':
                    red_row['id'], blue_row['id'] = blue_row['id'], red_row['id']
                else:
                    order['rename_targets'][0]['id'] = 'missing-id'
                path.write_text(json.dumps(order), encoding='utf8')
                with self.subTest(script=script, selected=selected, defect=defect):
                    self.assertIn('标识', self.cli('run', *args, script=script, expect=2)['error'])
                    self.assertEqual((self.original.read_bytes(), blue.read_bytes(), draft.read_bytes()), original)
                    self.assertFalse((self.photos / 'changed.png').exists())

    def test_legacy_json_mapping_resolves_explicit_seller_sku_against_confirmed_sources(self):
        report = self.base / 'products.tsv'
        report.write_text('SKU\tASIN\nME42-Red-M\tB000000091\nME43-Red-M\tB000000092\n', encoding='utf8')
        accepted = self.cli('report-preview', '--workspace', self.workspace, '--source', report)
        self.cli('report-apply', '--workspace', self.workspace, '--preview-id', accepted['preview_id'])
        draft = self.sessions.open_root(self.photos)
        self.sessions.confirm_product(draft['session_id'], 'ME42')
        name = self.original.name
        order = {
            'format': 'glassbox-image-order', 'kind': 'confirmed', 'folder_name': self.photos.name,
            'files': [{'path': name, 'size': self.original.stat().st_size, 'sha256': sha256(self.original)}],
            'groups': [{'id': 'red', 'label': 'Red', 'order': [name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-01-01T00:00:00Z'}],
        }
        manifest, mapping = self.base / 'order.json', self.base / 'mapping.json'
        mapping.write_text(json.dumps({'Red': 'B000000095'}), encoding='utf8')
        args = ('package', '--workspace', self.workspace, '--root', self.photos, '--order', manifest,
                '--mapping', mapping)
        for version, fields in ((1, {'unassigned': []}), (2, {'untouched': [], 'unmarked_policy': 'keep'})):
            with self.subTest(version=version):
                manifest.write_text(json.dumps({**order, 'format_version': version, **fields}), encoding='utf8')
                result = self.cli(*args, '--sku', 'me42-red-m')
                self.assertEqual(result['product'], 'ME42')
                with ZipFile(Path(result['zip_output']) / result['packages'][0]['name']) as archive:
                    self.assertEqual(archive.namelist(), ['B000000095.MAIN.png'])
                    self.assertEqual(archive.read('B000000095.MAIN.png'), self.original.read_bytes())
                failed = self.cli(*args, '--sku', 'me43-red-m', expect=2)
                self.assertIn('入包图片已确认属于其他款号（ME42）', failed['error'])

    def test_output_package_rejects_overrides_before_publishing_the_reviewed_zip(self):
        report = self.base / 'two-colors.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000091\nME42-Blue-S\tB000000092\n',
                          encoding='utf8')
        self.activate_report(report)
        for version in ('31', '32', '33', '34'):
            with self.subTest(version=version):
                script = 'workflow_v' + version + '.py'
                root = self.base / version / 'ME42'
                root.mkdir(parents=True)
                for color in ('Red', 'Blue'):
                    Image.new('RGB', (3, 2), color.lower()).save(root / (color + '.png'))
                output = root.parent / 'output'
                output.mkdir()
                sid = self.cli('--workspace', self.workspace, 'open', '--root', root, script=script)['session_id']
                task = self.cli('run', '--workspace', self.workspace, '--session', sid, '--action', 'images',
                                '--output-root', output, script=script)
                plan = self.cli('output-preview', '--workspace', self.workspace, '--task', task['task_id'], script=script)
                command = ('output-package', '--workspace', self.workspace, '--preview-id', plan['preview_id'])
                overrides = ['--task', 'another-batch', '--output-root', root.parent, '--port', '0']
                if version != '31':
                    overrides += ['--color', 'Red']
                journal = self.workspace / 'tasks' / task['task_id'] / 'task.json'
                before = journal.read_bytes()
                failed = self.cli(*command, *overrides, expect=2, script=script)
                for option in overrides[::2]:
                    self.assertIn(option, failed['error'])
                self.assertEqual(journal.read_bytes(), before)
                self.assertFalse(list(output.rglob('*.zip')))
                packed = self.cli(*command, script=script)
                with ZipFile(packed['zip_files'][0]) as archive:
                    self.assertEqual(set(archive.namelist()), {'B000000091.MAIN.png', 'B000000092.MAIN.png'})

    def test_open_with_explicit_sku_does_not_create_a_different_product_draft(self):
        report = self.base / 'two-products.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tB000000091\nME43-Red-M\tB000000092\n',
                          encoding='utf8')
        self.activate_report(report)
        for version in ('31', '32', '33', '34'):
            with self.subTest(version=version):
                script = 'workflow_v' + version + '.py'
                root = self.base / version / 'ME42'
                root.mkdir(parents=True)
                Image.new('RGB', (3, 2), 'red').save(root / 'Red.png')
                before = set((self.workspace / 'sessions-v3').glob('*.json'))
                args = ('--workspace', self.workspace, 'open', '--root', root)
                error = self.cli(*args, '--sku', 'ME43', expect=2, script=script)['error']
                self.assertIn('--sku', error)
                self.assertEqual(set((self.workspace / 'sessions-v3').glob('*.json')), before)
                opened = self.cli(*args, script=script)
                self.assertEqual(opened['product'], 'ME42')

    def test_workspace_prefix_keeps_current_preview_execution_and_validation(self):
        blue = self.photos / 'Blue 20.png'
        Image.new('RGB', (3, 2), 'blue').save(blue)
        session = self.cli('--workspace', self.workspace, 'open', '--root', self.photos)
        preview = self.cli('--workspace', self.workspace, 'preview', '--session', session['session_id'],
                           '--only-organize', '--color', 'Red')
        self.assertEqual(preview['tool_version'], self.pipeline.version)
        self.assertEqual(preview['handled_colors'], ['Red'])
        rejected = self.cli(f'--workspace={self.workspace}', 'run', '--preview-id', preview['preview_id'],
                            '--all-colors', expect=2)
        self.assertIn('--all-colors', rejected['error'])
        rejected = self.cli('--workspace', self.workspace, 'run', '--preview-id=', '--session', session['session_id'],
                            '--only-organize', expect=2)
        self.assertIn('--session', rejected['error'])
        self.assertTrue(self.original.is_file())
        self.assertTrue(blue.is_file())

        completed = self.cli(f'--workspace={self.workspace}', 'run', '--preview-id', preview['preview_id'])
        self.assertEqual(completed['status'], 'organized')
        self.assertTrue((self.photos / 'Red-1.png').is_file())
        self.assertTrue(blue.is_file())

    def test_v30_undo_requires_an_unambiguous_task_or_the_actual_organize_record(self):
        original = OriginalPipeline(self.sessions)
        second_root = self.base / 'second photos'
        second_root.mkdir()
        second = second_root / 'Blue 20.png'
        Image.new('RGB', (3, 2), 'blue').save(second)
        batches = []
        for folder in (self.photos, second_root):
            draft = self.sessions.open_root(folder)
            plan = original.prepare(draft['session_id'], 'organize')
            batches.append(original.start(plan['preview_id'], background=False))
        first_record, second_record = [Path(batch['record']) for batch in batches]
        renamed = [self.photos / 'Red-1.png', second_root / 'Blue-1.png']
        def snapshot():
            return [(p.stat().st_ino, sha256(p)) for p in (*renamed, first_record, second_record)]

        before = snapshot()
        confirmed_file = first_record.with_name('confirmed-layout.json')
        confirmed_file.write_text(json.dumps({'format':'glassbox-image-order','format_version':3}), encoding='utf8')
        wrong_name = first_record.with_name('copied-record.json')
        wrong_name.write_bytes(first_record.read_bytes())
        elsewhere = self.base / 'other workspace' / 'tasks' / first_record.parent.name / first_record.name
        elsewhere.parent.mkdir(parents=True)
        elsewhere.write_bytes(first_record.read_bytes())
        command = ('--workspace', self.workspace, 'undo')
        for script in ('workflow.py', 'workflow_v34.py'):
            for args, message in [
                (('--record', confirmed_file), '不是受支持的改名记录'),
                (('--record', wrong_name), '不属于当前工作区'),
                (('--record', elsewhere), '不属于当前工作区'),
                (('--task', batches[0]['task_id'], '--record', second_record), '二选一'),
                (('--task=', '--record', first_record), '二选一'),
            ]:
                with self.subTest(script=script, args=args):
                    refused = self.cli(*command, *args, script=script, expect=2)
                    self.assertIn(message, refused['error'])
                    self.assertEqual(snapshot(), before)
        by_record = self.cli(*command, '--record', first_record, script='workflow.py')
        self.assertEqual(by_record['status'], 'undone')
        self.assertTrue(self.original.is_file())
        self.assertEqual((renamed[1].stat().st_ino, sha256(renamed[1])), before[1])
        by_task = self.cli(*command, '--task', batches[1]['task_id'], script='workflow.py')
        self.assertEqual(by_task['status'], 'undone')
        self.assertTrue(second.is_file())

    def test_preparation_tokens_reject_extra_arguments_before_using_either_folder(self):
        other = self.base / 'other'
        other.mkdir()
        other_photo = other / 'Blue.png'
        Image.new('RGB', (3, 2), 'blue').save(other_photo)
        output = self.base / 'delivery'
        output.mkdir()
        prefix = ('--workspace', self.workspace)
        merged = self.cli(*prefix, 'merge-preview', '--folder', self.photos, '--folder', other,
                          '--output-root', output)
        suffix = self.cli(*prefix, 'suffix-preview', '--root', self.photos, '--suffix=-chosen')
        for script in ('workflow_v33.py', 'workflow_v34.py'):
            requests = [
                ('suffix-run', suffix, ('--root', other), '--root'),
                ('suffix-run', suffix, ('--suffix=-',), '--suffix'),
                ('merge-run', merged, ('--folder', other, '--output-root', self.base), '--output-root'),
                ('merge-run', merged, ('--session', 'different'), '--session'),
            ]
            for command, plan, args, message in requests:
                with self.subTest(script=script, args=args):
                    denied = self.cli(*prefix, command, '--preview-id', plan['preview_id'], *args, script=script, expect=2)
                    self.assertIn(message, denied['error'])
                    self.assertTrue(self.original.is_file())
                    self.assertTrue(other_photo.is_file())
                    self.assertEqual(list(output.iterdir()), [])
        wrong = self.cli(*prefix, 'suffix-run', '--preview-id', merged['preview_id'], expect=2)
        self.assertIn('准备操作类型不一致', wrong['error'])
        empty_workspace = self.base / 'unopened workspace'
        self.cli('--workspace', empty_workspace, 'merge-run', '--preview-id', 'absent', '--folder', other, expect=2)
        self.assertFalse(empty_workspace.exists())
        completed = self.cli(*prefix, 'merge-run', '--preview-id', merged['preview_id'], script='workflow_v33.py')
        self.assertTrue(any(output.iterdir()), completed)
        self.cli(*prefix, 'suffix-run', '--preview-id', suffix['preview_id'])
        self.assertTrue((self.photos / 'Red 20-chosen.png').is_file())
        self.assertTrue(other_photo.is_file())

    def test_v32_workspace_prefix_preserves_the_saved_color_scope(self):
        from session_v32 import Sessions as ScopedSessions

        sessions = ScopedSessions(self.workspace)
        for index, prefix in enumerate((('--workspace', self.workspace), (f'--workspace={self.workspace}',))):
            with self.subTest(prefix=prefix):
                photos = self.base / f'ME4{index} legacy photos'
                photos.mkdir()
                red, blue = photos / 'Red 20.png', photos / 'Blue 20.png'
                Image.new('RGB', (3, 2), 'red').save(red)
                Image.new('RGB', (3, 2), 'blue').save(blue)
                red_before = sha256(red), red.stat().st_ino
                blue_before = sha256(blue), blue.stat().st_ino
                state = sessions.open_root(photos)
                sessions.update(state['session_id'], {'revision': state['revision'], 'layout': state['files'],
                                                       'scope': {'mode': 'colors', 'colors': ['Red']}})

                completed = self.cli(*prefix, 'run', '--session', state['session_id'], '--only-organize',
                                     script='workflow_v32.py')
                self.assertEqual(completed['status'], 'organized')
                self.assertEqual(completed['handled_colors'], ['Red'])
                renamed = photos / 'Red-1.png'
                self.assertEqual((sha256(renamed), renamed.stat().st_ino), red_before)
                self.assertEqual((sha256(blue), blue.stat().st_ino), blue_before)
                expected = ['Blue 20.png', 'Red-1.png']
                names = sorted(path.name for path in photos.iterdir())
                if os.name == 'nt' and names != expected:
                    # Windows may briefly list a retiring entry after a verified rename.
                    time.sleep(.15)
                    names = sorted(path.name for path in photos.iterdir())
                self.assertEqual(names, expected)

    def test_workspace_prefix_selects_v31_commands_and_preserves_legacy_entry_points(self):
        opened = self.cli('--workspace', self.workspace, 'open', '--root', self.photos,
                          script='workflow_v31.py')
        self.assertEqual(Path(opened['root']), self.photos)

        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB012345671\n', encoding='utf8')
        self.cli('--workspace', self.workspace, 'catalog', '--source', report, script='workflow_v31.py')
        for script in ('workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(script=script):
                page = self.base / (script + '.html')
                published = self.cli(f'--workspace={self.workspace}', 'page', '--output', page, script=script)
                self.assertEqual(Path(published['page']), page)
                self.assertTrue(page.is_file())
                failed = self.cli('--workspace', self.workspace, 'package', expect=2, script=script)
                self.assertIn('需要 --root 原图目录和 --order 已确认清单', failed['error'])

    def test_v32_confirmed_preview_runs_only_its_frozen_color_scope(self):
        blue = self.photos / 'Blue 20.png'
        Image.new('RGB', (3, 2), 'blue').save(blue)
        untouched = (sha256(blue), blue.stat().st_ino)
        scoped = 'workflow_v32.py'
        state = self.cli('--workspace', self.workspace, 'open', '--root', self.photos, script=scoped)
        self.assertEqual(state['scope']['mode'], 'all')
        approved = self.cli('--workspace', self.workspace, 'preview', '--session', state['session_id'],
                            '--only-organize', '--color', 'Red', script=scoped)
        self.assertEqual(approved['handled_colors'], ['Red'])
        command = (f'--workspace={self.workspace}', 'run', '--preview-id', approved['preview_id'])

        conflict = self.cli(*command, '--session', state['session_id'], '--only-organize', expect=2, script=scoped)
        self.assertIn('--session', conflict['error'])
        self.assertIn('--only-organize', conflict['error'])
        conflict = self.cli(*command, '--all-colors', expect=2, script=scoped)
        self.assertIn('--all-colors', conflict['error'])
        wrong_engine = self.cli(*command, expect=2, script='workflow_v31.py')
        self.assertIn('预览版本', wrong_engine['error'])
        self.assertTrue(self.original.is_file())
        self.assertTrue(blue.is_file())

        completed = self.cli(*command, script=scoped)
        self.assertEqual((completed['status'], completed['task_id']), ('organized', approved['job_id']))
        self.assertEqual(completed['handled_colors'], ['Red'])
        self.assertTrue((self.photos / 'Red-1.png').is_file())
        self.assertEqual((sha256(blue), blue.stat().st_ino), untouched)
        self.assertEqual(self.cli(*command, script=scoped)['task_id'], approved['job_id'])

    def test_v31_confirmed_preview_executes_its_original_batch(self):
        script = 'workflow_v31.py'
        state = self.cli('--workspace', self.workspace, 'open', '--root', self.photos, script=script)
        approved = self.cli('--workspace', self.workspace, 'preview', '--session', state['session_id'],
                            '--only-organize', script=script)
        command = ('--workspace', self.workspace, 'run', '--preview-id', approved['preview_id'])
        conflict = self.cli(*command, '--output-root', self.base, expect=2, script=script)
        self.assertIn('--output-root', conflict['error'])
        self.assertTrue(self.original.is_file())
        completed = self.cli(*command, script=script)
        self.assertEqual((completed['status'], completed['task_id']), ('organized', approved['job_id']))
        self.assertTrue((self.photos / 'Red-1.png').is_file())

    def test_cli_export_leaves_sibling_writing_file_and_can_use_that_extension(self):
        session_id = self.sessions.open_root(self.photos)['session_id']
        target = self.base / 'Draft.json'
        sibling = target.with_suffix('.writing')
        sibling.write_bytes(b'user notes')

        self.cli('--workspace', self.workspace, 'export', '--session', session_id, '--output', target)
        self.assertEqual(sibling.read_bytes(), b'user notes')
        self.assertEqual(json.loads(target.read_text(encoding='utf8'))['task_id'], session_id)

        self.cli('--workspace', self.workspace, 'export', '--session', session_id, '--output', sibling, expect=2)
        self.assertEqual(sibling.read_bytes(), b'user notes')
        chosen = self.base / 'Export.writing'
        for _ in range(2):
            self.cli('--workspace', self.workspace, 'export', '--session', session_id, '--output', chosen)
        self.assertEqual(json.loads(chosen.read_text(encoding='utf8'))['task_id'], session_id)
        self.assertFalse(list(self.base.glob('.json-*.writing')))

    def test_draft_export_rejects_another_session_even_while_publication_is_pending(self):
        sid = self.sessions.open_root(self.photos)['session_id']
        other = self.base / 'ME43 photos'
        other.mkdir()
        Image.new('RGB', (3, 2), 'blue').save(other / 'Blue.png')
        other_sid = self.sessions.open_root(other)['session_id']
        output = self.base / 'exported'
        output.mkdir()
        target = output / 'draft.json'
        command = ('export', '--workspace', self.workspace, '--output', target, '--session')
        self.cli(*command, sid)
        before = target.stat().st_ino, target.read_bytes()
        self.cli(*command, other_sid, expect=2)
        self.assertEqual((target.stat().st_ino, target.read_bytes()), before)
        for published in (False, True):
            self._interrupt_export((*command, sid), after_publish=published)
            protected = {p: (p.stat().st_ino, p.read_bytes()) for p in output.rglob('*') if p.is_file()}
            self.cli(*command, other_sid, expect=2)
            self.assertEqual({p: (p.stat().st_ino, p.read_bytes()) for p in output.rglob('*') if p.is_file()}, protected)
            self.cli(*command, sid)
            self.assertEqual(json.loads(target.read_bytes())['task_id'], sid)
            self.assertEqual(list(output.iterdir()), [target])

    def test_draft_update_preserves_a_changed_or_newly_replaced_output(self):
        from rename_files import export_draft

        sid = self.sessions.open_root(self.photos)['session_id']
        make_draft = self.sessions.export
        for change in ('contents', 'identity'):
            with self.subTest(change=change):
                target = self.base / (change + '.json')
                export_draft(self.sessions, sid, target)
                last = target.read_bytes()
                expected = last if change == 'identity' else b'{"from":"sync"}'
                observed = []

                def sync_during_export(state):
                    if change == 'identity':
                        replacement = self.base / 'incoming.json'
                        replacement.write_bytes(expected)
                        replacement.replace(target)
                    else:
                        target.write_bytes(expected)
                    observed.append(target.stat().st_ino)
                    return make_draft(state)

                with (patch.object(self.sessions, 'export', side_effect=sync_during_export),
                      self.assertRaisesRegex(InputError, '导出目标已变化')):
                    export_draft(self.sessions, sid, target)
                self.assertEqual((target.stat().st_ino, target.read_bytes()), (observed[0], expected))
                self.assertFalse(list(self.base.glob('.previous-export-*')))

    def test_draft_update_preserves_both_versions_when_the_destination_is_reoccupied(self):
        import rename_files

        sid = self.sessions.open_root(self.photos)['session_id']
        target = self.base / 'draft.json'
        rename_files.export_draft(self.sessions, sid, target)
        old = target.stat().st_ino, target.read_bytes()
        publish = rename_files._publish_new

        def sync_before_publication(source, destination, receipt):
            if source.suffix == '.writing':
                self.assertFalse(destination.exists())
                destination.write_bytes(b'{"from":"sync"}')
            return publish(source, destination, receipt)

        with (patch.object(rename_files, '_publish_new', side_effect=sync_before_publication),
              self.assertRaisesRegex(InputError, '先前文件位于') as caught):
            rename_files.export_draft(self.sessions, sid, target)
        self.assertEqual(target.read_bytes(), b'{"from":"sync"}')
        backup, = self.base.glob('.previous-export-*/draft.json')
        self.assertIn(str(backup), str(caught.exception))
        self.assertEqual((backup.stat().st_ino, backup.read_bytes()), old)

    def _interrupt_export(self, command, *, after_publish=False):
        code = """import os, sys
sys.path.insert(0, sys.argv.pop(1))
import rename_files, workflow_v34
from unittest.mock import patch
with patch.object(rename_files, sys.argv.pop(1), side_effect=lambda *args: os._exit(73)):
    raise SystemExit(workflow_v34.main())
"""
        hook = 'remove_file_verified' if after_publish else '_publish_new'
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(SCRIPTS), hook,
                                 *map(str, command)], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr)

    def test_export_retry_recovers_exact_previous_and_published_files_after_exit(self):
        opened = self.sessions.open_root(self.photos)
        sid = opened['session_id']
        for after_publish in (False, True):
            with self.subTest(after_publish=after_publish):
                output = self.base / str(after_publish)
                output.mkdir()
                target = output / 'draft.json'
                command = ('export', '--workspace', self.workspace, '--session', sid, '--output', target)
                self.cli(*command)
                old = target.stat().st_ino, target.read_bytes()
                sibling = output / '.json-user.writing'
                sibling.write_bytes(b'user notes')
                self._interrupt_export(command, after_publish=after_publish)
                backup, = output.glob('.previous-export-*/draft.json')
                self.assertEqual((backup.stat().st_ino, backup.read_bytes()), old)
                self.assertEqual(target.exists(), after_publish)
                state = self.sessions.load(sid)
                self.sessions.update(sid, {'revision': state['revision'], 'layout': state['files']})
                self.cli(*command)
                self.assertEqual(json.loads(target.read_bytes())['revision'], self.sessions.load(sid)['revision'])
                self.assertEqual(set(output.iterdir()), {sibling, target})
                self.assertEqual(sibling.read_bytes(), b'user notes')

    def test_export_retry_preserves_a_different_valid_draft_claiming_the_public_name(self):
        sid = self.sessions.open_root(self.photos)['session_id']
        other_root = self.base / 'other images'
        other_root.mkdir()
        Image.new('RGB', (3, 2), 'blue').save(other_root / 'Blue.png')
        other_sid = self.sessions.open_root(other_root)['session_id']
        output = self.base / 'results'
        output.mkdir()
        target, incoming = output / 'draft.json', self.base / 'incoming.json'
        command = ('export', '--workspace', self.workspace, '--session', sid, '--output', target)
        self.cli(*command)
        old = target.stat().st_ino, target.read_bytes()
        self.cli('export', '--workspace', self.workspace, '--session', other_sid, '--output', incoming)
        occupant = incoming.stat().st_ino, incoming.read_bytes()
        self._interrupt_export(command)
        incoming.rename(target)
        backup, = output.glob('.previous-export-*/draft.json')
        for _ in range(2):
            error = self.cli(*command, expect=2)['error']
            self.assertIn(str(backup), error)
            self.assertEqual((target.stat().st_ino, target.read_bytes()), occupant)
            self.assertEqual((backup.stat().st_ino, backup.read_bytes()), old)
        target.rename(incoming)
        self.cli(*command)
        self.assertEqual(set(output.iterdir()), {target})
        self.assertEqual((incoming.stat().st_ino, incoming.read_bytes()), occupant)
        self.assertEqual(json.loads(target.read_bytes())['task_id'], sid)

    def test_cli_export_refuses_to_replace_originals_in_either_draft(self):
        session = self.sessions.open_root(self.photos)
        other_root = self.base / 'ME43 photos'
        other_root.mkdir()
        other = other_root / 'Blue.png'
        Image.new('RGB', (3, 2), 'blue').save(other)
        self.sessions.open_root(other_root)

        for image in (self.original, other):
            with self.subTest(image=image.name):
                before = image.read_bytes()
                result = self.cli('--workspace', self.workspace, 'export', '--session', session['session_id'],
                                  '--output', image, expect=2)
                self.assertIn('不能覆盖已有图片', result['error'])
                self.assertEqual(image.read_bytes(), before)

    def test_cli_export_cannot_replace_live_draft_or_report_catalog(self):
        session_id = self.sessions.open_root(self.photos)['session_id']
        report = self.base / 'report.tsv'
        report.write_text('Seller SKU\tASIN\nME42-Red-S\tB012345671\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        for state_file in (self.sessions.file(session_id), self.workspace / 'catalog-current.json'):
            with self.subTest(state_file=state_file.name):
                before = state_file.read_bytes()
                failed = self.cli('--workspace', self.workspace, 'export', '--session', session_id,
                                  '--output', state_file, expect=2)
                self.assertIn('不能覆盖工作区内部记录', failed['error'])
                self.assertEqual(state_file.read_bytes(), before)

    def test_cli_export_preserves_reports_and_can_replace_a_previous_draft(self):
        from openpyxl import Workbook

        session_id = self.sessions.open_root(self.photos)['session_id']
        for suffix, delimiter in (('csv', ','), ('tsv', '\t'), ('txt', '\t')):
            report = self.base / ('report.' + suffix)
            report.write_text(f'Seller SKU{delimiter}ASIN\nME42-Red-S{delimiter}B012345671\n', encoding='utf-8')
        workbook = Workbook()
        workbook.active.append(['SKU', 'ASIN'])
        workbook.active.append(['ME42-Red-S', 'B012345671'])
        workbook.save(self.base / 'report.xlsx')
        workbook.close()

        for report in sorted(self.base.glob('report.*')):
            with self.subTest(report=report.name):
                before = report.read_bytes()
                failed = self.cli('--workspace', self.workspace, 'export', '--session', session_id,
                                  '--output', report, expect=2)
                self.assertIn('不能覆盖已有商品报告', failed['error'])
                self.assertEqual(report.read_bytes(), before)

        mapping = self.base / 'mapping.json'
        raw = b'{"Red": ["B012345671"]}'
        mapping.write_bytes(raw)
        failed = self.cli('--workspace', self.workspace, 'export', '--session', session_id,
                          '--output', mapping, expect=2)
        self.assertIn('不能覆盖已有 JSON 文件', failed['error'])
        self.assertEqual(mapping.read_bytes(), raw)

        target = self.base / 'draft.txt'
        for _ in range(2):
            self.cli('--workspace', self.workspace, 'export', '--session', session_id, '--output', target)
        self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['task_id'], session_id)

    def test_legacy_page_defaults_are_isolated_for_each_workspace(self):
        import shutil

        # Keep even a broken default destination away from the real checkout.
        checkout = self.base / 'checkout'
        top = checkout / 'app'
        shutil.copytree(SCRIPTS, top / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        (top / 'assets').mkdir()
        shutil.copyfile(SCRIPTS.parent / 'assets' / 'image-orderer-v2.html', top / 'assets' / 'image-orderer-v2.html')
        program = top / 'scripts' / 'workflow.py'
        workspaces = [None, self.workspace, checkout / 'custom workspace']
        pages = []
        for i, workspace in enumerate(workspaces, 1):
            options = ['--workspace', workspace] if workspace else []
            report = self.base / f'report-{i}.tsv'
            asin = f'SYNTH0000{i}'
            report.write_text(f'seller-sku\tasin1\nME4{i}-Red-S\t{asin}\n', encoding='utf8')
            self.cli('catalog', *options, '--source', report, script=program)
            saved = self.cli('page', *options, script=program)
            path = Path(saved['page'])
            self.assertIn(asin.encode(), path.read_bytes())
            pages.append((workspace, path, path.read_bytes()))
        self.assertEqual(len({p for _, p, _ in pages}), len(pages), [str(p) for _, p, _ in pages])
        for workspace, path, original in pages:
            if workspace:
                self.assertTrue(path.is_relative_to(workspace), path)
            else:
                self.assertEqual(path, checkout / '.local' / 'legacy-page.html')
            self.assertEqual(path.read_bytes(), original)

        shutil.copyfile(DEFAULT_SCRIPTS.parents[1] / '.gitignore', checkout / '.gitignore')
        # Pass empty-valued Git settings explicitly after Windows environment mocks.
        git_env = dict(os.environ)
        subprocess.run(['git', 'init', '-q', str(checkout)], env=git_env, check=True)
        modern = program.with_name('workflow_v34.py')
        draft = self.cli('open', *options, '--root', self.photos, script=modern)
        (workspace / 'notes.md').write_text('synthetic user notes', encoding='utf-8')
        visible = subprocess.check_output(
            ['git', '-C', str(checkout), '-c', 'core.excludesFile=' + os.devnull, 'ls-files',
             '--others', '--exclude-standard', '--', workspace.name],
            env=git_env, text=True, encoding='utf-8')
        self.assertEqual(visible.splitlines(), [workspace.name + '/notes.md'])

        unsafe = checkout / 'unignored' / '本批排图.html'
        result = self.cli('page', *options, '--output', unsafe, script=program, expect=2)
        self.assertIn('.image-orderer.html', result['error'])
        self.assertFalse(unsafe.parent.exists())
        protected = checkout / '本批排图.image-orderer.html'
        self.assertEqual(self.cli('page', *options, '--output', protected, script=program)['page'], str(protected))
        self.assertIn(asin.encode(), protected.read_bytes())
        subprocess.run(['git', '-C', str(checkout), '-c', 'core.excludesFile=' + os.devnull, 'check-ignore',
                        '--quiet', '--', protected.name], env=git_env, check=True)

        unsafe_draft = checkout / 'draft.json'
        draft_args = ('export', *options, '--session', draft['session_id'])
        rejection = self.cli(*draft_args, '--output', unsafe_draft, script=modern, expect=2)
        self.assertIn('.image-orderer-draft.json', rejection['error'])
        self.assertFalse(unsafe_draft.exists())
        protected_draft = checkout / 'review.image-orderer-draft.json'
        self.cli(*draft_args, '--output', protected_draft, script=modern)
        self.assertEqual(json.loads(protected_draft.read_bytes())['task_id'], draft['session_id'])
        subprocess.run(['git', '-C', str(checkout), '-c', 'core.excludesFile=' + os.devnull, 'check-ignore',
                        '--quiet', '--', protected_draft.name], env=git_env, check=True)

        # An occupied default path still goes through the regular export checks.
        path.write_bytes(b'unrelated local HTML')
        failed = self.cli('page', *options, expect=2, script=program)
        self.assertIn('不能覆盖已有文件', failed['error'])
        self.assertEqual(path.read_bytes(), b'unrelated local HTML')
        chosen = self.base / 'chosen.html'
        self.assertEqual(self.cli('page', *options, '--output', chosen, script=program)['page'], str(chosen))
        self.assertIn(asin.encode(), chosen.read_bytes())

    def test_package_cli_keeps_the_first_organize_record_error_and_batch_id(self):
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf8')
        self.activate_report(report)
        output = self.base / 'out'
        output.mkdir()
        invoke = """
import runpy, sys
from pathlib import Path
from unittest.mock import patch
program, *args = sys.argv[1:]
sys.path.insert(0, str(Path(program).parent))
import pipeline_v3
save = pipeline_v3.durable_json
def fail(path, value):
    if path.name == 'organize-record.json':
        raise PermissionError('synthetic first organize receipt failure')
    return save(path, value)
sys.argv = [program, *args]
with patch.object(pipeline_v3, 'durable_json', fail):
    runpy.run_path(program, run_name='__main__')
"""
        original = self.original.stat().st_ino, self.original.read_bytes()
        for script in ('workflow_v31.py', 'workflow_v34.py'):
            with self.subTest(script=script):
                sid = self.cli('open', '--workspace', self.workspace, '--root', self.photos, script=script)['session_id']
                draft = self.sessions.file(sid).read_bytes()
                plan = self.cli('preview', '--workspace', self.workspace, '--session', sid, '--output-root', output,
                                script=script)
                result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', invoke, str(SCRIPTS / script),
                                         'run', '--workspace', str(self.workspace), '--preview-id', plan['preview_id']],
                                        capture_output=True, encoding='utf8', timeout=30)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                task = json.loads(result.stdout)
                self.assertEqual(task.get('error'), 'synthetic first organize receipt failure', task)
                self.assertEqual((task['task_id'], task['status']), (plan['job_id'], 'organize-failed'))
                job = self.pipeline.task_path(task['task_id'])
                self.assertEqual(json.loads((job / 'task.json').read_bytes()), task)
                self.assertFalse((job / 'organize-record.json').exists())
                self.assertEqual(self.sessions.file(sid).read_bytes(), draft)
                self.assertEqual((self.original.stat().st_ino, self.original.read_bytes()), original)
                self.assertFalse(list(output.iterdir()))

    def test_legacy_page_does_not_replace_an_existing_photo(self):
        report = self.base / 'report.tsv'
        report.write_text('Seller SKU\tASIN\nME42-Red-S\tB012345671\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        before = self.original.read_bytes()
        failed = self.cli('--workspace', self.workspace, 'page', '--output', self.original, expect=2)
        self.assertIn('不能覆盖已有图片', failed['error'])
        self.assertEqual(self.original.read_bytes(), before)
        output = self.base / 'legacy-page.html'
        self.assertEqual(self.cli('--workspace', self.workspace, 'page', '--output', output)['status'], 'passed')
        self.assertIn('catalog-data', output.read_text(encoding='utf-8'))

    def test_legacy_page_does_not_replace_a_report_used_by_the_catalog(self):
        original = self.base / 'full.tsv'
        original.write_text('Seller SKU\tASIN\nME42-Red-S\tB012345671\n', encoding='utf-8')
        newer = self.base / 'update.tsv'
        newer.write_text('Seller SKU\tASIN\nME42-Blue-S\tB012345672\n', encoding='utf-8')
        other = self.base / 'not-imported.tsv'
        other.write_text('Seller SKU\tASIN\nME43-Blue-S\tB012345673\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(original)['preview_id'])
        self.cli('--workspace', self.workspace, 'catalog', '--source', newer, '--incremental')

        for report in (original, newer, other):
            with self.subTest(report=report.name):
                before = report.read_bytes()
                failed = self.cli('--workspace', self.workspace, 'page', '--output', report, expect=2)
                self.assertIn('不能覆盖已有商品报告', failed['error'])
                self.assertEqual(report.read_bytes(), before)

        output = self.base / 'legacy-page.txt'
        for _ in range(2):
            self.assertEqual(self.cli('--workspace', self.workspace, 'page', '--output', output)['status'], 'passed')
        self.assertIn('catalog-data', output.read_text(encoding='utf-8'))

    def test_legacy_page_rejects_hard_links_to_original_inputs(self):
        report = self.base / 'report.tsv'
        report.write_text('Seller SKU\tASIN\nME42-Red-S\tB012345671\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])

        for source in (self.original, report):
            with self.subTest(source=source.name):
                output = self.base / (source.stem + '.html')
                output.hardlink_to(source)
                before = source.read_bytes()
                failed = self.cli('--workspace', self.workspace, 'page', '--output', output, expect=2)
                self.assertIn('不能覆盖已有文件', failed['error'])
                self.assertEqual(source.read_bytes(), before)
                self.assertEqual(output.read_bytes(), before)

    def test_report_preview_reads_chinese_excel_csv_without_a_unicode_bom(self):
        source = self.base / '商品报告.csv'
        source.write_bytes('卖家SKU,父ASIN,子ASIN,备注\r\nME42-Red-S,B000000001,B000000002,红色\r\n'.encode('cp936'))
        preview = self.cli('--workspace', self.workspace, 'report-preview', '--source', source)
        self.assertEqual(preview['asin_column'], 2)
        applied = self.cli('--workspace', self.workspace, 'report-apply', '--preview-id', preview['preview_id'])
        catalog = self.sessions.catalog(applied['version'])
        self.assertEqual(catalog['sku_lookup']['ME42-Red-S']['asin'], 'B000000002')

        unrecognized = self.base / '损坏的商品报告.csv'
        unrecognized.write_bytes(b'SKU,ASIN\r\n\xff\x00')
        failed = self.cli('--workspace', self.workspace, 'report-preview', '--source', unrecognized, expect=2)
        self.assertIn('请另存为 CSV UTF-8 或 XLSX', failed['error'])
        self.assertEqual(self.sessions.catalog()['version'], applied['version'])

    def test_report_preview_rejects_workbook_sheets_on_delimited_text(self):
        for suffix, delimiter in (('csv', ','), ('tsv', '\t'), ('txt', '\t')):
            with self.subTest(suffix=suffix):
                source = self.base / ('text-report.' + suffix)
                source.write_text(f'SKU{delimiter}子ASIN\nME42-Red-S{delimiter}B000000001\n', encoding='utf-8')
                failed = self.cli('--workspace', self.workspace, 'report-preview', '--source', source,
                                  '--sheet', 'US', expect=2)
                self.assertIn('文本报告不支持指定工作表', failed['error'])
        self.assertFalse(list((self.workspace / 'report-previews-v31').glob('*.json')))
        preview = self.cli('--workspace', self.workspace, 'report-preview', '--source', source)
        self.assertIsNone(preview['sheet'])

    def test_pending_old_report_requires_a_new_preview_when_size_parsing_changes(self):
        import catalog_data

        reports = Reports(self.sessions)
        first = self.base / 'current-report.tsv'
        first.write_text('SKU\tASIN\nME42-Red-S\tB000000001\n', encoding='utf-8')
        reports.apply(reports.preview(first)['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        active = pointer.read_bytes()

        source = self.base / 'size-variants.tsv'
        source.write_text('SKU\tASIN\nME42-Red-S\tB000000001\nME42-Red-2X\tB000000002\n', encoding='utf-8')
        current_parse = catalog_data.sku_color
        with patch.multiple(catalog_data, CLEANER_SCHEMA=6, sku_color=lambda sku, product:
                            'Red-2X' if sku.endswith('-2X') else current_parse(sku, product)):
            old = reports.preview(source)

        failed = self.cli('--workspace', self.workspace, 'report-apply', '--preview-id', old['preview_id'], expect=2)
        self.assertIn('重新预览', failed['error'])
        self.assertEqual(pointer.read_bytes(), active)
        self.assertFalse((self.workspace / 'catalogs' / old['version']).exists())

        current = self.cli('--workspace', self.workspace, 'report-preview', '--source', source)
        self.cli('--workspace', self.workspace, 'report-apply', '--preview-id', current['preview_id'])
        self.assertEqual(catalog_data.mapping_for(self.sessions.catalog(current['version']), 'ME42'),
                         {'Red': ['B000000001', 'B000000002']})

        with patch.object(catalog_data, 'CLEANER_SCHEMA', 6):
            compatible = reports.preview(first)
        self.cli('--workspace', self.workspace, 'report-apply', '--preview-id', compatible['preview_id'])
        self.assertEqual(self.sessions.catalog()['version'], compatible['version'])

    def test_report_preview_reports_an_oversized_csv_field_as_an_import_error(self):
        source = self.base / '长字段报告.csv'
        source.write_text('SKU,子ASIN,备注\nME42-Red-S,B000000002,' + ('x' * 131_073) + '\n', encoding='utf-8')
        failed = self.cli('--workspace', self.workspace, 'report-preview', '--source', source, expect=2)
        self.assertIn(source.name, failed['error'])
        self.assertIn('超长字段', failed['error'])
        self.assertIsNone(self.sessions.catalog()['version'])

    def test_legacy_order_previews_keep_the_saved_draft_until_execution(self):
        programs = ('workflow.py', 'workflow_v31.py', 'workflow_v32.py')
        for program in programs:
            with self.subTest(program=program):
                root = self.base / Path(program).stem
                root.mkdir()
                red, blue = root / 'Red 20.png', root / 'Blue 20.png'
                Image.new('RGB', (3, 2), 'red').save(red)
                Image.new('RGB', (3, 2), 'blue').save(blue)
                state = self.sessions.open_root(root)
                record = self.sessions.file(state['session_id'])
                original = record.read_bytes(), red.read_bytes(), blue.read_bytes()
                order = self.sessions.export(state, confirmed=True)
                red_row = next(row for row in order['files'] if row['color'] == 'Red')
                red_row['position'] = 2
                manifest = self.base / f'{Path(program).stem}-order.json'

                manifest.write_text(json.dumps({**order, 'operation': 'rename-only', 'rename_targets': [
                    {'id': red_row['id'], 'name': blue.name},
                ]}), encoding='utf-8')
                failed = self.cli('--workspace', self.workspace, 'preview', '--order', manifest, '--only-organize',
                                  script=program, expect=2)
                self.assertIn('目标名被未处理文件占用', failed['error'])
                self.assertEqual((record.read_bytes(), red.read_bytes(), blue.read_bytes()), original)

                manifest.write_text(json.dumps(order), encoding='utf-8')
                approved = self.cli('--workspace', self.workspace, 'preview', '--order', manifest, '--only-organize',
                                    script=program)
                self.assertEqual(approved['revision'], state['revision'])
                self.assertEqual(next(row['position'] for row in approved['before']['files'] if row['id'] == red_row['id']), 2)
                self.assertEqual((record.read_bytes(), red.read_bytes(), blue.read_bytes()), original)
                execute = ('--order', manifest, '--only-organize') if program == 'workflow.py' else ('--preview-id', approved['preview_id'])
                result = self.cli('--workspace', self.workspace, 'run', *execute, script=program)
                self.assertEqual(result['status'], 'organized')
                self.assertEqual((root / 'Red-2.png').read_bytes(), original[1])
                self.assertEqual(json.loads(record.read_text(encoding='utf-8'))['revision'], state['revision'] + 1)

    def test_unscoped_legacy_engines_refuse_a_saved_color_selection(self):
        blue = self.photos / 'Blue 29.png'
        Image.new('RGB', (3, 2), 'blue').save(blue)
        state = self.sessions.open_root(self.photos)
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'], 'layout': state['files'],
                                   'scope': {'mode': 'colors', 'colors': ['Red']}})
        draft = self.sessions.file(sid)
        before = draft.read_bytes(), self.original.read_bytes(), blue.read_bytes()

        for program in ('workflow.py', 'workflow_v31.py'):
            for command in ('preview', 'run'):
                with self.subTest(program=program, command=command):
                    failed = self.cli('--workspace', self.workspace, command, '--session', sid, '--only-organize',
                                      script=program, expect=2)
                    self.assertIn('不支持局部颜色', failed['error'])
                    self.assertEqual((draft.read_bytes(), self.original.read_bytes(), blue.read_bytes()), before)

        self.assertFalse(list(self.pipeline.previews.glob('*.json')))
        self.assertFalse(list(self.pipeline.tasks.glob('*/task.json')))

    def test_interrupted_legacy_confirmed_order_undo_keeps_the_original_draft_bytes(self):
        interrupt = '''
import os
from pathlib import Path
import runpy
import sys

entry = Path(sys.argv[1])
sys.path.insert(0, str(entry.parent))
sys.argv = sys.argv[1:]
import pipeline_v3
move_picture = pipeline_v3.move_picture_verified

def stop_after_staging_picture(path, target, entry):
    result = move_picture(path, target, entry)
    if Path(target).name.startswith('.__glassbox_v3_'):
        os._exit(73)
    return result

pipeline_v3.move_picture_verified = stop_after_staging_picture
runpy.run_path(str(entry), run_name='__main__')
'''
        for program in ('workflow.py', 'workflow_v31.py'):
            with self.subTest(program=program):
                root = self.base / Path(program).stem
                root.mkdir()
                photo = root / 'Red 20.png'
                Image.new('RGB', (3, 2), 'red').save(photo)
                state = self.sessions.open_root(root)
                sid = state['session_id']
                record = self.sessions.file(sid)
                original = record.read_bytes(), photo.read_bytes()
                order = self.sessions.export(state, confirmed=True)
                order['files'][0]['position'] = 2
                manifest = self.base / f'{Path(program).stem}-crash-order.json'
                manifest.write_text(json.dumps(order), encoding='utf-8')
                known_tasks = set(self.pipeline.tasks.glob('*/task.json'))
                exited = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', interrupt, str(SCRIPTS / program),
                                         '--workspace', str(self.workspace), 'run', '--order', str(manifest), '--only-organize'],
                                        capture_output=True, encoding='utf8', timeout=25)
                self.assertEqual(exited.returncode, 73, exited.stdout + exited.stderr)
                self.assertFalse(photo.exists())
                self.assertEqual(record.read_bytes(), original[0])
                task, = set(self.pipeline.tasks.glob('*/task.json')) - known_tasks

                self.cli('--workspace', self.workspace, 'undo', '--task', task.parent.name, script=program)
                self.assertEqual(photo.read_bytes(), original[1])
                self.assertEqual(record.read_bytes(), original[0])
                self.assertEqual(json.loads(task.read_text(encoding='utf-8'))['status'], 'undone')

    def test_legacy_order_preview_does_not_create_an_unspecified_draft(self):
        state = self.sessions.open_root(self.photos)
        saved = self.sessions.file(state['session_id'])
        order = self.sessions.export(state, confirmed=True)
        order['task_id'] = 'f' * 32
        manifest = self.base / 'from-another-workspace.json'
        manifest.write_text(json.dumps(order), encoding='utf-8')

        failed = self.cli('--workspace', self.workspace, 'preview', '--order', manifest, '--only-organize',
                          script='workflow.py', expect=2)
        self.assertIn('请先打开原图目录', failed['error'])
        self.assertEqual(list(self.sessions.session_paths()), [saved])
        before = saved.read_bytes()
        plan = self.cli('--workspace', self.workspace, 'preview', '--order', manifest, '--only-organize',
                        '--session', state['session_id'], script='workflow.py')
        self.assertEqual(plan['session_id'], state['session_id'])
        self.assertEqual(saved.read_bytes(), before)

    def test_new_export_preserves_a_file_created_after_the_destination_check(self):
        target = self.base / 'New export.json'
        with self.assertRaises(FileExistsError):
            with atomic_text_writer(target, prefix='.test-', replacing=False) as stream:
                stream.write('{"synthetic": true}')
                target.write_bytes(b'other process output')
        self.assertEqual(target.read_bytes(), b'other process output')
        self.assertFalse(list(self.base.glob('.test-*.writing')))

    def test_cli_draft_and_legacy_page_preserve_an_existing_delivery_zip(self):
        report = self.base / 'report.tsv'
        report.write_text('Seller SKU\tASIN\nME42-Red-S\tB012345671\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        session_id = self.sessions.open_root(self.photos)['session_id']
        delivery = self.base / 'images-001.ZIP'
        member = 'B012345671.MAIN.png'
        with ZipFile(delivery, 'w') as archive:
            archive.write(self.original, member)
        original = delivery.read_bytes()

        for command in (('export', '--session', session_id), ('page',)):
            with self.subTest(command=command[0]):
                failed = self.cli('--workspace', self.workspace, *command, '--output', delivery, expect=2)
                self.assertIn('不能覆盖已有 ZIP', failed['error'])
                self.assertEqual(delivery.read_bytes(), original)
                with ZipFile(delivery) as archive:
                    self.assertEqual(archive.read(member), self.original.read_bytes())

    def test_corrupt_rename_log_blocks_its_own_scope_but_not_another_product(self):
        first = self.sessions.open_root(self.photos)
        first_plan = self.pipeline.prepare(first['session_id'], 'organize')
        task = self.pipeline.start(first_plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)
        log = Path(task['record'])
        log.write_bytes(b'{ unreadable')

        other = self.base / 'ME43 photos'
        other.mkdir()
        Image.new('RGB', (3, 2), 'blue').save(other / 'Blue 20.png')
        second = self.sessions.open_root(other)
        preview = self.cli('--workspace', self.workspace, 'preview', '--session', second['session_id'],
                           '--only-organize')
        completed = self.cli('--workspace', self.workspace, 'run', '--preview-id', preview['preview_id'])
        self.assertEqual(completed['status'], 'organized', completed)
        self.assertTrue((other / 'Blue-1.png').is_file())

        failed = self.cli('--workspace', self.workspace, 'preview', '--session', first['session_id'],
                          '--only-organize', expect=2)
        self.assertIn(task['task_id'], failed['error'])
        self.assertIn('日志无法核对', failed['error'])

    def test_ordinary_selection_rename_and_undo_preserve_sibling_slots(self):
        Image.new('RGB', (3, 2), 'blue').save(self.photos / 'Blue 20.png')
        full = self.sessions.open_root(self.photos)
        slots = {'Red': 4, 'Blue': 2}
        full = self.sessions.update(full['session_id'], {'revision': full['revision'], 'layout': [
            {**row, 'position': slots[row['color']]} for row in full['files']
        ]})

        drops = Drops(self.sessions)
        selected = drops.apply(drops.preview([str(self.original)])['preview_id'])['session']
        plan = self.pipeline.prepare(selected['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)

        reopened = Drops(Sessions(self.workspace))
        resumed = reopened.apply(reopened.preview([str(self.photos)])['preview_id'], 'resume')['session']
        red = next(row for row in resumed['files'] if row['color'] == 'Red')
        self.assertEqual(resumed['session_id'], full['session_id'])
        self.assertEqual(resumed['revision'], full['revision'] + 1)
        self.assertEqual(Path(red['source_path']), self.photos / 'Red-1.png')
        self.assertEqual({row['color']: row['position'] for row in resumed['files']}, slots)
        self.sessions.verify(resumed)

        self.pipeline.undo(task['task_id'])
        restored = self.sessions.load(full['session_id'])
        self.assertEqual(restored['revision'], resumed['revision'] + 1)
        self.assertEqual({row['color']: row['position'] for row in restored['files']}, slots)
        self.assertIn(str(self.original), [row['source_path'] for row in restored['files']])
        self.sessions.verify(restored)

    def test_shared_draft_keeps_its_slot_when_another_draft_archives_the_original(self):
        Image.new('RGB', (3, 2), 'blue').save(self.photos / 'Blue 20.png')
        saved = self.sessions.open_root(self.photos)
        working = self.sessions.open_root(self.photos)
        working = self.sessions.update(working['session_id'], {'revision': working['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in working['files']
        ]})
        plan = self.pipeline.prepare(working['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)
        rebound = Sessions(self.workspace).load(saved['session_id'])
        red = next(row for row in rebound['files'] if row['color'] == 'Red')
        archive = Path(task['archive_roots'][0])
        self.assertEqual(red['position'], 1)
        self.assertEqual(Path(red['source_path']), archive / self.original.name)
        self.assertIn(str(archive), rebound['archive_roots'])
        self.sessions.verify(rebound)

    def test_shared_draft_does_not_rebind_to_a_byte_identical_replacement(self):
        saved = self.sessions.open_root(self.photos)
        working = self.sessions.open_root(self.photos)
        plan = self.pipeline.prepare(working['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)
        destination = self.photos / 'Red-1.png'
        held_original = self.base / 'held.png'
        destination.rename(held_original)
        destination.write_bytes(held_original.read_bytes())

        retained = Sessions(self.workspace).load(saved['session_id'])
        self.assertEqual(retained['revision'], saved['revision'])
        self.assertEqual(retained['files'][0]['source_path'], str(self.original))
        with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
            self.sessions.verify(retained)

    def test_status_keeps_readable_batches_with_unreadable_recent_entries(self):
        sid = self.sessions.open_root(self.photos)['session_id']
        plan = self.pipeline.prepare(sid, 'organize')
        valid = self.pipeline.start(plan['preview_id'], background=False)
        prep = Preparation(self.sessions, self.pipeline)
        suffix = prep.prepare('suffix', root=self.photos)
        valid_prep = prep.start(suffix['preview_id'], background=False)
        broken = self.pipeline.tasks / ('v3-' + 'f' * 24)
        broken_prep = prep.tasks / ('prep-' + 'f' * 24)
        broken.mkdir()
        broken_prep.mkdir()
        (broken / 'task.json').write_text('{invalid JSON', encoding='utf8')
        (broken_prep / 'task.json').write_text('[]', encoding='utf8')

        view = self.cli('--workspace', self.workspace, 'status')
        self.assertEqual([row['task_id'] for row in view['recent_tasks']], [valid['task_id']])
        self.assertEqual([row['task_id'] for row in view['recent_preparations']], [valid_prep['task_id']])
        warnings = {row['task_id']: row['error'] for row in view['status_warnings']}
        self.assertEqual(warnings.keys(), {broken.name, broken_prep.name})
        self.assertTrue(all('无法读取批次记录' in error for error in warnings.values()))
        (broken / 'plan-v3.json').write_text(json.dumps({'job_id': broken.name, 'session_id': sid}), encoding='utf8')
        unrelated = self.base / 'ME999 photos'
        unrelated.mkdir()
        (unrelated / self.original.name).write_bytes((self.photos / 'Red-1-.png').read_bytes())
        other = self.sessions.open_root(unrelated)
        report = self.base / 'other-products.tsv'
        report.write_text('SKU\tChild ASIN\nME999-Red-S\tB012345678\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])

        scoped = self.cli('--workspace', self.workspace, 'status', '--session', sid)
        self.assertEqual(set(scoped), {'session', 'catalog', 'session_batches', 'recent_tasks'})
        self.assertEqual(scoped['session']['session_id'], sid)
        self.assertEqual(scoped['catalog'], {'version': None})
        self.assertEqual(scoped['session_batches']['visible_job'], valid['task_id'])
        self.assertEqual(scoped['session_batches']['batch_status_warnings'], [broken.name])
        self.assertEqual([task['task_id'] for task in scoped['recent_tasks']], [valid['task_id']])
        self.assertNotIn(other['session_id'], json.dumps(scoped))
        self.assertNotIn('B012345678', json.dumps(scoped))

    def test_retained_status_preserves_healthy_batches_beside_damaged_logs(self):
        state = self.sessions.open_root(self.photos)
        legacy = OriginalPipeline(self.sessions)
        valid = legacy.start(legacy.prepare(state['session_id'], 'organize')['preview_id'], background=False)
        self.assertEqual(valid['status'], 'organized')
        current = self.pipeline.start(self.pipeline.prepare(state['session_id'], 'organize')['preview_id'],
                                      background=False)
        self.assertEqual(current['status'], 'organized')
        # Simulate a torn journal and a valid JSON file copied under the wrong batch.
        empty_id = 'v3-' + 'e' * 24
        other_id = 'v3-' + 'f' * 24
        empty = self.pipeline.task_path(empty_id) / 'task.json'
        mismatch = self.pipeline.task_path(other_id) / 'task.json'
        for path in (empty, mismatch):
            path.parent.mkdir()
        empty.write_bytes(b'')
        mismatch.write_bytes((Path(valid['output']) / 'task.json').read_bytes())
        mismatched_bytes = mismatch.read_bytes()

        for script in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v34.py'):
            with self.subTest(script=script):
                view = self.cli('--workspace', self.workspace, 'status', script=script)
                self.assertEqual({row['task_id'] for row in view['recent_tasks']},
                                 {valid['task_id'], current['task_id']})
                warnings = {row['task_id']: row['error'] for row in view['status_warnings']}
                self.assertEqual(warnings.keys(), {empty_id, other_id})
                self.assertTrue(all('无法读取批次记录' in error for error in warnings.values()))
                self.assertIn('任务日志与本批不符', warnings[other_id])
                self.assertEqual(empty.read_bytes(), b'')
                self.assertEqual(mismatch.read_bytes(), mismatched_bytes)

    def test_prefixed_legacy_command_and_explicit_old_rename_record(self):
        destination = self.photos / 'Red approved.png'
        order = self.base / 'legacy manifest.json'
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                    'folder_name': self.photos.name, 'operation': 'rename-only', 'product': 'ME42',
                    'files': [{'path': self.original.name, 'size': self.original.stat().st_size,
                               'sha256': sha256(self.original)}],
                    'renames': [{'source': self.original.name, 'target': destination.name}]}
        order.write_text(json.dumps(manifest), encoding='utf8')
        for command in ('check', 'rename'):
            rejected = self.cli('--workspace', self.workspace, command, '--root', self.photos, '--order', order,
                                '--sku', 'ME99', expect=2)
            self.assertIn('--sku', rejected['error'])
            self.assertFalse(destination.exists())
        checked = self.cli('--workspace', self.workspace, 'check', '--root', self.photos, '--order', order)
        self.assertEqual(checked['status'], 'passed')
        for script in ('workflow_v34.py', 'workflow.py'):
            with self.subTest(script=script):
                task = self.cli(f'--workspace={self.workspace}', 'rename', '--root', self.photos, '--order', order)
                self.assertEqual(task['status'], 'renamed')
                self.assertTrue(destination.is_file())
                restored = self.cli('--workspace', self.workspace, 'undo', '--record', task['rename_record'], script=script)
                self.assertEqual(restored['status'], 'undone')
                self.assertTrue(self.original.is_file())
                self.assertFalse(destination.exists())

    def test_current_undo_by_record_preserves_archived_locations(self):
        extra = self.photos / 'unassigned.png'
        Image.new('RGB', (3, 2), 'orange').save(extra)
        state = self.sessions.open_root(self.photos)
        plan = self.pipeline.prepare(state['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        archive = Path(task['archive_roots'][0]) / extra.name
        self.assertTrue(archive.is_file())
        restored = self.cli('--workspace', self.workspace, 'undo', '--record', task['record'])
        self.assertEqual(restored['session_id'], state['session_id'])
        self.assertTrue(self.original.is_file())
        self.assertTrue(archive.is_file())
        self.assertFalse(extra.exists())

    def test_ordinary_undo_waits_for_the_later_suffix_in_current_and_old_batches(self):
        for batch_pipeline in (self.pipeline, OldPipeline(self.sessions), OriginalPipeline(self.sessions)):
            with self.subTest(pipeline=batch_pipeline.__class__):
                state = self.sessions.open_root(self.photos)
                plan = batch_pipeline.prepare(state['session_id'], 'organize')
                task = batch_pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(task['status'], 'organized')
                preparation = Preparation(self.sessions, self.pipeline)
                suffix = preparation.prepare('suffix', root=self.photos, suffix='-new')
                renamed = preparation.start(suffix['preview_id'], background=False)
                self.assertEqual(renamed['status'], 'renamed')
                newer = self.photos / 'Red-1-new.png'
                before = self.sessions.load(state['session_id'])
                with self.assertRaisesRegex(InputError, '请先撤销较新'):
                    self.pipeline.undo(task['task_id'])
                self.assertEqual(self.sessions.load(state['session_id']), before)
                self.assertTrue(newer.is_file())
                self.assertFalse((Path(task['output']) / 'name-undo-v31.json').exists())
                preparation.undo(renamed['task_id'])
                self.pipeline.undo(task['task_id'])
                self.assertTrue(self.original.is_file())
                self.assertFalse(newer.exists())

    def test_retained_undo_skips_completed_empty_organize_and_keeps_later_history(self):
        for legacy in (OriginalPipeline(self.sessions), OldPipeline(self.sessions)):
            with self.subTest(engine=legacy.__class__.__module__):
                state = self.sessions.open_root(self.photos)
                sid = state['session_id']
                first = legacy.start(legacy.prepare(sid, 'organize')['preview_id'], background=False)
                second = legacy.start(legacy.prepare(sid, 'organize')['preview_id'], background=False)
                first_id, second_id = first['task_id'], second['task_id']
                self.assertEqual((first['status'], second['status']), ('organized', 'organized'))
                self.assertEqual(self.sessions.load(sid)['history'], [first_id, second_id])
                self.assertEqual(json.loads(Path(second['record']).read_text(encoding='utf-8'))['entries'], [])
                self.assertEqual(self.pipeline.session_batch_links(sid)['undo_job'], first_id)

                if type(legacy) is OriginalPipeline:
                    worker = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import pipeline_v3
from workflow_v34 import main
record = Path(sys.argv[2])
boundary = sys.argv[3]
save = pipeline_v3.durable_json
move_picture = pipeline_v3.move_picture_verified
def interrupt(path, data):
    if boundary == 'saved' and path == record and data.get('status') == 'undone':
        os._exit(73)
    save(path, data)
def interrupt_rename(source, target, entry):
    renamed = move_picture(source, target, entry)
    if boundary == 'staged' and source.name == 'Red-1.png' and Path(target).suffix == '.tmp':
        os._exit(73)
    return renamed
sys.argv = ['workflow_v34', *sys.argv[4:]]
with (patch.object(pipeline_v3, 'durable_json', interrupt),
      patch.object(pipeline_v3, 'move_picture_verified', interrupt_rename)):
    raise SystemExit(main())
"""
                    for boundary in ('staged', 'saved'):
                        run = subprocess.run(
                            [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), first['record'], boundary,
                             '--workspace', str(self.workspace), 'undo', '--task', first_id],
                            capture_output=True, encoding='utf-8', timeout=30,
                        )
                        self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
                        if boundary == 'staged':
                            self.assertEqual(self.pipeline.session_batch_links(sid)['pending_job'], first_id)
                    self.assertEqual(self.pipeline.task(first_id)['status'], 'undone')
                    restored = self.sessions.load(sid)
                else:
                    restored = self.cli('--workspace', self.workspace, 'undo', '--task', first_id)
                self.assertEqual(restored['history'], [second_id])
                self.assertEqual(restored['last_job'], second_id)
                self.assertEqual(restored['files'][0]['source_path'], str(self.original))
                self.assertTrue(self.original.is_file())
                self.assertEqual(self.pipeline.task(second_id)['status'], 'organized')
                self.assertIsNone(self.pipeline.session_batch_links(sid)['undo_job'])
                cleared = self.cli('--workspace', self.workspace, 'undo', '--task', second_id)
                self.assertEqual(cleared['history'], [])
                self.assertIsNone(cleared['last_job'])
                self.assertEqual(cleared['files'][0]['source_path'], str(self.original))
                self.assertTrue(self.original.is_file())

    def test_retained_undo_cannot_move_archives_back_for_a_modern_batch(self):
        extra = self.photos / 'not assigned.png'
        Image.new('RGB', (3, 2), 'blue').save(extra)
        state = self.sessions.open_root(self.photos)
        task = self.cli('--workspace', self.workspace, 'run', '--session', state['session_id'], '--only-organize')
        self.assertEqual(task['status'], 'organized')
        archive, = map(Path, task['archive_roots'])
        archived = archive / extra.name
        saved = self.sessions.file(state['session_id']).read_bytes()
        record = Path(task['record'])
        frozen = record.read_bytes()
        for script in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(old_script=script):
                denied = self.cli('--workspace', self.workspace, 'undo', '--task', task['task_id'], script=script, expect=2)
                self.assertIn('当前图序CLI', denied['error'])
                self.assertEqual(self.sessions.file(state['session_id']).read_bytes(), saved)
                self.assertEqual(record.read_bytes(), frozen)
                self.assertTrue(archived.is_file())
                self.assertFalse(extra.exists())

        self.cli('--workspace', self.workspace, 'undo', '--task', task['task_id'])
        self.assertTrue(self.original.is_file())
        self.assertTrue(archived.is_file())
        self.assertFalse(extra.exists())

    def test_v30_undo_target_collision_leaves_current_draft_editable(self):
        original_hash = sha256(self.original)
        state = self.sessions.open_root(self.photos)
        sid = state['session_id']
        legacy = OriginalPipeline(self.sessions)
        organized = legacy.start(legacy.prepare(sid, 'organize')['preview_id'], background=False)
        self.assertEqual(organized['status'], 'organized')
        job_id = organized['task_id']
        renamed = self.photos / 'Red-1.png'
        self.assertEqual(sha256(renamed), original_hash)
        self.assertFalse(self.original.exists())
        Image.new('RGB', (3, 2), 'darkred').save(self.original)
        occupant_hash = sha256(self.original)
        self.assertNotEqual(occupant_hash, original_hash)
        drops = Drops(self.sessions)
        append = drops.preview([str(self.original)], sid)
        self.assertEqual(drops.apply(append['preview_id'])['added_count'], 1)

        record = Path(organized['record'])
        journal = record.with_name('task.json')
        clean = record.read_bytes(), journal.read_bytes()
        denied = self.cli('--workspace', self.workspace, 'undo', '--task', job_id, expect=2)
        self.assertIn('目标名称已被其他文件占用', denied['error'])
        self.assertEqual((record.read_bytes(), journal.read_bytes()), clean)
        self.assertEqual((sha256(self.original), sha256(renamed)), (occupant_hash, original_hash))
        self.assertIsNone(self.pipeline.session_batch_links(sid)['pending_job'])

        worker = r"""
import os
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from workflow_v34 import main
sys.argv = ['workflow_v34', *sys.argv[2:]]
def exit_before_transition(*args):
    os._exit(73)
with patch('pipeline_v3.transition', exit_before_transition):
    raise SystemExit(main())
"""
        child = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS),
             '--workspace', str(self.workspace), 'undo', '--task', job_id],
            capture_output=True, encoding='utf-8', timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        self.assertEqual(json.loads(journal.read_bytes())['undo_worker_lock'], 'organize')
        status = self.cli('--workspace', self.workspace, 'status', '--session', sid)
        self.assertIsNone(status['session_batches']['pending_job'])
        self.assertEqual((record.read_bytes(), journal.read_bytes()), clean)

        draft = self.sessions.load(sid)
        rows = [{**row, 'position': 4} if row['source_path'] == str(self.original) else row for row in draft['files']]
        edited = self.sessions.update(sid, {'revision': draft['revision'], 'layout': rows, 'display': 'slots'})
        self.assertEqual(edited['files'], rows)
        self.assertEqual(edited['display'], 'slots')
        extra = self.photos / 'Blue.png'
        Image.new('RGB', (3, 2), 'blue').save(extra)
        supplement = drops.preview([str(extra)], sid)
        self.assertEqual(drops.apply(supplement['preview_id'])['added_count'], 1)

    def test_v30_undo_accepts_an_unregistered_neighbor_and_refuses_occupied_names(self):
        state = self.sessions.open_root(self.photos)
        task = self.cli('run', '--workspace', self.workspace, '--session', state['session_id'], '--only-organize',
                        script='workflow.py')
        self.assertEqual(task['status'], 'organized', task)
        neighbor = self.photos / 'Green neighbor.png'
        Image.new('RGB', (4, 3), 'green').save(neighbor)
        neighbor_id, neighbor_bytes = neighbor.stat().st_ino, neighbor.read_bytes()
        self.original.write_bytes(neighbor_bytes)
        args = ('undo', '--workspace', self.workspace, '--task', task['task_id'])
        self.assertTrue(self.cli(*args, expect=2, script='workflow.py')['error'])
        self.assertEqual(self.original.read_bytes(), neighbor_bytes)
        self.original.unlink()
        result = self.cli(*args, script='workflow.py')
        self.assertEqual(result['status'], 'undone')
        restored = self.sessions.load(result['session_id'])
        self.assertEqual([row['source_path'] for row in restored['files']], [str(self.original)])
        self.assertEqual(sha256(self.original), state['files'][0]['sha256'])
        self.assertEqual((neighbor.stat().st_ino, neighbor.read_bytes()), (neighbor_id, neighbor_bytes))

    def test_v30_undo_restores_files_without_replacing_newer_draft_edits(self):
        extra = self.photos / 'Red 99.png'
        Image.new('RGB', (3, 2), 'darkred').save(extra)
        original_hash = sha256(self.original)
        extra_hash = sha256(extra)
        state = self.sessions.open_root(self.photos)
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['source_path'] == str(extra) else row for row in state['files']
        ]})
        legacy = OriginalPipeline(self.sessions)
        organized = legacy.start(legacy.prepare(sid, 'organize')['preview_id'], background=False)
        self.assertEqual(organized['status'], 'organized', organized)
        self.assertEqual(organized['version'], '3.0.0')
        archive, = map(Path, organized['archive_roots'])
        self.assertEqual(sha256(archive / extra.name), extra_hash)
        self.assertFalse(self.original.exists())

        external = self.base / 'Blue (2).png'
        Image.new('RGB', (3, 2), 'blue').save(external)
        drops = Drops(self.sessions)
        appended = drops.apply(drops.preview([str(external)], sid)['preview_id'])['session']
        self.assertEqual(appended['history'], [organized['task_id']])
        edited = self.sessions.update(sid, {'revision': appended['revision'], 'layout': [
            {**row, 'position': 4 if row['color'] == 'Blue' else (5 if row['position'] == 1 else 7)}
            for row in appended['files']
        ], 'display': 'slots', 'active_color': 'Blue'})
        before = self.sessions.load(sid)
        self.assertEqual(edited['revision'], before['revision'])
        self.assertEqual(before['history'], [organized['task_id']])

        restored = self.cli('--workspace', self.workspace, 'undo', '--task', organized['task_id'])
        self.assertEqual(restored['revision'], before['revision'] + 1)
        self.assertEqual(restored['history'], [])
        self.assertIsNone(restored['last_job'])
        self.assertEqual(restored['archive_roots'], [])
        self.assertEqual(sha256(self.original), original_hash)
        self.assertEqual(sha256(extra), extra_hash)
        self.assertFalse((archive / extra.name).exists())
        paths = {str(self.photos / 'Red-1.png'): str(self.original), str(archive / extra.name): str(extra)}
        expected_rows = [{**row, 'source_path': paths.get(row['source_path'], row['source_path'])}
                         for row in before['files']]
        self.assertEqual(restored['files'], expected_rows)
        for field in ('drop_receipts', 'display', 'active_color', 'scope', 'product', 'catalog_version'):
            self.assertEqual(restored[field], before[field], field)
        self.sessions.verify(self.sessions.load(sid))

    def test_v30_full_undo_still_requires_undoing_a_later_archive_move(self):
        blue = self.photos / 'Blue-1.png'
        Image.new('RGB', (3, 2), 'blue').save(blue)
        state = self.sessions.open_root(self.photos)
        sid = state['session_id']
        legacy = OriginalPipeline(self.sessions)
        named = legacy.start(legacy.prepare(sid, 'organize')['preview_id'], background=False)
        draft = self.sessions.load(sid)
        self.sessions.update(sid, {'revision': draft['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in draft['files']
        ]})
        archived = legacy.start(legacy.prepare(sid, 'organize')['preview_id'], background=False)
        self.assertEqual((named['status'], archived['status']), ('organized', 'organized'))
        operation, = json.loads(Path(archived['record']).read_text(encoding='utf-8'))['entries']
        moved = Path(operation['new'])
        self.assertEqual(moved.name, Path(operation['old']).name)
        self.assertTrue(moved.is_file())
        links = self.pipeline.session_batch_links(sid)
        self.assertEqual((links['undo_job'], links['undo_kind']), (archived['task_id'], 'organize'))
        rejected = self.cli('--workspace', self.workspace, 'undo', '--task', named['task_id'], expect=2)
        self.assertIn('请先撤销较新的整理批次', rejected['error'])
        self.assertTrue(moved.is_file())

        self.cli('--workspace', self.workspace, 'undo', '--task', archived['task_id'])
        self.assertFalse(moved.exists())
        self.assertEqual(self.pipeline.session_batch_links(sid)['undo_job'], named['task_id'])
        self.cli('--workspace', self.workspace, 'undo', '--task', named['task_id'])
        self.assertTrue(self.original.is_file())

    def test_ordinary_undo_can_restore_a_name_in_a_later_archive(self):
        other = self.photos / 'Red 99.png'
        Image.new('RGB', (3, 2), 'darkred').save(other)
        state = self.sessions.open_root(self.photos)
        original_id, other_id = [row['id'] for row in state['files']]
        sid = state['session_id']

        def choose(main):
            draft = self.sessions.load(sid)
            rows = [{**row, 'position': 1 if row['id'] == main else None} for row in draft['files']]
            self.sessions.update(sid, {'revision': draft['revision'], 'layout': rows})
            approved = self.pipeline.prepare(sid, 'organize')
            return self.pipeline.start(approved['preview_id'], background=False)

        first = choose(original_id)
        second = choose(other_id)
        self.assertEqual(self.pipeline.session_batch_links(sid)['undo_job'], second['task_id'])
        with self.assertRaisesRegex(InputError, '请先处理较新的命名批次'):
            self.pipeline.undo(first['task_id'])
        self.pipeline.undo(second['task_id'])
        result = self.pipeline.undo(first['task_id'])
        row = next(row for row in result['files'] if row['id'] == original_id)
        restored = Path(row['source_path'])
        self.assertEqual(restored.name, self.original.name)
        self.assertTrue(restored.is_file())
        self.assertNotEqual(restored.parent, self.photos)
        self.assertTrue((self.photos / other.name).is_file())

    def ready_images(self, pipeline):
        output = self.base / 'output'
        output.mkdir()
        report = self.base / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tB000000001\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        sid = self.sessions.open_root(self.photos)['session_id']
        plan = pipeline.prepare(sid, 'images', output_root=output)
        task = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'images-ready')
        return task

    def test_reviewed_pack_worker_lease_is_held_through_cleanup_and_released(self):
        task = self.ready_images(self.pipeline)
        approved = self.pipeline.preview_output(task['task_id'])
        with patch('threading.Thread.start', side_effect=RuntimeError('synthetic thread failure')):
            failed = self.pipeline.pack_output(approved['preview_id'])
        self.assertEqual(failed['status'], 'review-pack-failed')
        self.assertIn('synthetic thread failure', failed['error'])
        self.assertFalse(self.pipeline.reviewed_pack_jobs)

        fresh = self.pipeline.preview_output(task['task_id'])
        cleanup = self.pipeline._resume_zip_cleanup
        seen_active = []

        def observe(*args):
            seen_active.append(fresh['preview_id'] in self.pipeline.reviewed_pack_jobs)
            return cleanup(*args)

        with patch.object(self.pipeline, '_resume_zip_cleanup', side_effect=observe):
            completed = self.pipeline.pack_output(fresh['preview_id'], background=False)
        self.assertEqual(completed['status'], 'packaged')
        self.assertIn(True, seen_active)
        self.assertFalse(self.pipeline.reviewed_pack_jobs)

    def test_legacy_reviewed_pack_holds_a_worker_reservation(self):
        pipeline = OldPipeline(self.sessions)
        task = self.ready_images(pipeline)
        preview = pipeline.preview_output(task['task_id'])['preview_id']
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            accepted = pipeline.pack_output(preview)
        self.assertEqual(accepted['status'], 'running')
        self.assertEqual(pipeline.reviewed_pack_jobs, {preview})
        worker, = workers
        worker.run()
        self.assertEqual(pipeline.task(task['task_id'])['status'], 'packaged')
        self.assertFalse(pipeline.reviewed_pack_jobs)


if __name__ == '__main__':
    unittest.main()
