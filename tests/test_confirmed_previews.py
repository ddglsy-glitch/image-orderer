"""Verify that the CLI runs the exact saved scope in a confirmed preview."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile
import zlib

from openpyxl import Workbook
from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from drops_v34 import Drops
import image_zip
from image_validation import inspect_image
from image_zip import InputError, load_json, sha256
import pipeline_v3
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions
from workflow_v34 import main as workflow_main


class ConfirmedPreviewTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows source-root comparison')
    def test_manifest_root_override_compares_only_local_paths(self):
        from workflow import check_draft_root
        import path_identity
        resolve = Path.resolve
        def local_resolve(path, *args, **kwargs):
            if path.drive.upper() == 'Q:' or 'example.invalid' in path.drive:
                self.fail('unexpected lookup of manifest root')
            return resolve(path, *args, **kwargs)

        drive = path_identity._drive_type
        with (patch.object(Path, 'resolve', local_resolve),
              patch.object(path_identity, '_drive_type', side_effect=lambda p: 4 if p.startswith('Q:') else drive(p))):
            check_draft_root(self.root, self.root)
            for recorded in (r'\\example.invalid\photos', r'Q:\photos'):
                with self.subTest(recorded=recorded), self.assertRaisesRegex(ValueError, '本地'):
                    check_draft_root(self.root, recorded)

    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-confirmed-preview-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        isolation = patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(base / 'locks')})
        isolation.start()
        self.addCleanup(isolation.stop)
        self.workspace, self.root, self.output = base / 'workspace', base / 'ME1', base / 'output'
        self.root.mkdir()
        self.output.mkdir()
        self.red, self.blue = self.root / 'Red.jpg', self.root / 'Blue.jpg'
        Image.new('RGB', (7, 5), 'red').save(self.red)
        Image.new('RGB', (7, 5), 'blue').save(self.blue)
        report = base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nME1-Red-S\tB012345671\nME1-Blue-S\tB012345672\n'
                          'ME2-Red-S\tB012345673\n', encoding='utf8')
        self.command('report-apply', '--preview-id', self.command('report-preview', '--source', report)['preview_id'])
        self.session = self.command('open', '--root', self.root)['session_id']

    def command(self, command, *args, expect=0):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
             command, '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def source_inventory(self):
        return {path.relative_to(self.root).as_posix(): sha256(path)
                for path in self.root.rglob('*') if path.is_file()}

    def changed_red_order(self, sessions, *, action='package'):
        state = sessions.load(self.session)
        order = sessions.export({**state, 'scope': {'mode': 'colors', 'colors': ['Red']}}, confirmed=True)
        next(row for row in order['files'] if row['color'] == 'Red')['position'] = 2
        manifest = self.root.parent / 'changed-red.json'
        manifest.write_text(json.dumps({**order, 'action': action}), encoding='utf8')
        return manifest

    def test_organize_preserves_the_approved_color_and_does_not_make_a_second_plan(self):
        original_blue = self.blue.read_bytes()
        ignored_slot = self.command('run', '--session', self.session, '--action', 'organize',
                                    '--slot', 'MAIN', expect=2)
        self.assertIn('slot-run', ignored_slot['error'])
        approved = self.command('preview', '--session', self.session, '--action', 'organize', '--color', 'Red')

        error = self.command('run', '--preview-id', approved['preview_id'], '--all-colors', expect=2)
        self.assertIn('--all-colors', error['error'])
        self.assertTrue(self.red.is_file())
        self.assertEqual(self.blue.read_bytes(), original_blue)

        executed = self.command('run', '--preview-id', approved['preview_id'])
        self.assertEqual(executed['task_id'], approved['job_id'])
        self.assertEqual(executed['handled_colors'], ['Red'])
        self.assertTrue((self.root / 'Red-1.jpg').is_file())
        self.assertEqual(self.blue.read_bytes(), original_blue)
        self.assertFalse((self.root / 'Blue-1.jpg').exists())
        self.assertEqual(self.command('run', '--preview-id', approved['preview_id'])['task_id'], executed['task_id'])

    def test_slot_preview_exports_only_its_exact_color_and_slot(self):
        red = self.red.read_bytes()
        approved = self.command('slot-preview', '--session', self.session, '--color', 'Red',
                                '--slot', 'MAIN', '--output-root', self.output)
        cross_type = self.command('run', '--preview-id', approved['preview_id'], expect=2)
        self.assertIn('预览操作类型不匹配', cross_type['error'])
        override = self.command('slot-run', '--preview-id', approved['preview_id'], '--slot', 'PT01', expect=2)
        self.assertIn('--slot', override['error'])

        executed = self.command('slot-run', '--preview-id', approved['preview_id'])
        self.assertEqual(executed['task_id'], approved['job_id'])
        with ZipFile(executed['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])
            self.assertEqual(archive.read('B012345671.MAIN.jpg'), red)
        self.assertEqual(self.red.read_bytes(), red)
        self.assertTrue(self.blue.is_file())

    def test_temporary_workbook_rejects_conflicting_asins_for_one_seller_sku(self):
        workbook = Workbook()
        sheet = workbook.active
        for row in [('SKU', 'ASIN'), ('ME1-Red-S', 'B012345676'), ('ME1-Red-S', 'B012345678')]:
            sheet.append(row)
        source = self.root.parent / 'temporary mapping.xlsx'
        workbook.save(source)
        args = ('--session', self.session, '--color', 'Red', '--mapping', source, '--sku', 'ME1',
                '--output-root', self.output)
        before = self.source_inventory()
        for command in ('run', 'slot-run'):
            result = self.command(command, *args, expect=2)
            self.assertIn('SKU 对应多个 ASIN：ME1-Red-S', result['error'])
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual(self.source_inventory(), before)

        sheet['B3'] = 'b012345676'
        sheet.append(('ME1-RED-M', 'B012345678'))
        workbook.save(source)
        workbook.close()
        result = self.command('slot-run', *args)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {'B012345676.MAIN.jpg', 'B012345678.MAIN.jpg'})

    def test_temporary_workbook_validates_only_output_colors_and_checks_shared_asins(self):
        workbook = Workbook()
        sheet = workbook.active
        for row in [('SKU', 'ASIN'), ('ME1-Red-S', 'B012345676'), ('ME1-Blue-S', None)]:
            sheet.append(row)
        source = self.root.parent / 'partial mapping.xlsx'
        workbook.save(source)
        args = ('--session', self.session, '--mapping', source, '--output-root', self.output)
        for command in ('slot-preview', 'preview'):
            with self.subTest(command=command):
                allowed = self.command(command, *args, '--color', 'Red')
                self.assertEqual(allowed['output_count'], 1)
                refused = self.command(command, *args, expect=2)
                self.assertIn('ASIN 为空', refused['error'])
        sheet['B3'] = 'b012345676'
        workbook.save(source)
        workbook.close()
        for command in ('slot-preview', 'preview'):
            with self.subTest(command=command):
                refused = self.command(command, *args, '--color', 'Red', expect=2)
                self.assertIn('同时对应范围外颜色', refused['error'])
        self.assertFalse(list(self.output.iterdir()))

    def test_a_previous_preview_with_the_same_app_version_cannot_publish_an_old_mapping(self):
        workbook = Workbook()
        for row in [('SKU', 'ASIN'), ('ME1-Red-S', 'B012345676'), ('ME1-Red-S', 'B012345678')]:
            workbook.active.append(row)
        source = self.root.parent / 'unsafe previous mapping.xlsx'
        workbook.save(source)
        workbook.close()
        pipeline = Pipeline(Sessions(self.workspace))
        args = {'output_root': self.output, 'mapping_override': {'Red': ['B012345676', 'B012345678']},
                'mapping_path': source}
        ordinary = pipeline.prepare(self.session, scope={'mode': 'colors', 'colors': ['Red']}, **args)
        by_slot = pipeline.exports.prepare(self.session, colors=['Red'], **args)
        before = self.source_inventory()
        for command, plan in [('run', ordinary), ('slot-run', by_slot)]:
            self.assertEqual(plan['tool_version'], pipeline.version)
            plan.pop('output_preview_revision')
            saved = pipeline.previews / (plan['preview_id'] + '.json')
            saved.write_text(json.dumps(plan), encoding='utf8')
            refused = self.command(command, '--preview-id', plan['preview_id'], expect=2)
            self.assertIn('重新预览并核对 ASIN', refused['error'])
            self.assertFalse(pipeline.task_path(plan['job_id']).exists())
        manifest = self.root.parent / 'old slot confirmation.json'
        manifest.write_text(json.dumps(pipeline.exports.manifest(by_slot)), encoding='utf8')
        refused = self.command('slot-run', '--order', manifest, expect=2)
        self.assertIn('旧版确认单使用临时映射', refused['error'])
        self.assertEqual(self.source_inventory(), before)
        self.assertFalse(list(self.output.iterdir()))

    def test_legacy_confirmed_package_decodes_only_selected_images(self):
        self.blue.write_bytes(b'\xff\xd8truncated synthetic jpg')
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest = self.root.parent / 'legacy confirmed images.json'
        mapping = self.root.parent / 'legacy color mapping.json'
        mapping.write_text(json.dumps({'Red': ['B012345671']}), encoding='utf8')
        args = ('--root', self.root, '--mapping', mapping, '--order', manifest)
        for version in (1, 2):
            with self.subTest(version=version):
                group = {'id': 'g1', 'label': 'Red', 'order': ['Red.jpg', 'Blue.jpg'], 'excluded': [],
                         'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}
                data = {'format': 'glassbox-image-order', 'format_version': version, 'kind': 'confirmed',
                        'folder_name': self.root.name, 'files': photos, 'groups': [group],
                        'unassigned': [], 'untouched': [], 'unmarked_policy': 'keep'}
                manifest.write_text(json.dumps(data), encoding='utf8')
                refused = self.command('package', *args, expect=2)
                self.assertIn('Blue.jpg', refused['error'])
                group.update(order=['Red.jpg'], excluded=['Blue.jpg'])
                manifest.write_text(json.dumps(data), encoding='utf8')
                exported = self.command('package', *args)
                with ZipFile(Path(exported['zip_output']) / exported['packages'][0]['name']) as archive:
                    self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])
                    self.assertEqual(archive.read('B012345671.MAIN.jpg'), self.red.read_bytes())
                self.assertEqual(sha256(self.blue), photos[1]['sha256'])

    def test_legacy_packages_reject_asins_claimed_by_an_unselected_color(self):
        manifest = self.root.parent / 'legacy conflicting asins.json'
        mapping = self.root.parent / 'legacy duplicate asin mapping.json'
        mapping.write_text(json.dumps({'Red': ['B012345671'], 'Blue': 'b012345671'}), encoding='utf8')
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        for version in (1, 2):
            with self.subTest(version=version):
                manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': version,
                                   'kind': 'confirmed', 'folder_name': self.root.name, 'files': photos,
                                   'unassigned': [], 'untouched': [], 'unmarked_policy': 'keep', 'groups': [
                                       {'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': [],
                                        'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'},
                                       {'id': 'g2', 'label': 'Blue', 'order': [], 'excluded': ['Blue.jpg'],
                                        'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}]}), encoding='utf8')
                refused = self.command('package', '--root', self.root, '--mapping', mapping, '--order', manifest, expect=2)
                self.assertIn('所选 ASIN 同时对应本次未输出的颜色', refused['error'])
        self.assertFalse(list(self.workspace.glob('tasks/**/*.zip')))

    def test_legacy_package_cannot_override_the_confirmed_product_with_another_sku(self):
        manifest = self.root.parent / 'legacy product-bound confirmation.json'
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 2,
                            'kind': 'confirmed', 'folder_name': self.root.name, 'product': 'ME1',
                            'files': photos, 'untouched': ['Blue.jpg'], 'unmarked_policy': 'keep',
                            'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': [],
                                        'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}]}), encoding='utf8')
        mapping = self.root.parent / 'explicit mapping.json'
        mapping.write_text(json.dumps({'Red': ['B012345673']}), encoding='utf8')
        options = ('--root', self.root, '--order', manifest)
        for override in ((), ('--mapping', mapping)):
            refused = self.command('package', *options, *override, '--sku', 'ME2', expect=2)
            self.assertIn('指定款号与确认清单不同', refused['error'])
        self.assertFalse(list(self.workspace.glob('tasks/**/*.zip')))
        packaged = self.command('package', *options, '--sku', 'ME1-Red-S')
        self.assertEqual(packaged['product'], 'ME1')
        with ZipFile(Path(packaged['zip_output']) / packaged['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])

    def test_legacy_xlsx_cannot_use_another_product_with_case_distinct_spelling(self):
        report = self.root.parent / 'case-distinct products.tsv'
        report.write_text('seller-sku\tasin1\nME1-Red-S\tB012345671\nme1-Red-S\tB012345674\n', encoding='utf8')
        version = self.command('report-apply', '--preview-id', self.command('report-preview', '--source', report)['preview_id'])['version']
        manifest = self.root.parent / 'legacy case-distinct confirmation.json'
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 2,
                            'kind': 'confirmed', 'folder_name': self.root.name, 'product': 'ME1', 'catalog_version': version,
                            'files': photos, 'untouched': ['Blue.jpg'], 'unmarked_policy': 'keep',
                            'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': [],
                                        'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}]}), encoding='utf8')
        path = self.root.parent / 'temporary case-sensitive mapping.xlsx'
        workbook = Workbook()
        workbook.active.append(('SKU', 'ASIN'))
        workbook.active.append(('me1-Red-M', 'B012345674'))
        workbook.save(path)
        args = ('--root', self.root, '--order', manifest, '--mapping', path)
        rejected = self.command('package', *args, expect=2)
        self.assertIn('未找到款号 ME1', rejected['error'])
        self.assertFalse(list(self.workspace.glob('tasks/**/*.zip')))
        workbook.active.append(('ME1-Red-M', 'B012345679'))
        workbook.save(path)
        workbook.close()
        packaged = self.command('package', *args)
        with ZipFile(Path(packaged['zip_output']) / packaged['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B012345679.MAIN.jpg'])

    def test_v5_manifest_cannot_omit_or_substitute_its_declared_sources(self):
        pipeline = Pipeline(Sessions(self.workspace))
        plan = pipeline.exports.prepare(self.session, output_root=self.output)
        manifest = pipeline.exports.manifest(plan)
        self.assertEqual(len(manifest['files']), 2)
        variants = [
            {'source_root': str(self.root.with_name('Other folder'))}, {'product': 'ME2'}, {'catalog_version': None},
            {'files': manifest['files'][:1]},
            {'files': [{**manifest['files'][0], 'file_id': [0, 0]}, manifest['files'][1]]},
        ]
        path = self.root.parent / 'tampered slot confirmation.json'
        for variant in variants:
            with self.subTest(keys=variant.keys()):
                path.write_text(json.dumps({**manifest, **variant}), encoding='utf8')
                refused = self.command('slot-run', '--order', path, expect=2)
                self.assertIn('确认单与本机预览记录不一致', refused['error'])
        self.assertFalse(list(self.output.iterdir()))
        path.write_text(json.dumps(manifest), encoding='utf8')
        packaged = self.command('slot-run', '--order', path)
        with ZipFile(packaged['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {'B012345671.MAIN.jpg', 'B012345672.MAIN.jpg'})

    def test_stale_v5_confirmation_does_not_save_a_preview_of_changed_slots(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        plan = pipeline.exports.prepare(self.session, colors=['Red'], slots=['MAIN', 'PT01'],
                                        output_root=self.output)
        manifest = self.root.parent / 'red-slot-confirmation.json'
        manifest.write_text(json.dumps(pipeline.exports.manifest(plan)), encoding='utf8')
        state = sessions.load(self.session)
        layout = [{'id': row['id'], 'color': row['color'],
                   'position': 2 if row['color'] == 'Red' else row['position']} for row in state['files']]
        sessions.update(self.session, {'layout': layout, 'revision': state['revision']})
        original = self.source_inventory()
        previews = {path.name: path.read_bytes() for path in pipeline.previews.glob('*.json')}

        refused = self.command('slot-run', '--order', manifest, expect=2)
        self.assertIn('确认清单与当前所选图片不一致', refused['error'])
        self.assertEqual({path.name: path.read_bytes() for path in pipeline.previews.glob('*.json')}, previews)
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual(self.source_inventory(), original)

        new = self.command('slot-preview', '--session', self.session, '--color', 'Red',
                           '--slot', 'MAIN', '--slot', 'PT01', '--output-root', self.output)
        executed = self.command('slot-run', '--preview-id', new['preview_id'])
        with ZipFile(executed['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.PT01.jpg'])
            self.assertEqual(archive.read(archive.namelist()[0]), self.red.read_bytes())
        self.assertEqual(self.source_inventory(), original)

    def test_legacy_commands_use_the_active_catalog_after_workspace_relocation(self):
        old = self.workspace
        pointer = load_json(old / 'catalog-current.json')
        new = old.with_name('relocated workspace')
        old.rename(new)
        self.workspace = new
        self.assertFalse(Path(pointer['catalog']).exists())
        page = self.command('page', '--output', new / 'legacy page.html')
        self.assertEqual(page['catalog_version'], pointer['version'])
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest = self.root.parent / 'legacy package with active report.json'
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 1,
                           'kind': 'confirmed', 'folder_name': self.root.name, 'product': 'ME1',
                           'files': photos, 'unassigned': [],
                           'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': ['Blue.jpg'],
                                       'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}]}), encoding='utf8')
        package = self.command('package', '--root', self.root, '--order', manifest)
        with ZipFile(Path(package['zip_output']) / package['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])

        report = new.parent / 'incremental after relocation.tsv'
        report.write_text('seller-sku\tasin1\nME1-Red-S\tB012345674\n', encoding='utf8')
        update = self.command('catalog', '--incremental', '--source', report)
        active = Sessions(new).catalog()
        self.assertEqual(active['version'], update['version'])
        self.assertEqual(active['products']['ME1']['colors']['Blue'], ['B012345672'])
        self.assertEqual(active['products']['ME1']['colors']['Red'], ['B012345674'])

    def test_legacy_zip_uses_the_hash_of_the_mapping_it_actually_parsed(self):
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        order = self.root.parent / 'legacy bound inputs.json'
        order.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 1,
                        'kind': 'confirmed', 'folder_name': self.root.name, 'files': photos, 'unassigned': [],
                        'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': ['Blue.jpg'],
                                    'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}]}), encoding='utf8')
        mapping = self.root.parent / 'changing mapping.json'
        mapping.write_text(json.dumps({'Red': ['B012345671']}), encoding='utf8')
        args = ['package', '--root', str(self.root), '--order', str(order), '--mapping', str(mapping)]
        argv = ['workflow_v34', '--workspace', str(self.workspace), *args]
        new_mapping = json.dumps({'Red': ['B012345678']})
        make_plan = image_zip.make_plan

        def replace_after_parsing(*values, **kwargs):
            mapping.write_text(new_mapping, encoding='utf8')
            return make_plan(*values, **kwargs)

        output = StringIO()
        with (patch.object(sys, 'argv', argv), patch.object(image_zip, 'make_plan', side_effect=replace_after_parsing),
              redirect_stdout(output)):
            self.assertEqual(workflow_main(), 2)
        self.assertIn('打包输入文件发生变化', json.loads(output.getvalue())['error'])
        self.assertFalse(list(self.workspace.glob('tasks/**/*.zip')))

        result = self.command(*args)
        path = Path(result['zip_output'])
        report = load_json(path / 'report.json')
        self.assertEqual(report['input_sha256'], {'order': sha256(order), 'mapping': sha256(mapping), 'slots': None})
        with ZipFile(path / report['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B012345678.MAIN.jpg'])

    def test_legacy_rename_map_exports_text_and_undo_uses_exact_record(self):
        import csv
        import rename_files

        old_name, new_name = '=1+1.jpg', '+2.jpg'
        original = self.red.rename(self.root / old_name)
        photos = [{'path': p.name, 'size': p.stat().st_size, 'sha256': sha256(p)} for p in (original, self.blue)]
        manifest = self.root.parent / 'literal-names.json'
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                            'operation': 'rename-only', 'folder_name': self.root.name, 'files': photos,
                            'renames': [{'source': old_name, 'target': new_name}]}), encoding='utf8')
        result = self.command('rename', '--root', self.root, '--order', manifest)
        record = Path(result['rename_record'])
        entries = load_json(record)['entries']
        self.assertEqual([(row['old'], row['new']) for row in entries], [(old_name, new_name)])
        csv_path = record.with_name('rename-map.csv')
        expected = csv_path.read_bytes()
        with csv_path.open(encoding='utf-8-sig', newline='') as stream:
            row, = csv.DictReader(stream)
        self.assertEqual((row['old'], row['new']), ("'" + old_name, "'" + new_name))
        previous = expected.replace(("'" + old_name).encode(), old_name.encode()).replace(("'" + new_name).encode(), new_name.encode())
        for contents in (previous, previous[:-10]):
            csv_path.write_bytes(contents)
            rename_files._write_rename_map(csv_path, entries)
            self.assertEqual(csv_path.read_bytes(), expected)
        csv_path.write_bytes(b'unrelated document')
        with self.assertRaisesRegex(ValueError, '不符'):
            rename_files._write_rename_map(csv_path, entries)
        self.assertEqual(csv_path.read_bytes(), b'unrelated document')
        csv_path.write_bytes(expected)
        self.command('undo', '--record', record)
        self.assertEqual(sha256(original), photos[0]['sha256'])

    def test_legacy_status_recovers_the_applied_rename_and_package_handoff_after_exit(self):
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest = self.root.parent / 'legacy interrupted rename.json'
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 2, 'product': 'ME1',
                            'kind': 'confirmed', 'operation': 'order-and-rename', 'folder_name': self.root.name,
                            'files': photos, 'untouched': ['Blue.jpg'], 'unmarked_policy': 'keep',
                            'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': [],
                                        'slots': {'Red.jpg': 'MAIN'}, 'confirmed': True,
                                        'confirmed_at': '2026-11-01T00:00:00Z'}],
                            'renames': [{'source': 'Red.jpg', 'target': 'Red-1.jpg'}]}), encoding='utf8')
        code = '''
import os
import sys
sys.path.insert(0, sys.argv[1])
import rename_files
from workflow_v34 import main
from unittest.mock import patch
write = rename_files.durable_json
def interrupt(path, data):
    write(path, data)
    if path.name == 'rename-record.json' and data.get('status') == 'applied':
        os._exit(73)
with patch.object(rename_files, 'durable_json', interrupt):
    sys.argv = ['workflow_v34', '--workspace', sys.argv[2], 'rename', '--root', sys.argv[3], '--order', sys.argv[4]]
    raise SystemExit(main())
'''
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(SCRIPTS),
                                str(self.workspace), str(self.root), str(manifest)],
                               capture_output=True, encoding='utf8', timeout=30)
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        path, = (self.workspace / 'tasks').glob('*/rename-record.json')
        order, task = path.with_name('order-after-rename.json'), path.with_name('task.json')
        self.assertEqual(load_json(task)['status'], 'prepared')
        self.assertFalse(order.exists())
        renamed = self.root / 'Red-1.jpg'
        identity = renamed.stat().st_ino, sha256(renamed)
        result = self.command('status')['recent_tasks'][0]
        self.assertEqual((result['status'], result['order']), ('renamed', str(order)))
        self.assertEqual(load_json(task), result)
        self.assertEqual(load_json(order)['groups'][0]['order'], ['Red-1.jpg'])
        self.assertEqual((renamed.stat().st_ino, sha256(renamed)), identity)
        csv = path.with_name('rename-map.csv')
        complete_csv = csv.read_bytes()
        csv.write_bytes(complete_csv.splitlines(keepends=True)[0])
        self.assertEqual(self.command('status')['recent_tasks'][0]['status'], 'renamed')
        self.assertEqual(csv.read_bytes(), complete_csv)
        self.assertEqual((renamed.stat().st_ino, sha256(renamed)), identity)
        exported = self.command('package', '--root', self.root, '--order', order)
        with ZipFile(Path(exported['zip_output']) / exported['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])
            self.assertEqual(archive.read(archive.namelist()[0]), renamed.read_bytes())

    def test_legacy_undo_finishes_metadata_after_a_hard_exit_without_moving_files_again(self):
        original = self.source_inventory()
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest = self.root.parent / 'legacy rename.json'
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 2,
                           'kind': 'confirmed', 'operation': 'rename-only', 'folder_name': self.root.name,
                           'files': photos, 'renames': [{'source': 'Red.jpg', 'target': 'Red-custom.jpg'}]}),
                            encoding='utf8')
        renamed = self.command('rename', '--root', self.root, '--order', manifest)
        path = Path(renamed['rename_record'])
        self.assertFalse(self.red.exists())
        code = '''
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import rename_files
from workflow_v34 import main
from unittest.mock import patch
path = Path(sys.argv[3])
write = rename_files.durable_json
def interrupt(destination, data):
    write(destination, data)
    if destination == path and data.get('status') == 'undone':
        os._exit(73)
with patch.object(rename_files, 'durable_json', interrupt):
    sys.argv = ['workflow_v34', 'undo', '--workspace', sys.argv[2], '--record', str(path)]
    raise SystemExit(main())
'''
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(SCRIPTS),
                                str(self.workspace), str(path)], capture_output=True, encoding='utf8', timeout=30)
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        restored, task_path = path.with_name('order-restored.json'), path.with_name('task.json')
        self.assertEqual(load_json(path)['status'], 'undone')
        self.assertEqual(load_json(task_path)['status'], 'renamed')
        self.assertFalse(restored.exists())
        self.assertEqual(self.source_inventory(), original)

        recorded = path.read_bytes(), self.red.stat().st_ino, self.red.stat().st_mtime_ns
        result = self.command('undo', '--record', path)
        self.assertEqual(result['status'], 'undone')
        self.assertEqual(load_json(task_path)['restored_order'], str(restored))
        self.assertEqual({row['path']: row['sha256'] for row in load_json(restored)['files']}, original)
        metadata = restored.read_bytes(), task_path.read_bytes(), restored.stat().st_mtime_ns, task_path.stat().st_mtime_ns
        self.assertEqual(self.command('undo', '--record', path), result)
        self.assertEqual((path.read_bytes(), self.red.stat().st_ino, self.red.stat().st_mtime_ns), recorded)
        self.assertEqual((restored.read_bytes(), task_path.read_bytes(), restored.stat().st_mtime_ns,
                          task_path.stat().st_mtime_ns), metadata)

    def test_v1_draft_recovers_only_verified_punctuation_prefixes(self):
        for name in ('_-1.jpg', '_-2.jpg'):
            Image.new('RGB', (7, 5)).save(self.root / name)
        sessions = Sessions(self.workspace)
        state = sessions.open_root(self.root)
        sid = state['session_id']
        files = [{'path': p.name, 'size': p.stat().st_size, 'sha256': sha256(p)} for p in self.root.glob('*.jpg')]
        common = {'format': 'glassbox-image-order', 'kind': 'draft', 'folder_name': self.root.name, 'files': files}
        older = {**common, 'format_version': 1, 'tool_version': '1.0.0', 'unassigned': [],
                 'groups': [{'id': 'bad', 'parent': '', 'label': '_', 'order': ['_-1.jpg'], 'excluded': ['_-2.jpg']},
                            {'id': 'good', 'parent': '', 'label': 'Blue', 'order': ['Blue.jpg', 'Red.jpg'], 'excluded': []}],
                 'membership': {'_-1.jpg': 'bad', '_-2.jpg': 'bad', 'Blue.jpg': 'good', 'Red.jpg': 'good'}}
        result = sessions.import_order(sid, older)
        self.assertIn('2 张', result['restore_warning'])
        layout = {f['origin_relative']: (f['color'], f['position']) for f in result['files']}
        self.assertEqual(layout, {'_-1.jpg': (None, None), '_-2.jpg': (None, None),
                                  'Blue.jpg': ('Blue', 1), 'Red.jpg': ('Blue', 2)})
        for altered in (dict(older, kind='confirmed'), dict(older, tool_version='other'),
                        dict(older, groups=[dict(older['groups'][0], parent='other'), older['groups'][1]])):
            before = sessions.file(sid).read_bytes()
            with self.assertRaises(InputError):
                sessions.import_order(sid, altered)
            self.assertEqual(sessions.file(sid).read_bytes(), before)

    def test_v2_draft_recovers_only_corroborated_sequence_overflow(self):
        sessions = Sessions(self.workspace)
        state = sessions.open_root(self.root)
        sid = state['session_id']
        files = [{'path': p.name, 'size': p.stat().st_size, 'sha256': sha256(p)} for p in self.root.glob('*.jpg')]
        common = {'format': 'glassbox-image-order', 'kind': 'draft', 'folder_name': self.root.name, 'files': files}
        group = {'id': 'blue', 'label': 'Blue', 'order': ['Blue.jpg', 'Red.jpg'],
                 'slots': {'Blue.jpg': 'PT02', 'Red.jpg': 'PT100'}}
        mark = {'color': 'Blue', 'position': 101, 'method': 'sequence'}
        draft = {**common, 'format_version': 2, 'tool_version': '2.0.0', 'groups': [group],
                 'ui': {'marks': [['Red.jpg', mark]]}}
        result = sessions.import_order(sid, draft)
        by_name = {f['origin_relative']: (f['color'], f['position']) for f in result['files']}
        self.assertEqual((by_name['Blue.jpg'], by_name['Red.jpg']), (('Blue', 3), ('Blue', None)))
        self.assertIn('1 张图片超出九格', result['restore_warning'])
        for altered in (dict(draft, kind='confirmed'), dict(draft, ui={}),
                        *(dict(draft, ui={'marks': [['Red.jpg', altered_mark]]}) for altered_mark in
                          (dict(mark, color='Red'), dict(mark, method='fixed'), dict(mark, position=102))),
                        dict(draft, ui={'marks': [['Red.jpg', mark], ['Red.jpg', mark]]}),
                        dict(draft, groups=[dict(group, slots={**group['slots'], 'Red.jpg': 'PT0100'})])):
            before = sessions.file(sid).read_bytes()
            with self.assertRaises(InputError):
                sessions.import_order(sid, altered)
            self.assertEqual(sessions.file(sid).read_bytes(), before)

    def test_v1_draft_restores_waiting_excluded_and_unassigned_colors(self):
        for name in ('Green.jpg', 'White.jpg'):
            Image.new('RGB', (7, 5)).save(self.root / name)
        sessions = Sessions(self.workspace)
        current = sessions.open_root(self.root)
        sid = current['session_id']
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in self.root.glob('*.jpg')]
        manifest = {'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'draft',
                    'folder_name': self.root.name, 'files': photos,
                    'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': ['Green.jpg']}],
                    'unassigned': ['White.jpg'],
                    'membership': {'Red.jpg': 'g1', 'Blue.jpg': 'g1', 'Green.jpg': 'g1', 'White.jpg': None}}
        current = sessions.import_order(sid, manifest)
        layout = {Path(row['source_path']).name: (row['color'], row['position']) for row in current['files']}
        self.assertEqual(layout, {'Red.jpg': ('Red', 1), 'Blue.jpg': ('Red', None),
                                  'Green.jpg': ('Red', None), 'White.jpg': (None, None)})

        before = sessions.file(sid).read_bytes()
        manifest['membership']['Green.jpg'] = None
        with self.assertRaisesRegex(InputError, '图片分组冲突'):
            sessions.import_order(sid, manifest)
        self.assertEqual(sessions.file(sid).read_bytes(), before)

    def test_v2_restore_preserves_an_assigned_archive_photo_outside_the_manifest(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        sessions.update(self.session, {'revision': state['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Blue' else row for row in state['files']]})
        self.command('run', '--session', self.session, '--only-organize')
        organized = sessions.load(self.session)
        blue = next(row for row in organized['files'] if row['color'] == 'Blue')
        self.assertFalse(Path(blue['source_path']).is_relative_to(self.root))
        red = next(row for row in organized['files'] if row['color'] == 'Red')
        edited = sessions.update(self.session, {'revision': organized['revision'], 'layout': [
            {**row, 'position': 3} if row['id'] == blue['id'] else row for row in organized['files']]})
        name = Path(red['source_path']).name
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'draft',
                    'folder_name': self.root.name, 'files': [{'path': name, 'size': red['size'], 'sha256': red['sha256']}],
                    'groups': [{'label': 'Red', 'order': [name], 'slots': {name: 'PT01'}}]}
        restored = sessions.restore_order(self.session, manifest, edited['revision'])
        self.assertEqual({row['color']: row['position'] for row in restored['files']}, {'Red': 2, 'Blue': 3})
        result = self.command('slot-run', '--session', self.session, '--color', 'Blue', '--slot', 'PT02',
                              '--output-root', self.output)
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345672.PT02.jpg'])
            self.assertEqual(package.read(package.namelist()[0]), Path(blue['source_path']).read_bytes())

    def test_legacy_manifest_defaults_to_insert_without_changing_ordinary_save_or_explicit_swap(self):
        from session_v3 import Sessions as V30

        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        old = V30(self.workspace).export(state)
        self.assertNotIn('drag_behavior', old['ui'])
        state = sessions.update(self.session, {'revision': state['revision'], 'layout': state['files'],
                                               'drag_behavior': 'swap'})
        state = sessions.update(self.session, {'revision': state['revision'], 'layout': state['files']})
        self.assertEqual(state['drag_behavior'], 'swap')
        restored = sessions.restore_order(self.session, old, state['revision'])
        self.assertEqual(sessions.load(self.session)['drag_behavior'], 'insert')
        old['ui']['drag_behavior'] = 'swap'
        explicit = sessions.restore_order(self.session, old, restored['revision'])
        self.assertEqual(explicit['drag_behavior'], 'swap')

    def test_v2_draft_restores_custom_palette_and_active_color(self):
        sessions = Sessions(self.workspace)
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                  for path in (self.red, self.blue)]
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'draft',
                    'folder_name': self.root.name, 'files': photos,
                    'groups': [{'id': 'g1', 'label': 'Red', 'order': ['Red.jpg'], 'slots': {'Red.jpg': 'MAIN'}}],
                    'untouched': ['Blue.jpg'], 'ui': {'extra': ['Custard'], 'active': 'Custard', 'display': 'slots'}}
        restored = sessions.import_order(self.session, manifest)
        self.assertEqual(restored['extra_colors'], ['Custard'])
        self.assertEqual(restored['active_color'], 'Custard')
        self.assertEqual(restored['display'], 'slots')
        self.assertEqual(sessions.load(self.session)['active_color'], 'Custard')

    def test_v3_and_v4_confirmations_reject_a_same_byte_replacement_with_a_new_identity(self):
        sessions = Sessions(self.workspace)
        original = sessions.load(self.session)
        manifests = []
        for state in (original, {**original, 'scope': {'mode': 'colors', 'colors': ['Red']}}):
            data = sessions.export(state, confirmed=True)
            path = self.root.parent / f'identity-v{data["format_version"]}.json'
            path.write_text(json.dumps(data), encoding='utf8')
            manifests.append(path)
        sessions.file(self.session).unlink()
        preserved = self.red.rename(self.root.parent / 'original Red.jpg')
        self.red.write_bytes(preserved.read_bytes())
        self.assertNotEqual(preserved.stat().st_ino, self.red.stat().st_ino)
        replacement = self.command('open', '--root', self.root)['session_id']
        self.command('confirm-product', '--session', replacement, '--sku', 'ME1')
        before = self.source_inventory()
        for path in manifests:
            refused = self.command('run', '--order', path, '--session', replacement, '--output-root', self.output, expect=2)
            self.assertIn('原图身份已变化', refused['error'])
        self.assertEqual(self.source_inventory(), before)
        self.assertEqual(preserved.read_bytes(), self.red.read_bytes())
        self.assertFalse(list(self.output.iterdir()))

    def test_old_draft_cannot_publish_png_bytes_under_a_jpeg_extension(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        Image.new('RGB', (7, 5)).save(self.red, format='PNG')
        info = inspect_image(self.red)
        self.assertEqual(info['image_format'], 'PNG')
        self.assertFalse(info['supported'])
        row = next(row for row in state['files'] if Path(row['source_path']) == self.red)
        row.update(sha256=sha256(self.red), size=self.red.stat().st_size)
        self.assertTrue(row['supported'])  # A draft created before suffix checks.
        sessions.persist(state)
        before = self.source_inventory()
        for command in ('preview', 'slot-preview'):
            result = self.command(command, '--session', self.session, '--color', 'Red',
                                  '--output-root', self.output, expect=2)
            self.assertIn('扩展名与实际 PNG 图片格式不一致', result['error'])
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual(self.source_inventory(), before)

    def test_folder_with_mpo_can_open_and_export_its_regular_jpegs(self):
        multiple = self.root / 'Red-2.jpg'
        Image.new('RGB', (7, 5), 'red').save(multiple, format='MPO', save_all=True,
                                             append_images=[Image.new('RGB', (7, 5), 'blue')])
        before = self.source_inventory()
        opened = self.command('open', '--root', self.root)
        by_name = {Path(row['source_path']).name: row for row in opened['files']}
        rejected = by_name[multiple.name]
        self.assertFalse(rejected['supported'])
        self.assertIsNone(rejected['position'])
        self.assertIn('MPO', rejected['preview_error'])
        self.assertTrue(by_name[self.red.name]['supported'])
        self.assertEqual(by_name[self.red.name]['position'], 1)

        output = self.command('slot-run', '--session', opened['session_id'], '--color', 'Red',
                              '--slot', 'MAIN', '--output-root', self.output)
        with ZipFile(output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])
            self.assertEqual(archive.read(archive.namelist()[0]), self.red.read_bytes())
        self.assertEqual(self.source_inventory(), before)

    def test_animated_png_requires_decodable_later_frames(self):
        root = self.root.parent / 'APNG' / 'ME1'
        root.mkdir(parents=True)
        good, broken = root / 'Red-1.png', root / 'Red-2.png'
        first, second = Image.new('RGB', (7, 5), 'red'), Image.new('RGB', (7, 5), 'blue')
        first.save(good, format='PNG', save_all=True, append_images=[second], duration=100, loop=0)
        data = bytearray(good.read_bytes())
        # Damage only the second frame's compressed pixels, leaving the chunk CRC valid.
        start = data.index(b'fdAT')
        length = int.from_bytes(data[start - 4:start], 'big')
        end = start + 4 + length
        data[start + 8:end] = bytes(length - 4)
        data[end:end + 4] = zlib.crc32(data[start:end]).to_bytes(4, 'big')
        broken.write_bytes(data)

        self.assertTrue(inspect_image(good)['supported'])
        self.assertFalse(inspect_image(broken)['supported'])
        opened = self.command('open', '--root', root)
        rows = {Path(row['source_path']).name: row for row in opened['files']}
        self.assertIsNone(rows[broken.name]['position'])
        self.assertTrue(rows[broken.name]['preview_error'])
        self.assertEqual(rows[good.name]['position'], 1)
        result = self.command('slot-run', '--session', opened['session_id'], '--output-root', self.output)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), good.read_bytes())
        self.assertEqual(broken.read_bytes(), data)

    def test_confirm_product_accepts_an_exact_seller_sku_without_moving_photos(self):
        state = self.command('confirm-product', '--session', self.session, '--sku', 'ME1-Red-S')
        self.assertEqual(state['product'], 'ME1')
        self.assertTrue(self.red.is_file())
        self.assertTrue(self.blue.is_file())
        self.assertEqual({row['position'] for row in state['files']}, {1})

    def test_sku_without_mapping_asserts_the_bound_product_on_ordinary_and_slot_routes(self):
        sessions = Sessions(self.workspace)
        draft = sessions.file(self.session)
        before = draft.read_bytes(), self.source_inventory()
        args = ('--session', self.session, '--output-root', self.output, '--color', 'Red')
        for command in ('preview', 'run', 'slot-preview', 'slot-run'):
            with self.subTest(command=command):
                result = self.command(command, *args, '--sku', 'ME2-Red-S', expect=2)
                self.assertIn('款号与当前草稿不同', result['error'])
                # An explicitly empty temporary path must not select the bound report.
                for sku in ('ME1-Red-S', 'ME2-Red-S'):
                    refused = self.command(command, *args, '--sku', sku, '--mapping', '', expect=2)
                    self.assertIn('--mapping 路径不能为空', refused['error'])
                self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
                self.assertFalse(list(self.output.iterdir()))
        self.command('preview', *args, '--sku', ' me1-red-s ')
        self.command('slot-preview', *args, '--sku', ' me1 ')
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        self.assertEqual(self.command('slot-run', *args, '--sku', 'ME1-Blue-S')['status'], 'packaged')
        self.assertEqual(self.command('run', *args, '--sku', 'ME1-Red-S')['status'], 'packaged')

    def test_scoped_sku_and_temporary_workbook_only_check_the_published_files(self):
        sessions = Sessions(self.workspace)
        drops = Drops(sessions)
        blue_draft = drops.apply(drops.preview([str(self.blue)])['preview_id'])['session']
        sessions.confirm_product(blue_draft['session_id'], 'ME2')
        mapping = self.root.parent / 'red mapping.xlsx'
        workbook = Workbook()
        workbook.active.append(('SKU', 'ASIN'))
        workbook.active.append(('ME1-Red-S', 'B012345679'))
        workbook.save(mapping)
        workbook.close()
        expected_red = self.red.read_bytes()
        for command in ('slot-run', 'run'):
            args = ('--session', self.session, '--output-root', self.output)
            for flags, asin in [(('--sku', 'ME1'), 'B012345671'),
                                (('--mapping', mapping), 'B012345679')]:
                with self.subTest(command=command, flags=flags):
                    result = self.command(command, *args, '--color', 'Red', *flags)
                    with ZipFile(result['zip_files'][0]) as archive:
                        self.assertEqual(archive.namelist(), [asin + '.MAIN.jpg'])
                        self.assertEqual(archive.read(archive.namelist()[0]), expected_red)
                    refused = self.command(command, *args, '--color', 'Blue', *flags, expect=2)
                    self.assertIn('其他款号', refused['error'])

    def test_changed_scoped_order_previews_are_read_only_and_apply_the_exact_approved_slot(self):
        sessions = Sessions(self.workspace)
        manifest = self.changed_red_order(sessions)
        draft = sessions.file(self.session)
        state, before = sessions.load(self.session), (draft.read_bytes(), self.source_inventory())
        args = ('--order', manifest, '--output-root', self.output)
        for command in ('preview', 'run'):
            wrong_product = self.command(command, *args, '--sku', 'ME2-Red-S', expect=2)
            self.assertIn('款号与当前草稿不同', wrong_product['error'])
            self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        first = self.command('preview', *args, '--sku', 'ME1-Red-S')
        second = self.command('preview', *args)
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual(first['summary'], second['summary'])
        self.assertEqual(first['revision'], state['revision'])
        changed = load_json(manifest)
        next(row for row in changed['files'] if row['color'] == 'Red')['position'] = 4
        manifest.write_text(json.dumps(changed), encoding='utf8')

        result = self.command('run', '--preview-id', first['preview_id'])
        self.assertEqual(result['handled_colors'], ['Red'])
        self.assertEqual(self.source_inventory(), {'Red-2.jpg': before[1]['Red.jpg'], 'Blue.jpg': before[1]['Blue.jpg']})
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345671.PT01.jpg'])
            self.assertEqual(package.read('B012345671.PT01.jpg'), (self.root / 'Red-2.jpg').read_bytes())
        committed = sessions.load(self.session)
        self.assertEqual(committed['revision'], state['revision'] + 1)
        self.assertEqual(committed['scope'], state['scope'])
        replay = self.command('run', '--preview-id', first['preview_id'])
        self.assertEqual(replay['task_id'], result['task_id'])
        stale = self.command('run', '--preview-id', second['preview_id'], expect=2)
        self.assertIn('布局已变更', stale['error'])
        self.assertEqual(sessions.load(self.session), committed)

        self.command('undo', '--task', result['task_id'])
        self.assertEqual(self.source_inventory(), before[1])
        restored = sessions.load(self.session)
        self.assertEqual(next(row['position'] for row in restored['files'] if row['color'] == 'Red'), 2)

    def test_changed_order_preview_does_not_overwrite_a_newer_draft(self):
        sessions = Sessions(self.workspace)
        manifest = self.changed_red_order(sessions)
        approved = self.command('preview', '--order', manifest, '--output-root', self.output)
        state = sessions.load(self.session)
        rows = [{**row, 'position': 3} if row['color'] == 'Blue' else row for row in state['files']]
        sessions.update(self.session, {'revision': state['revision'], 'layout': rows})
        draft = sessions.file(self.session)
        before = draft.read_bytes(), self.source_inventory()
        stale = self.command('run', '--preview-id', approved['preview_id'], expect=2)
        self.assertIn('布局已变更', stale['error'])
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        self.assertFalse(list(self.output.iterdir()))

    def test_changed_order_uses_its_saved_report_pin_and_checks_explicit_sku_against_the_draft(self):
        sessions = Sessions(self.workspace)
        draft = sessions.file(self.session)
        original = draft.read_bytes()
        report = self.root.parent / 'replacement-report.tsv'
        report.write_text('seller-sku\tasin1\nME1-Red-M\tB012345681\n', encoding='utf8')
        published = self.command('report-apply', '--preview-id', self.command('report-preview', '--source', report)['preview_id'])
        manifest = self.changed_red_order(sessions)
        manifest.write_text(json.dumps({**load_json(manifest), 'catalog_version': published['version']}), encoding='utf8')
        args = ('--order', manifest, '--output-root', self.output)
        wrong_pin = self.command('preview', *args, '--sku', 'ME1-Red-M', expect=2)
        self.assertIn('找不到唯一款号/SKU', wrong_pin['error'])
        approved = self.command('preview', *args, '--sku', 'ME1-Red-S')
        self.assertEqual(draft.read_bytes(), original)
        task = self.command('run', '--preview-id', approved['preview_id'])
        self.assertEqual(task['catalog_version'], published['version'])
        self.assertEqual(sessions.load(self.session)['catalog_version'], published['version'])
        with ZipFile(task['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345681.PT01.jpg'])

    def test_changed_order_rechecks_occupied_output_and_source_bytes_before_applying_layout(self):
        sessions = Sessions(self.workspace)
        manifest = self.changed_red_order(sessions)
        approved = self.command('preview', '--order', manifest, '--output-root', self.output)
        draft = sessions.file(self.session)
        before = draft.read_bytes(), self.source_inventory()
        occupied = Path(approved['delivery_root'])
        occupied.mkdir()
        stopped = self.command('run', '--preview-id', approved['preview_id'], expect=2)
        self.assertIn('已变化或被占用', stopped['error'])
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        self.assertEqual(list(self.output.iterdir()), [occupied])

        different = self.command('preview', '--order', manifest, '--output-root', self.output)
        Image.new('RGB', (7, 5), 'green').save(self.red)
        inventory = self.source_inventory()
        stopped = self.command('run', '--preview-id', different['preview_id'], expect=2)
        self.assertIn('图片缺失或已改动', stopped['error'])
        self.assertEqual((draft.read_bytes(), self.source_inventory()), (before[0], inventory))
        self.assertEqual(list(self.output.iterdir()), [occupied])

    def test_ordinary_output_revalidates_parent_and_delivery_before_renaming(self):
        sessions = Sessions(self.workspace)
        draft = sessions.file(self.session)
        before = draft.read_bytes(), self.source_inventory()
        moved_parent = self.output.with_name('moved output')
        for action in ('package', 'images'):
            with self.subTest(action=action):
                approved = self.command('preview', '--session', self.session, '--action', action,
                                        '--output-root', self.output)
                self.output.rename(moved_parent)
                try:
                    result = self.command('run', '--preview-id', approved['preview_id'], expect=2)
                    self.assertIn('输出目录已变化', result['error'])
                    self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
                finally:
                    moved_parent.rename(self.output)
                approved = self.command('preview', '--session', self.session, '--action', action,
                                        '--output-root', self.output)
                occupied = Path(approved['delivery_root'])
                occupied.mkdir()
                result = self.command('run', '--preview-id', approved['preview_id'], expect=2)
                self.assertIn('已变化或被占用', result['error'])
                self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
                self.assertFalse(any(occupied.iterdir()))

    def test_changed_order_rollback_preserves_the_original_draft_and_photos(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        manifest = self.changed_red_order(sessions, action='organize')
        approved = self.command('preview', '--order', manifest)
        draft = sessions.file(self.session)
        original = sessions.load(self.session)
        before = draft.read_bytes(), self.source_inventory()
        transition = pipeline_v3.transition

        def interrupt(record, path, direction, **kwargs):
            if direction == 'new':
                kwargs['fault_after'] = 1
            return transition(record, path, direction, **kwargs)

        with patch.object(pipeline_v3, 'transition', interrupt):
            result = pipeline.start(approved['preview_id'], background=False)
        self.assertEqual((result['status'], result['recovery_status']), ('organize-failed', 'rolled-back'))
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)

        approved = self.command('preview', '--order', manifest)

        def interrupt_rollback(record, path, direction, **kwargs):
            if direction == 'old':
                raise OSError('Synthetic rollback failure')
            return interrupt(record, path, direction, **kwargs)

        with patch.object(pipeline_v3, 'transition', interrupt_rollback):
            result = pipeline.start(approved['preview_id'], background=False)
        self.assertEqual(result['recovery_status'], 'needs-recovery')
        self.assertEqual(draft.read_bytes(), before[0])
        restored = self.command('undo', '--task', result['task_id'])
        self.assertEqual(restored['files'], original['files'])
        self.assertEqual(restored['scope'], original['scope'])
        self.assertEqual(self.source_inventory(), before[1])

    def test_changed_order_without_renames_can_recover_an_interrupted_draft_commit(self):
        existing = self.red.rename(self.root / 'Red-2.jpg')
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        self.session = sessions.open_root(self.root)['session_id']
        state = sessions.load(self.session)
        self.assertEqual(next(row['position'] for row in state['files'] if row['color'] == 'Red'), 1)
        before = self.source_inventory()
        manifest = self.changed_red_order(sessions, action='organize')
        approved = self.command('preview', '--order', manifest)
        self.assertEqual(approved['entries'], [])
        durable_json = pipeline_v3.durable_json

        def interrupt_after_draft_commit(path, value):
            if path.name == 'organize-record.json' and value['status'] == 'applied':
                raise KeyboardInterrupt('Synthetic interruption before recording the draft commit')
            durable_json(path, value)

        with (patch.object(pipeline_v3, 'durable_json', interrupt_after_draft_commit),
              self.assertRaises(KeyboardInterrupt)):
            pipeline.start(approved['preview_id'], background=False)
        self.assertIn(approved['job_id'], sessions.load(self.session)['history'])
        self.assertEqual(self.source_inventory(), before)
        with patch.object(pipeline_v3, 'process_alive', return_value=False):
            interrupted = pipeline.task(approved['job_id'])
        self.assertEqual(interrupted['recovery_status'], 'needs-recovery')
        restored = self.command('undo', '--task', approved['job_id'])
        self.assertEqual(restored['files'], state['files'])
        self.assertEqual(restored['scope'], state['scope'])
        self.assertEqual(sha256(existing), before['Red-2.jpg'])
        self.assertEqual(self.source_inventory(), before)

    def test_rename_targets_cannot_fall_back_to_whole_folder_organizing(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        order = sessions.export(state, confirmed=True)
        row = state['files'][0]
        order['rename_targets'] = [{'id': row['id'], 'name': 'approved.jpg'}]
        path = self.root.parent / 'contradictory.json'
        before = sessions.file(self.session).read_bytes(), self.source_inventory()
        for operation in (None, 'organize', 'export-only'):
            if operation:
                order['operation'] = operation
            path.write_text(json.dumps(order), encoding='utf8')
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(InputError, 'rename-only'):
                    sessions.restore_order(self.session, order, state['revision'])
                for program in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v34.py'):
                    result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / program), 'run',
                                             '--workspace', str(self.workspace), '--order', str(path), '--only-organize'],
                                            capture_output=True, encoding='utf8', timeout=30)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn('rename-only', json.loads(result.stdout)['error'])
                self.assertEqual((sessions.file(self.session).read_bytes(), self.source_inventory()), before)

    @unittest.skipUnless(os.name == 'nt', 'Windows extended paths')
    def test_replacement_draft_accepts_equivalent_root_spellings_and_checks_identity(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        orders = [sessions.export(state, confirmed=True),
                  sessions.export({**state, 'scope': {'mode': 'colors', 'colors': ['Red']}}, confirmed=True)]
        sessions.file(self.session).unlink()
        replacement = self.command('open', '--root', self.root)
        sid = replacement['session_id']
        self.command('confirm-product', '--session', sid, '--sku', 'ME1')
        manifest = self.root.parent / 'equivalent-root.json'
        args = ('preview', '--order', manifest, '--session', sid, '--only-organize', '--root', self.root)
        for order in orders:
            with self.subTest(version=order['format_version']):
                order['source_root'] = chr(92) * 2 + '?' + chr(92) + str(self.root)
                manifest.write_text(json.dumps(order), encoding='utf8')
                self.assertEqual(self.command(*args)['session_id'], sid)
                red = next(row for row in order['files'] if row['color'] == 'Red')
                red['file_id'] = [0, 0]
                manifest.write_text(json.dumps(order), encoding='utf8')
                self.assertIn('身份', self.command(*args, expect=2)['error'])
                order['source_root'] = str(self.root.parent)
                manifest.write_text(json.dumps(order), encoding='utf8')
                self.assertIn('目录', self.command(*args, expect=2)['error'])

    def test_confirmed_order_with_no_original_draft_can_use_a_verified_local_replacement(self):
        root = self.root.parent / 'Photos awaiting SKU'
        root.mkdir()
        original = root / 'Red.png'
        Image.new('RGB', (7, 5), 'red').save(original)
        sid = self.command('open', '--root', root)['session_id']
        approved = self.command('confirm-product', '--session', sid, '--sku', 'ME1')
        sessions = Sessions(self.workspace)
        manifest = self.root.parent / 'confirmed.json'
        manifest.write_text(json.dumps(sessions.export(approved, confirmed=True)), encoding='utf8')
        sessions.file(sid).unlink()

        wrong_root = self.command('run', '--order', manifest, '--session', self.session,
                                  '--output-root', self.output, expect=2)
        self.assertIn('清单原图目录', wrong_root['error'])
        replacement = self.command('open', '--root', root)['session_id']
        unverified = self.command('run', '--order', manifest, '--session', replacement,
                                  '--output-root', self.output, expect=2)
        self.assertIn('请先明确款号', unverified['error'])
        self.command('confirm-product', '--session', replacement, '--sku', 'ME1')
        expected = original.read_bytes()
        packaged = self.command('run', '--order', manifest, '--session', replacement,
                                '--output-root', self.output)
        self.assertEqual(packaged['session_id'], replacement)
        with ZipFile(packaged['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.png'])
            self.assertEqual(archive.read('B012345671.MAIN.png'), expected)

    def test_replacement_with_product_conflict_can_organize_without_output(self):
        sessions = Sessions(self.workspace)
        state = self.command('confirm-product', '--session', self.session, '--sku', 'ME1')
        manifest = self.changed_red_order(sessions)
        sessions.file(state['session_id']).unlink()
        replacement = sessions.open_root(self.root)
        sid = replacement['session_id']
        replacement = sessions.confirm_product(sid, 'ME1')
        replacement['drop_product_conflicts'] = [{'product': 'ME2'}]
        sessions.persist(replacement)
        draft = sessions.file(sid)
        before = draft.read_bytes(), self.source_inventory()
        args = ('--order', manifest, '--session', sid, '--output-root', self.output)
        refused = self.command('preview', *args, expect=2)
        self.assertIn('补图来源款号与当前款号不同', refused['error'])
        approved = self.command('preview', *args, '--only-organize')
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        self.assertEqual(self.command('run', '--preview-id', approved['preview_id'])['status'], 'organized')
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual(self.source_inventory(), {'Red-2.jpg': before[1]['Red.jpg'], 'Blue.jpg': before[1]['Blue.jpg']})

    def test_named_replacement_requires_explicit_sku_and_keeps_saved_v4_scope(self):
        sessions = Sessions(self.workspace)
        original = sessions.load(self.session)
        original = sessions.update(self.session, {'revision': original['revision'],
                                  'layout': [{**row, 'position': 3} if row['color'] == 'Blue' else row
                                             for row in original['files']]})
        scoped = sessions.update(self.session, {'revision': original['revision'], 'layout': original['files'],
                                                'scope': {'mode': 'colors', 'colors': ['Red']}})
        manifest = self.root.parent / 'confirmed-v4.json'
        approved = sessions.export(scoped, confirmed=True)
        self.assertEqual(approved['format_version'], 4)
        manifest.write_text(json.dumps(approved), encoding='utf8')
        sessions.file(self.session).unlink()
        replacement = self.command('open', '--root', self.root)
        self.assertEqual(replacement['product'], 'ME1')

        args = ('--order', manifest, '--output-root', self.output)
        self.assertIn('--session', self.command('run', *args, expect=2)['error'])
        error = self.command('run', *args, '--session', replacement['session_id'], expect=2)
        self.assertIn('confirm-product', error['error'])
        error = self.command('run', *args, '--session', replacement['session_id'], '--only-organize', expect=2)
        self.assertIn('confirm-product', error['error'])
        red, blue = self.red.read_bytes(), self.blue.read_bytes()
        self.assertFalse(list(self.output.iterdir()))

        self.command('confirm-product', '--session', replacement['session_id'], '--sku', 'ME1')
        for flags in (('--all-colors',), ('--color', 'Blue')):
            changed_scope = self.command('run', *args, '--session', replacement['session_id'], *flags, expect=2)
            self.assertIn('原处理颜色', changed_scope['error'])
            self.assertEqual(self.blue.read_bytes(), blue)
            self.assertFalse(list(self.output.iterdir()))
        draft = sessions.file(replacement['session_id'])
        before = draft.read_bytes(), self.source_inventory()
        preview = self.command('preview', *args, '--session', replacement['session_id'])
        self.assertEqual((draft.read_bytes(), self.source_inventory()), before)
        execution = self.command('run', '--preview-id', preview['preview_id'])
        self.assertEqual(execution['handled_colors'], ['Red'])
        self.assertEqual(self.blue.read_bytes(), blue)
        updated = sessions.load(replacement['session_id'])
        self.assertEqual(next(row['position'] for row in updated['files'] if row['color'] == 'Blue'), 1)
        with ZipFile(execution['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345671.MAIN.jpg'])
            self.assertEqual(package.read('B012345671.MAIN.jpg'), red)

    def test_confirmed_manifest_holds_source_through_import_and_preview(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        manifest = self.root.parent / 'concurrent-confirmed.json'
        changed = sessions.export(state, confirmed=True)
        next(row for row in changed['files'] if row['color'] == 'Red')['position'] = 2
        manifest.write_text(json.dumps(changed), encoding='utf8')
        original_import = Sessions.import_order
        original_prepare = Pipeline.prepare
        attempts = []

        def other_process():
            result = self.command('confirm-product', '--session', self.session, '--sku', 'ME1', expect=2)
            self.assertIn('另一个进程', result['error'])
            attempts.append(result)

        def check_import(instance, *args, **kwargs):
            other_process()
            return original_import(instance, *args, **kwargs)

        def check_prepare(instance, *args, **kwargs):
            other_process()
            return original_prepare(instance, *args, **kwargs)

        cli = ['workflow_v34.py', 'preview', '--workspace', str(self.workspace), '--order', str(manifest),
               '--output-root', str(self.output)]
        output = StringIO()
        with (patch.object(Sessions, 'import_order', check_import), patch.object(Pipeline, 'prepare', check_prepare),
              patch.object(sys, 'argv', cli), redirect_stdout(output)):
            self.assertEqual(workflow_main(), 0, output.getvalue())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(json.loads(output.getvalue())['session_id'], self.session)
        self.command('confirm-product', '--session', self.session, '--sku', 'ME1')

    def test_previewing_same_current_manifest_twice_does_not_advance_draft_revision(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        manifest = self.root.parent / 'repeat-confirmed.json'
        manifest.write_text(json.dumps(sessions.export(state, confirmed=True)), encoding='utf8')
        outputs = []
        for _ in range(2):
            outputs.append(self.command('preview', '--order', manifest, '--output-root', self.output))
            self.assertEqual(sessions.load(self.session), state)
        self.assertEqual(outputs[0]['summary'], outputs[1]['summary'])
        result = self.command('run', '--preview-id', outputs[0]['preview_id'])
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(sorted(package.namelist()), ['B012345671.MAIN.jpg', 'B012345672.MAIN.jpg'])

    def test_selected_manifest_requires_consistent_scope_for_execution_and_restore(self):
        sessions = Sessions(self.workspace)
        drops = Drops(sessions)
        chosen = drops.preview([str(self.red), str(self.blue)])
        state = drops.apply(chosen['preview_id'])['session']
        sid = state['session_id']
        scope = {'mode': 'colors', 'colors': ['Red']}
        order = sessions.export({**state, 'scope': scope}, confirmed=True)
        self.assertEqual(order['format_version'], 6)
        manifest = self.root.parent / 'selected-colors.json'
        blue, = order['untouched_files']
        before = sessions.file(sid).read_bytes(), self.source_inventory()
        for changes in ({'scope':None}, {'scope':{'mode':'all','colors':[]}}, {'untouched_files':None}, {'untouched_files':[]},
                        {'untouched_files':[blue,blue]}, {'untouched_files':['unknown member']},
                        {'scope':{}}, {'scope':{'mode':'colors','colors':[]}}):
            with self.subTest(changes=changes):
                invalid = {**order, **changes}
                if changes.get('scope', 1) is None:
                    invalid.pop('scope')
                if changes.get('untouched_files', 1) is None:
                    invalid.pop('untouched_files')
                manifest.write_text(json.dumps(invalid),encoding='utf8')
                self.command('run', '--order', manifest, '--only-organize', expect=2)
                with self.assertRaises(InputError):
                    sessions.restore_order(sid, invalid, state['revision'])
                self.assertEqual((sessions.file(sid).read_bytes(), self.source_inventory()), before)
        manifest.write_text(json.dumps(order), encoding='utf8')
        plan = self.command('preview', '--order', manifest, '--only-organize')
        self.assertEqual(plan['handled_colors'], ['Red'])
        self.assertEqual(plan['untouched_ids'], [blue])
        restored = sessions.restore_order(sid, order, state['revision'])
        self.assertEqual(restored['scope'], scope)
        all_files = sessions.export({**restored, 'scope': {'mode': 'all', 'colors': []}}, confirmed=True)
        self.assertEqual(all_files['untouched_files'], [])
        self.assertEqual(sessions.restore_order(sid, all_files, restored['revision'])['scope']['mode'], 'all')

    def test_same_existing_selected_manifest_can_organize_with_stale_sku(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        preparation = Preparation(sessions, pipeline)
        drops = Drops(sessions)
        other = self.root.parent / 'More photos'
        other.mkdir()
        Image.new('RGB', (7, 5), 'red').save(other / 'Red-7.jpg')
        for action, flags in (('organize', ()), ('package', ('--only-organize',))):
            with self.subTest(action=action):
                plan = preparation.prepare('merge', sources=[str(self.root), str(other)], output_root=str(self.output))
                task = preparation.start(plan['preview_id'], background=False)
                merged = Path(task['destination'])
                selected = drops.apply(drops.preview([str(merged / 'Red.jpg')])['preview_id'])['session']
                self.assertEqual(selected['product'], 'ME1')
                manifest = self.root.parent / (action + '-v6.json')
                approved = {**sessions.export(selected, confirmed=True), 'action': action}
                self.assertEqual(approved['format_version'], 6)
                manifest.write_text(json.dumps(approved), encoding='utf8')
                unselected = merged / 'Red-7.jpg'
                Image.new('RGB', (7, 5), 'green').save(unselected)
                expected = unselected.read_bytes()

                refused = self.command('run', '--order', manifest, '--action', 'package', '--output-root', self.output, expect=2)
                self.assertIn('请先明确款号', refused['error'])
                self.assertEqual(sessions.load(selected['session_id'])['revision'], selected['revision'])
                organize = self.command('run', '--order', manifest, *flags)
                self.assertEqual(organize['status'], 'organized', organize)
                self.assertEqual(organize['zip_files'], [])
                self.assertTrue((merged / 'Red-1.jpg').is_file())
                self.assertEqual(unselected.read_bytes(), expected)
                self.assertEqual(self.command('slot-preview', '--session', selected['session_id'],
                                              '--output-root', self.output, expect=2)['status'], 'failed')

    def test_v5_order_rejects_ignored_overrides_and_does_not_output(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        plan = pipeline.exports.prepare(self.session, 'package', colors=['Red'], output_root=self.output)
        manifest = self.root.parent / 'slot-v5.json'
        manifest.write_text(json.dumps(pipeline.exports.manifest(plan)), encoding='utf8')
        for command, options in (
            ('run', ('--only-organize',)), ('slot-run', ('--all-colors',)),
            ('slot-run', ('--slot', 'PT01')), ('slot-run', ('--color', 'Blue')),
            ('slot-run', ('--action', 'images')), ('slot-run', ('--mapping', 'fake.json')),
            ('slot-run', ('--sku', 'ME1-Blue-S')),
        ):
            with self.subTest(command=command, options=options):
                self.command(command, '--order', manifest, *options, expect=2)
                self.assertFalse(list(self.output.iterdir()))
        self.command('slot-preview', '--session', self.session, '--output-root', self.output, '--only-organize', expect=2)
        relocated = self.root.parent / 'planned output'
        relocated.mkdir()
        result = self.command('slot-run', '--order', manifest, '--output-root', relocated)
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345671.MAIN.jpg'])
        self.assertEqual(Path(result['zip_files'][0]).parent.parent, relocated)


if __name__ == '__main__':
    unittest.main()
