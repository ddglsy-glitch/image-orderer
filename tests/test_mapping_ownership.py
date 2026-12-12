"""Temporary mappings must agree with the draft's pinned ASIN owners."""
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook
from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts'))
sys.path.insert(0, str(SCRIPTS))

import catalog_data
from catalog_v31 import Reports
import image_zip
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from workflow_v34 import main


RED, BLUE, FOREIGN = 'B000000011', 'B000000012', 'B000000013'
SHARED, NEW = 'B000000014', 'B000000015'


@contextmanager
def legacy_mapping_rules():
    """Produce a 3.4.9-style preview without installing the old application."""
    with (patch.object(Pipeline, 'output_preview_revision', 17),
          patch.object(catalog_data, 'require_temporary_asin_ownership', return_value=[])):
        yield


class MappingOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(prefix='image-orderer-owner-')))
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'locks')))
        self.root, self.out = self.base / 'AA1', self.base / 'out'
        self.root.mkdir()
        self.out.mkdir()
        self.photo = self.root / 'Red-1.png'
        Image.new('RGB', (7, 5), 'red').save(self.photo)
        self.original = self.photo.read_bytes()
        self.sessions = Sessions(self.base / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.bind([('AA1-Red-S', RED), ('AA1-Blue-S', BLUE), ('BB2-Green-S', FOREIGN),
                   ('AA1-Red-M', SHARED), ('BB2-Red-M', SHARED)])
        self.state = self.sessions.open_root(self.root)
        self.sid = self.state['session_id']

    def bind(self, rows):
        source = self.base / 'report.tsv'
        source.write_text('seller-sku\tchild-asin\n' + ''.join(f'{sku}\t{asin}\n' for sku, asin in rows), encoding='utf8')
        reports = Reports(self.sessions)
        preview = reports.preview(source)
        reports.apply(preview['preview_id'])
        return preview

    def mapping(self, ext, *asins):
        path = self.base / ('mapping.' + ext)
        if ext == 'xlsx':
            book = Workbook()
            try:
                book.active.append(('seller-sku', 'child-asin'))
                for i, asin in enumerate(asins):
                    book.active.append(('AA1-Red-' + ('S', 'M', 'L')[i], asin))
                if FOREIGN not in asins:
                    book.active.append(('AA1-Blue-S', FOREIGN))  # Never selected.
                book.save(path)
            finally:
                book.close()
        else:
            value = {'Red': list(asins)}
            if FOREIGN not in asins:
                value['Blue'] = FOREIGN
            path.write_text(json.dumps(value), encoding='utf8')
        return path

    def command(self, *args, expect=0, entry=main):
        argv = ['image-orderer', *map(str, args), '--workspace', str(self.sessions.workspace)]
        with patch.object(sys, 'argv', argv), redirect_stdout(StringIO()) as stdout:
            result = entry()
        self.assertEqual(result, expect, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def preview(self, route, mapping, *, expect=0, action='package'):
        return self.command(route, '--session', self.sid, '--mapping', mapping, '--action', action,
                            '--output-root', self.out, '--color', 'Red', expect=expect)

    def test_both_routes_check_selected_asins_against_the_pinned_report_before_writing(self):
        # Changing the default report cannot change an existing draft's ownership evidence.
        self.bind([('AA1-Red-S', BLUE), ('AA1-Blue-S', RED), ('AA1-Red-L', FOREIGN)])
        for route in ('preview', 'slot-preview'):
            for ext in ('xlsx', 'json'):
                for asin, owner in ((BLUE, 'AA1 · Blue'), (FOREIGN, 'BB2 · Green'), (RED, None)):
                    with self.subTest(route=route, ext=ext, asin=asin):
                        mapping = self.mapping(ext, asin)
                        if owner:
                            records = set(self.pipeline.previews.glob('*.json'))
                            draft = self.sessions.file(self.sid).read_bytes()
                            error = self.preview(route, mapping, expect=2)['error']
                            for fragment in (asin, 'AA1 · Red', owner):
                                self.assertIn(fragment, error)
                            self.assertEqual(set(self.pipeline.previews.glob('*.json')), records)
                            self.assertEqual(self.sessions.file(self.sid).read_bytes(), draft)
                        else:
                            plan = self.preview(route, mapping)
                            self.assertFalse(plan.get('new_asins'))
                            task = self.command(route.replace('preview', 'run'), '--preview-id', plan['preview_id'])
                            with ZipFile(task['zip_files'][0]) as archive:
                                self.assertEqual(archive.namelist(), [RED + '.MAIN.png'])
                                self.assertEqual(archive.read(archive.namelist()[0]), self.original)
                        self.assertEqual(self.photo.read_bytes(), self.original)

    def test_preview_lists_only_unknown_selected_asins_and_accepts_shared_same_color(self):
        for route in ('preview', 'slot-preview'):
            for ext in ('xlsx', 'json'):
                with self.subTest(route=route, ext=ext):
                    plan = self.preview(route, self.mapping(ext, RED, SHARED, NEW.lower()), action='images')
                    self.assertEqual(plan['new_asins'], [NEW])
                    self.assertEqual(plan['asin_count'], 3)

    def test_distinct_color_punctuation_and_conflicting_claims_cannot_be_hidden(self):
        self.bind([('AA1-Blue-Green-S', RED), ('AA1-BlueGreen-S', BLUE), ('AA1-Red-S', SHARED),
                   ('BB2-Green-M', SHARED), ('BB2-Green-M', FOREIGN), ('CC3-Red-S', NEW)])
        catalog = self.sessions.catalog()
        check = catalog_data.require_temporary_asin_ownership
        self.assertEqual(check(catalog, 'AA1', {' ＢＬＵＥ－ Green': [RED]}), [])
        for label, asin in (('BlueGreen', RED), ('Blue-Green', BLUE), ('Red', SHARED), ('Red', FOREIGN)):
            with self.subTest(label=label, asin=asin), self.assertRaisesRegex(ValueError, asin):
                check(catalog, 'AA1', {label: [asin]})

    def test_exact_product_spelling_and_aliases_in_full_and_index_only_catalogs(self):
        self.bind([('AA1-Red-S', RED), ('aa1-Red-S', FOREIGN), ('AA1-Blue-S', BLUE)])
        report = self.sessions.catalog()
        check = catalog_data.require_temporary_asin_ownership
        for catalog in (report, catalog_data.build_index(report['records'])):
            with self.subTest(index_only='records' not in catalog):
                self.assertEqual(check(catalog, 'AA1-Red-S', {'ＲＥＤ': [RED]}), [])
                with self.assertRaisesRegex(ValueError, 'aa1 · Red'):
                    check(catalog, 'AA1', {'Red': [FOREIGN]})
                with self.assertRaisesRegex(ValueError, 'AA1 · Blue'):
                    check(catalog, 'AA1', {'Red': [BLUE]})

    def test_old_collapsed_color_cannot_authorize_a_fresh_preview_or_legacy_package(self):
        current_color = catalog_data.sku_color
        with patch.multiple(catalog_data, CLEANER_SCHEMA=5,
                            sku_color=lambda sku, code: current_color(sku, code).removeprefix('Dk-')):
            self.bind([('AA1-Red-S', RED), ('AA1-Dk-Red-M', BLUE)])
        self.state = self.sessions.open_root(self.root)
        self.sid = self.state['session_id']
        order = self.legacy_order()
        snapshot = self.sessions.workspace / 'catalogs' / self.state['catalog_version'] / 'catalog.json'
        original = snapshot.read_bytes()
        for ext in ('json', 'xlsx'):
            with self.subTest(ext=ext):
                wrong = self.mapping(ext, BLUE)
                for route in ('preview', 'slot-preview'):
                    error = self.preview(route, wrong, expect=2)['error']
                    self.assertIn(BLUE, error)
                    self.assertIn('Dk-Red', error)
                legacy = self.command('package', '--root', self.root, '--order', order, '--mapping', wrong, expect=2)
                self.assertIn('Dk-Red', legacy['error'])
                self.assertEqual(self.preview('slot-preview', self.mapping(ext, RED))['asin_count'], 1)
        self.assertEqual(snapshot.read_bytes(), original)
        self.assertEqual(self.photo.read_bytes(), self.original)
        self.assertFalse(list(self.out.iterdir()))
        self.assertFalse(list(self.pipeline.tasks.glob('*/task.json')))

    def test_ambiguous_short_prefix_cannot_be_treated_as_a_new_asin_or_retried(self):
        rows = [('AA1-Red-S', RED), ('AA1-AB-Red-M', BLUE)]
        with patch.object(catalog_data, 'ambiguous_color_variants', return_value=set()):
            self.bind(rows)
        self.sid = self.sessions.open_root(self.root)['session_id']
        mapping = self.mapping('json', BLUE)
        with legacy_mapping_rules():
            plan = self.preview('slot-preview', mapping)
            with patch('export_v33.SlotExport._write_archives', side_effect=OSError('test write failed')):
                failed = self.pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn('短前缀', self.command('retry', '--task', failed['task_id'], expect=2)['error'])
        self.assertIn('短前缀', self.preview('preview', mapping, expect=2)['error'])
        self.assertFalse(Path(plan['delivery_root']).exists())

        # A fresh report records this ambiguity as an issue and omits the SKU from the index.
        self.bind([*rows, ('AA1-Green-S', FOREIGN)])
        self.sid = self.sessions.open_root(self.root)['session_id']
        self.assertIn('短前缀', self.preview('slot-preview', mapping, expect=2)['error'])
        self.assertEqual(self.preview('preview', self.mapping('json', NEW))['new_asins'], [NEW])

    def bind_truncated_workbook(self, *rows):
        """Schema 9 read only the first two data rows in this four-row workbook."""
        source, stale = self.base / 'complete.xlsx', self.base / 'truncated.xlsx'
        book = Workbook()
        try:
            for row in (('SKU', 'ASIN'), *rows):
                book.active.append(row)
            book.save(source)
        finally:
            book.close()
        with ZipFile(source) as full, ZipFile(stale, 'w') as partial:
            for name in full.namelist():
                partial.writestr(name, full.read(name).replace(b'<dimension ref="A1:B5"', b'<dimension ref="A1:B3"'))
        reports = Reports(self.sessions)
        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 9),
              patch.object(catalog_data, 'xlsx_workbook',
                           side_effect=lambda path: image_zip.xlsx_workbook(path, reset_dimensions=False))):
            preview = reports.preview(stale)
            self.assertEqual(preview['records'], 2)
            reports.apply(preview['preview_id'])
        self.state = self.sessions.open_root(self.root)
        self.sid = self.state['session_id']

    def test_old_workbook_cannot_hide_selected_owners_outside_the_sheet_dimensions(self):
        self.bind_truncated_workbook(('AA1-Red-S', RED), ('AA1-Red-M', SHARED),
                                     ('AA1-Blue-L', RED), ('BB2-Blue-S', FOREIGN))
        for ext, route in (('json', 'slot-preview'), ('xlsx', 'preview')):
            for asin, owner in ((RED, 'AA1 · Blue'), (FOREIGN, 'BB2 · Blue')):
                with self.subTest(route=route, asin=asin):
                    error = self.preview(route, self.mapping(ext, asin), expect=2)['error']
                    self.assertIn(asin, error)
                    self.assertIn(owner, error)
            self.assertEqual(self.preview(route, self.mapping(ext, SHARED, NEW))['new_asins'], [NEW])

    def test_truncated_workbook_keeps_short_prefix_diagnosis_scoped_to_asin_or_report_color(self):
        self.bind_truncated_workbook(('AA1-Red-S', RED), ('AA1-Blue-S', BLUE),
                                     ('AA1-AB-Blue-M', SHARED), ('BB2-Red-M', FOREIGN))
        catalog = self.sessions.catalog()
        with self.assertRaisesRegex(ValueError, '短前缀.*AA1-AB-Blue-M'):
            catalog_data.require_output_catalog(catalog, 'AA1', colors=['Blue'])
        catalog_data.require_output_catalog(catalog, 'AA1', colors=['Red'])
        for ext, route in (('json', 'slot-run'), ('xlsx', 'run')):
            with self.subTest(ext=ext):
                error = self.preview(route, self.mapping(ext, SHARED), expect=2)['error']
                self.assertIn('短前缀', error)
                self.assertIn(SHARED, error)
                self.assertIn('BB2 · Red', self.preview(route, self.mapping(ext, FOREIGN), expect=2)['error'])
        legacy = self.command('package', '--root', self.root, '--order', self.legacy_order(),
                              '--mapping', self.mapping('json', SHARED), expect=2)
        self.assertIn('短前缀', legacy['error'])
        self.assertFalse(list(self.out.iterdir()))
        self.assertEqual(self.preview('slot-preview', self.mapping('json', RED, NEW))['new_asins'], [NEW])
        self.assertEqual(self.photo.read_bytes(), self.original)

    def test_truncated_workbook_can_make_a_visible_sku_or_a_shared_asin_ambiguous(self):
        for visible, hidden, owner in (
            (('AA1-AB-Red-S', RED), ('AA1-Red-M', SHARED), 'AA1-AB-Red-S'),
            (('AA1-Red-S', RED), ('BB2-AB-Blue-M', RED), 'BB2-AB-Blue-M'),
        ):
            with self.subTest(variant=owner):
                self.bind_truncated_workbook(visible, ('BB2-Blue-S', BLUE), hidden, ('CC3-Red-M', FOREIGN))
                catalog = self.sessions.catalog()
                with self.assertRaisesRegex(ValueError, '短前缀.*' + owner):
                    catalog_data.require_output_catalog(catalog, 'AA1', colors=['Red'])
                with self.assertRaisesRegex(ValueError, '短前缀.*' + owner):
                    catalog_data.require_temporary_asin_ownership(catalog, 'AA1', {'Red': [RED]})

    def test_truncated_invalid_row_only_blocks_its_own_report_color(self):
        self.bind_truncated_workbook(('AA1-Red-S', RED), ('AA1-Blue-S', BLUE),
                                     ('AA1-Blue-M', ''), ('not-a-product', NEW))
        catalog = self.sessions.catalog()
        with self.assertRaisesRegex(ValueError, 'AA1-Blue-M'):
            catalog_data.require_output_catalog(catalog, 'AA1', colors=['Blue'])
        catalog_data.require_output_catalog(catalog, 'AA1', colors=['Red'])
        self.assertEqual(self.preview('slot-preview', self.mapping('json', NEW))['new_asins'], [NEW])

    def test_reimport_keeps_shared_ambiguous_asin_blocked_but_accepts_unrelated_shared_green(self):
        report = self.bind([('AA1-Red-S', RED), ('BB2-Blue-S', BLUE), ('BB2-AB-Blue-M', RED),
                            ('AA1-Green-S', SHARED), ('CC3-Green-S', SHARED)])
        self.assertEqual(report['usable_mappings'], 2)
        sid = self.sessions.open_root(self.root)['session_id']
        for route in ('preview', 'slot-preview'):
            error = self.command(route, '--session', sid, '--output-root', self.out, '--color', 'Red', expect=2)['error']
            self.assertIn('BB2-AB-Blue-M', error)
        catalog = self.sessions.catalog()
        for product in ('AA1', 'CC3'):
            catalog_data.require_output_catalog(catalog, product, colors=['Green'])
            self.assertEqual(catalog_data.require_temporary_asin_ownership(catalog, product, {'Green': [SHARED]}), [])
        delta = self.base / 'increment.tsv'
        delta.write_text(f'SKU\tASIN\nDD4-Red-S\t{RED}\n', encoding='utf8')
        with self.assertRaisesRegex(ValueError, '没有可用的款号颜色映射'):
            catalog_data.update_catalog(delta, self.sessions.workspace, incremental=True)

    def legacy_order(self):
        path = self.base / 'order.json'
        path.write_text(json.dumps({
            'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
            'folder_name': self.root.name, 'product': 'AA1', 'catalog_version': self.state['catalog_version'],
            'unassigned': [], 'files': [{'path': self.photo.name, 'size': len(self.original),
                                       'sha256': image_zip.sha256(self.photo)}],
            'groups': [{'id': 'red', 'label': 'Red', 'order': [self.photo.name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-12-01T00:00:00Z'}],
        }), encoding='utf8')
        return path

    def test_bound_legacy_package_and_standalone_check_enforce_the_same_policy(self):
        path = self.legacy_order()
        for ext in ('xlsx', 'json'):
            args = ('--root', self.root, '--order', path, '--mapping', self.mapping(ext, BLUE))
            for entry, route, extra in ((main, 'package', ()), (image_zip.main, 'check', ()),
                                        (image_zip.main, 'build', ('--output', self.out))):
                with self.subTest(route=route, ext=ext):
                    error = self.command(route, *args, *extra, expect=2, entry=entry)['error']
                    self.assertIn('AA1 · Blue', error)
        self.assertFalse(list(self.out.iterdir()))
        self.assertFalse(list(self.pipeline.tasks.glob('*/task.json')))

    def test_older_bad_previews_and_failed_retries_cannot_publish(self):
        for route, ext, writer in (('preview', 'xlsx', 'archive_stage.write_batch'),
                                   ('slot-preview', 'json', 'export_v33.SlotExport._write_archives')):
            with self.subTest(route=route, ext=ext):
                mapping = self.mapping(ext, BLUE)
                with legacy_mapping_rules():
                    stale = self.preview(route, mapping)
                    plan = self.preview(route, mapping)
                    with patch(writer, side_effect=OSError('test write failed')):
                        failed = self.pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(failed['status'], 'package-failed', failed)
                with self.assertRaisesRegex(ValueError, '重新预览'):
                    self.pipeline.start(stale['preview_id'], background=False)
                retried = self.command('retry', '--task', failed['task_id'], expect=2)
                self.assertIn('AA1 · Blue', retried['error'])
                self.assertFalse(Path(plan['delivery_root']).exists())
                self.assertEqual(self.photo.read_bytes(), self.original)

    def test_reviewing_legacy_images_does_not_republish_a_known_mismatch(self):
        for route, ext in (('preview', 'json'), ('slot-preview', 'xlsx')):
            with self.subTest(route=route, ext=ext):
                with legacy_mapping_rules():
                    plan = self.preview(route, self.mapping(ext, BLUE), action='images')
                    task = self.pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(task['status'], 'images-ready', task)
                    pending = self.pipeline.preview_output(task['task_id'])
                for command, args in (('output-preview', ('--task', task['task_id'])),
                                      ('output-package', ('--preview-id', pending['preview_id']))):
                    refused = self.command(command, *args, expect=2)
                    self.assertIn('AA1 · Blue', refused['error'])
                image = Path(task['images_dir']) / (BLUE + '.MAIN.png')
                self.assertEqual(image.read_bytes(), self.original)
                self.assertFalse(list(self.out.rglob('*.zip')))


if __name__ == '__main__':
    unittest.main()
