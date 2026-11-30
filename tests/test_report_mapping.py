"""Check that a bad report or temporary mapping cannot authorize wrong ASINs."""
from contextlib import redirect_stdout
import csv
from io import StringIO
import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from PIL import Image


DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
OLD_SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_348_SCRIPTS', DEFAULT_SCRIPTS.parent.parent / 'tools/amazon-image-zip/3.4.8/scripts'))
LEGACY_SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_310_SCRIPTS', DEFAULT_SCRIPTS.parent.parent / 'tools/amazon-image-zip/3.1.0/scripts'))
sys.path.insert(0, str(SCRIPTS))

import catalog_data
import image_zip
from catalog_v31 import Reports
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from workflow_v34 import main as workflow_main


class ReportMappingTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='image-orderer-report-mapping-'))
        self.base = Path(temporary)
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(self.base / 'locks')}))
        self.workspace = self.base / 'workspace'
        self.root = self.base / 'ME123'
        self.output = self.base / 'output'
        self.root.mkdir()
        self.output.mkdir()

    def command(self, name, *args, expect=0, scripts=SCRIPTS):
        if scripts == OLD_SCRIPTS and not (scripts / 'workflow_v34.py').is_file():
            self.skipTest('Set IMAGE_ORDERER_348_SCRIPTS to the frozen 3.4.8 scripts directory')
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(scripts / 'workflow_v34.py'),
             name, '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def fail_with_old_engine(self, plan, writer):
        script = '''import json, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from session_v34 import Sessions
from pipeline_v34 import Pipeline
with patch(sys.argv[4], side_effect=OSError('simulated old ZIP transport failure')):
    print(json.dumps(Pipeline(Sessions(sys.argv[2])).start(sys.argv[3], background=False)))
'''
        task = json.loads(subprocess.check_output(
            [sys.executable, '-B', '-X', 'utf8', '-c', script, str(OLD_SCRIPTS), str(self.workspace),
             plan['preview_id'], writer], encoding='utf8'))
        self.assertEqual(task['status'], 'package-failed', task)
        return task

    def report_preview(self, name, rows):
        path = self.base / (name + '.tsv')
        with path.open('w', encoding='utf8', newline='') as stream:
            csv.writer(stream, delimiter='\t').writerows([('seller-sku', 'asin1'), *rows])
        return self.command('report-preview', '--source', path)

    def open_session(self, *colors):
        for color in colors:
            Image.new('RGB', (7, 5), color.lower()).save(self.root / (color + '.jpg'))
        return self.command('open', '--root', self.root)['session_id']

    def test_delimited_reports_skip_leading_blanks_and_keep_physical_rows(self):
        for name, delimiter, encoding in (('catalog.tsv', '\t', 'utf8'), ('catalog.csv', ',', 'utf8'),
                                          ('catalog.txt', '\t', 'utf-16')):
            with self.subTest(name=name):
                report = self.base / name
                with report.open('w', encoding=encoding, newline='') as stream:
                    writer = csv.writer(stream, delimiter=delimiter)
                    writer.writerows([(), ('', ' \t' if delimiter == ',' else ' ', ''), ('seller-sku', 'asin1', 'note'),
                                      ('ME123-Red-S', 'B000000001', 'first line\nsecond line'),
                                      ('ME124-Blue-S', 'invalid', ''), (),
                                      ('ME125-Green-S', 'B000000003', '')])
                original = report.read_bytes()
                preview = self.command('report-preview', '--source', report)
                self.assertEqual(preview['headers'], ['seller-sku', 'asin1', 'note'])
                self.assertEqual(preview['issue_details'][0]['source_row'], 6)
                self.command('report-apply', '--preview-id', preview['preview_id'])
                active, _ = catalog_data.current_catalog(self.workspace)
                self.assertEqual([row['source_row'] for row in active['records']], [4, 6, 8])
                self.assertEqual(active['issues'][0]['source_row'], 6)
                legacy_records, legacy_issues = catalog_data.clean_report(report)
                self.assertEqual([row['source_row'] for row in legacy_records], [4, 6, 8])
                self.assertEqual(legacy_issues[0]['source_row'], 6)
                self.assertEqual(report.read_bytes(), original)

    def test_quoted_header_delimiters_do_not_override_report_format(self):
        original = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', original['preview_id'])
        formats = (
            ('report.csv', ',', 'Notes\tInternal'),
            ('comma.txt', ',', 'Notes "Internal"\tCategory\nLevel'),
            ('report.tsv', '\t', 'Notes, Internal'),
            ('tab.txt', '\t', 'Notes, Internal'),
        )
        for index, (name, delimiter, note) in enumerate(formats, start=2):
            with self.subTest(name=name):
                source = self.base / name
                asin = f'B{index:09d}'
                with source.open('w', encoding='utf8', newline='') as stream:
                    writer = csv.writer(stream, delimiter=delimiter, quoting=csv.QUOTE_ALL)
                    writer.writerows([(), ('SKU', 'ASIN', note), ('ME123-Red-S', asin, '')])

                preview = self.command('report-preview', '--source', source)
                self.assertFalse(preview['needs_columns'])
                self.assertEqual(preview['headers'], ['SKU', 'ASIN', note])
                self.assertEqual(preview['usable_mappings'], 1)
                imported = self.command('catalog', '--incremental', '--source', source)
                self.assertEqual(imported['selection'], {'sheet': None, 'sku_column': 0, 'asin_column': 1})
                catalog, _ = catalog_data.current_catalog(self.workspace)
                self.assertEqual(catalog['products']['ME123']['colors'], {'Red': [asin]})
                self.assertEqual(catalog['records'][0]['source_row'], 4 if '\n' in note else 3)

    def test_selected_excel_keeps_original_sheet_row_numbers_after_header_selection(self):
        report = self.base / 'selected.xlsx'
        book = Workbook()
        book.active.title = 'Other'
        sheet = book.create_sheet('Report')
        for index, values in ((3, ('chosen code', 'chosen seller id')), (4, ('B000000001', 'ME123-Red-S')),
                              (6, ('invalid', 'ME124-Blue-S')), (7, ('B000000003', 'ME125-Green-S'))):
            for column, value in enumerate(values, 1):
                sheet.cell(index, column, value)
        book.save(report)
        preview = self.command('report-preview', '--source', report, '--sheet', 'Report')
        self.assertTrue(preview['needs_columns'])
        self.assertEqual(preview['headers'], ['chosen code', 'chosen seller id'])
        chosen = self.command('report-preview', '--source', report, '--sheet', 'Report',
                              '--sku-column', 1, '--asin-column', 0)
        self.assertEqual(chosen['issue_details'][0]['source_row'], 6)
        self.command('report-apply', '--preview-id', chosen['preview_id'])
        active, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual([row['source_row'] for row in active['records']], [4, 6, 7])
        self.assertEqual(active['issues'][0]['source_row'], 6)
        self.assertEqual(active['source']['selection'], {'sheet': 'Report', 'sku_column': 1, 'asin_column': 0})

    def test_activated_old_report_is_checked_before_new_output(self):
        report = self.base / 'old-parent-and-child.csv'
        report.write_text('Seller SKU,ASIN,Child ASIN\nME123-Red-S,B000000081,B000000091\n', encoding='utf8')
        reports = Reports(Sessions(self.workspace))
        with patch.multiple(catalog_data, CLEANER_SCHEMA=4, ASIN_HEADERS=catalog_data.ASIN_HEADERS - {'childasin'}):
            with patch.object(catalog_data, 'require_child_asin_header'):
                wrong = reports.preview(report)
                reports.apply(wrong['preview_id'])
                correct = reports.preview(report, sku_column=0, asin_column=2)
        self.assertEqual(wrong['asin_column'], 1)
        session = self.open_session('Red')
        photo = self.root / 'Red.jpg'
        photos = [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': image_zip.sha256(photo)}]
        legacy = self.base / 'old-order.json'
        legacy.write_text(json.dumps({
            'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
            'folder_name': self.root.name, 'product': 'ME123', 'files': photos, 'unassigned': [],
            'groups': [{'id': 'g1', 'label': 'Red', 'order': [photo.name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}],
        }), encoding='utf8')
        pointer = self.workspace / 'catalog-current.json'
        bad_pointer = pointer.read_bytes()
        for command, flags in (('run', []), ('run', ['--color', 'Red']), ('slot-run', [])):
            with self.subTest(command=command, flags=flags):
                result = self.command(command, '--session', session, '--output-root', self.output, *flags, expect=2)
                self.assertIn('旧商品报告的子 ASIN 无法核验', result['error'])
        self.assertIn('旧商品报告的子 ASIN 无法核验',
                      self.command('package', '--root', self.root, '--order', legacy, expect=2)['error'])
        self.assertEqual(pointer.read_bytes(), bad_pointer)
        self.assertFalse(list(self.output.iterdir()))

        # A previously activated snapshot using the explicit child column remains usable.
        reports.apply(correct['preview_id'])
        switch = self.command('switch-preview', '--session', session)
        self.command('switch-apply', '--session', session, '--version', switch['version'], '--revision', switch['revision'])
        output = self.command('slot-run', '--session', session, '--output-root', self.output)
        with ZipFile(output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
        result = self.command('package', '--root', self.root, '--order', legacy)
        with ZipFile(Path(result['zip_output']) / result['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
        report.unlink()
        self.assertEqual(self.command('status', '--session', session)['catalog']['version'], correct['version'])
        with patch.object(catalog_data, 'sha256', side_effect=FileNotFoundError):
            with self.assertRaisesRegex(image_zip.InputError, '重新导入'):
                catalog_data.mapping_for(Sessions(self.workspace).catalog(correct['version']), 'ME123')
        self.assertTrue(Path(output['zip_files'][0]).is_file())

    def test_activated_old_generic_column_can_be_verified_against_identical_child_values(self):
        source = self.base / 'old-equal-columns.csv'
        source.write_text('Seller SKU,ASIN,Child ASIN\nME123-Red-S,B000000091,B000000091\n', encoding='utf8')
        reports = Reports(Sessions(self.workspace))
        with patch.multiple(catalog_data, CLEANER_SCHEMA=4, ASIN_HEADERS=catalog_data.ASIN_HEADERS - {'childasin'}):
            with patch.object(catalog_data, 'require_child_asin_header'):
                old = reports.preview(source)
                reports.apply(old['preview_id'])
        self.assertEqual(old['asin_column'], 1)
        session = self.open_session('Red')
        for command in ('run', 'slot-run'):
            with self.subTest(command=command):
                result = self.command(command, '--session', session, '--output-root', self.output)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

    def test_incremental_keeps_the_proven_old_workbook_sheet_for_inherited_rows(self):
        source = self.base / 'old-sheets.xlsx'
        book = Workbook()
        book.active.title = 'Other'
        book.active.append(('SKU', 'ASIN'))
        book.active.append(('ME123-Red-S', 'B000000081'))
        chosen = book.create_sheet('Chosen')
        chosen.append(('SKU', 'ASIN'))
        chosen.append(('ME123-Red-S', 'B000000091'))
        chosen.append(('ME456-Red-S', 'B000000092'))
        book.save(source)
        reports = Reports(Sessions(self.workspace))
        with patch.object(catalog_data, 'CLEANER_SCHEMA', 4):
            old = reports.preview(source, sheet='Chosen')
            reports.apply(old['preview_id'])
        _, snapshot = catalog_data.current_catalog(self.workspace)
        before = snapshot.read_bytes()
        delta = self.base / 'unrelated-update.tsv'
        delta.write_text('SKU\tASIN\nME456-Red-S\tB000000093\n', encoding='utf8')
        updated = self.command('catalog', '--incremental', '--source', delta)
        self.assertEqual(updated['changes'], {'added': 0, 'removed': 0, 'changed': 1})
        session = self.open_session('Red')
        for command in ('run', 'slot-run'):
            with self.subTest(command=command):
                result = self.command(command, '--session', session, '--output-root', self.output)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
        self.assertEqual(snapshot.read_bytes(), before)

    def test_catalog_switch_cannot_relabel_an_explicit_distinct_case_variant(self):
        report = self.report_preview('two-products', [
            ('ME123-Red-S', 'B000000001'), ('me123-Red-S', 'B000000002'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        old = self.command('confirm-product', '--session', session, '--sku', 'ME123')
        next_report = self.report_preview('one-product', [('me123-Red-S', 'B000000002')])
        self.command('report-apply', '--preview-id', next_report['preview_id'])
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        for command, extra in (('switch-preview', []), ('switch-apply',
                ['--version', next_report['version'], '--revision', old['revision']])):
            self.assertIn('精确款号 ME123', self.command(command, '--session', session, *extra, expect=2)['error'])
        self.assertEqual(draft.read_bytes(), before)
        result = self.command('slot-run', '--session', session, '--output-root', self.output)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.MAIN.jpg'])

    def test_quoted_empty_txt_record_does_not_hide_the_tab_header(self):
        report = self.base / 'tab-export.txt'
        report.write_text('""\n" "\t""\nSKU\tASIN\nME123-Red-S\tB000000001\n', encoding='utf8')
        preview = self.command('report-preview', '--source', report)
        self.assertEqual(preview['headers'], ['SKU', 'ASIN'])
        self.assertFalse(preview['needs_columns'])
        self.command('report-apply', '--preview-id', preview['preview_id'])
        result = self.command('catalog', '--incremental', '--source', report)
        self.assertEqual(result['changes'], {'added': 0, 'removed': 0, 'changed': 0})
        self.assertEqual(catalog_data.current_catalog(self.workspace)[0]['records'][0]['source_row'], 4)

    def test_duplicate_json_color_cannot_silently_override_its_asin(self):
        report = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'duplicate.json'
        mapping.write_text('{"Red":["B000000001"],"Red":["B000000002"]}', encoding='utf8')
        for command in ('run', 'slot-run'):
            with self.subTest(command=command):
                result = self.command(command, '--session', session, '--output-root', self.output,
                                      '--mapping', mapping, expect=2)
                self.assertIn('颜色重复：Red', result['error'])
        self.assertFalse(list(self.output.iterdir()))

    def test_short_color_modifier_stays_distinct_in_reports_and_temporary_workbooks(self):
        variants = [
            ('ME123-Blue-S', 'B000000001'), ('ME123-Dk-Blue-S', 'B000000002'),
            ('ME123-X1-Blue-M', 'B000000003'), ('ME123-AB-Red-S', 'B000000004'),
        ]
        report = self.report_preview('named-modifiers', variants)
        self.command('report-apply', '--preview-id', report['preview_id'])
        product = catalog_data.current_catalog(self.workspace)[0]['products']['ME123']
        self.assertEqual(product['colors'], {
            'Blue': ['B000000001', 'B000000003'], 'Dk-Blue': ['B000000002'], 'Red': ['B000000004'],
        })
        for name in ('Blue-1.jpg', 'Dk-Blue-1.jpg', 'Red-1.jpg'):
            Image.new('RGB', (7, 5), 'navy').save(self.root / name)
        session = self.command('open', '--root', self.root)['session_id']
        mapping = self.base / 'temporary-colors.xlsx'
        book = Workbook()
        book.active.append(('SKU', 'ASIN'))
        for entry in variants:
            book.active.append(entry)
        book.save(mapping)

        for command, extra in (('run', ['--mapping', mapping]), ('slot-run', [])):
            with self.subTest(command=command):
                result = self.command(command, '--session', session, '--color', 'Dk-Blue',
                                      '--output-root', self.output, *extra)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000002.MAIN.jpg'])

        ambiguous = self.report_preview('uncertain-variant', [
            ('ME123-Blue-S', 'B000000001'), ('ME123-AB-Blue-M', 'B000000006'), ('ME123-Red-S', 'B000000004'),
        ])
        self.assertTrue(any('ambiguous_color_variant' in item['reasons'] for item in ambiguous['issue_details']))
        self.command('report-apply', '--preview-id', ambiguous['preview_id'])
        active = self.command('open', '--root', self.root)['session_id']
        refused = self.command('slot-run', '--session', active, '--color', 'Blue', '--output-root', self.output, expect=2)
        self.assertIn('短前缀', refused['error'])
        book.active.append(('ME123-CD-Blue-L', 'B000000007'))
        book.save(mapping)
        refused = self.command('slot-run', '--session', session, '--color', 'Blue', '--output-root', self.output,
                               '--mapping', mapping, expect=2)
        self.assertIn('短前缀与颜色有歧义', refused['error'])

    def test_older_collapsed_color_is_rejected_and_ambiguous_incremental_keeps_active_version(self):
        source = self.base / 'old-colors.tsv'
        source.write_text('SKU\tASIN\nME123-Blue-S\tB000000001\nME123-Dk-Blue-M\tB000000002\n', encoding='utf8')
        sku_color = catalog_data.sku_color
        reports = Reports(Sessions(self.workspace))
        with patch.multiple(catalog_data, CLEANER_SCHEMA=5,
                            sku_color=lambda sku, product: sku_color(sku, product).removeprefix('Dk-')):
            old = reports.preview(source)
            reports.apply(old['preview_id'])
        session = self.open_session('Blue')
        refused = self.command('slot-run', '--session', session, '--output-root', self.output, expect=2)
        self.assertIn('旧颜色已变化', refused['error'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()
        delta = self.base / 'delta.tsv'
        delta.write_text('SKU\tASIN\nME123-AB-Blue-M\tB000000003\n', encoding='utf8')
        result = self.command('catalog', '--incremental', '--source', delta, expect=2)
        self.assertIn('没有可用的款号颜色映射', result['error'])
        self.assertEqual(pointer.read_bytes(), before)

    def test_english_child_asin_requires_a_choice_alongside_generic_asin(self):
        source = self.base / 'parent-and-child.csv'
        source.write_text('Seller SKU,ASIN,Child ASIN\nME123-Red-S,B000000081,B000000091\n', encoding='utf8')
        with patch.multiple(catalog_data, CLEANER_SCHEMA=4,
                            ASIN_HEADERS=catalog_data.ASIN_HEADERS - {'childasin'}):
            with patch.object(catalog_data, 'require_child_asin_header'):
                old = Reports(Sessions(self.workspace)).preview(source)
        self.assertEqual(old['asin_column'], 1)
        self.assertIn('重新预览', self.command('report-apply', '--preview-id', old['preview_id'], expect=2)['error'])
        self.assertTrue(self.command('report-preview', '--source', source)['needs_columns'])
        self.assertIn('report-preview', self.command('catalog', '--source', source, expect=2)['error'])

        chosen = self.command('report-preview', '--source', source, '--asin-column', 2)
        self.command('report-apply', '--preview-id', chosen['preview_id'])
        session = self.open_session('Red')
        output = self.command('slot-run', '--session', session, '--output-root', self.output)
        with ZipFile(output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

        source.write_text('Seller SKU,Child ASIN\nME123-Red-S,B000000091\n', encoding='utf8')
        self.assertEqual(self.command('report-preview', '--source', source)['asin_column'], 1)

    def test_blank_and_header_only_excel_sheets_expose_other_worksheet_choices(self):
        source = self.base / 'multisheet.xlsx'
        book = Workbook()
        book.active.title = 'Blank'
        book.create_sheet('Header Only').append(('SKU', 'ASIN'))
        report = book.create_sheet('Report')
        report.append(('SKU', 'ASIN'))
        report.append(('ME123-Red-S', 'B000000001'))
        book.save(source)

        for chosen, args in (('Blank', ()), ('Header Only', ('--sheet', 'Header Only'))):
            with self.subTest(sheet=chosen):
                preview = self.command('report-preview', '--source', source, *args)
                self.assertEqual(preview['sheet'], chosen)
                self.assertEqual(preview['sheets'], ['Blank', 'Header Only', 'Report'])
                self.assertTrue(preview['needs_columns'])
                self.assertTrue(preview['empty_sheet'])
                self.assertIn('没有数据行', preview['message'])
                self.assertNotIn('preview_id', preview)
        invalid = self.command('report-preview', '--source', source, '--sheet', 'Missing', expect=2)
        self.assertIn('工作表不存在', invalid['error'])
        valid = self.command('report-preview', '--source', source, '--sheet', 'Report')
        self.assertEqual(valid['usable_mappings'], 1)
        self.command('report-apply', '--preview-id', valid['preview_id'])

    def test_invalid_excel_rows_keep_sheet_and_column_choices_without_arming_apply(self):
        source = self.base / 'reviewable-invalid.xlsx'
        book = Workbook()
        book.active.title = 'Wrong Data'
        book.active.append(('SKU', 'ASIN', 'Notes'))
        book.active.append(('not a seller SKU', 'not an ASIN', 'wrong dataset'))
        notes = book.create_sheet('Notes Only')
        notes.append(('SKU', 'ASIN', 'Notes'))
        notes.append(('', '', 'just a note'))
        corrected = book.create_sheet('Report')
        corrected.append(('SKU', 'ASIN'))
        corrected.append(('ME123-Red-S', 'B000000001'))
        book.save(source)

        for args, chosen, reason in (((), 'Wrong Data', '未识别到款号与颜色'),
                                     (('--sheet', 'Notes Only'), 'Notes Only', '报告没有数据行')):
            with self.subTest(sheet=chosen):
                result = self.command('report-preview', '--source', source, *args)
                self.assertEqual(result['sheets'], ['Wrong Data', 'Notes Only', 'Report'])
                self.assertEqual(result['sheet'], chosen)
                self.assertEqual(result['headers'], ['SKU', 'ASIN', 'Notes'])
                self.assertEqual((result['sku_column'], result['asin_column']), (0, 1))
                self.assertTrue(result['needs_columns'])
                self.assertIn(reason, result['message'])
                self.assertNotIn('preview_id', result)
        valid = self.command('report-preview', '--source', source, '--sheet', 'Report')
        self.assertEqual(valid['usable_mappings'], 1)
        self.assertEqual(self.command('report-apply', '--preview-id', valid['preview_id'])['sheet'], 'Report')

    def test_switch_apply_requires_the_explicit_preview_version(self):
        valid = self.report_preview('previous', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        session = self.open_session('Red')
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        replacement = self.report_preview('replacement', [('ME123-Red-S', 'B000000002')])
        self.command('report-apply', '--preview-id', replacement['preview_id'])

        preview = self.command('switch-preview', '--session', session)
        self.assertEqual(preview['version'], replacement['version'])
        args = ('--session', session, '--revision', preview['revision'])
        failed = self.command('switch-apply', *args, expect=2)
        self.assertIn('必须指定预览返回的数据版本', failed['error'])
        self.assertEqual(draft.read_bytes(), before)
        result = self.command('switch-apply', *args, '--version', preview['version'])
        self.assertEqual(result['catalog_version'], replacement['version'])

    def test_damaged_xlsx_yields_structured_errors_in_reports_and_temporary_mappings(self):
        valid = self.report_preview('previous', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()
        session = self.open_session('Red')
        empty_zip = self.base / 'truncated.xlsx'
        empty_zip.write_bytes(b'PK\x03\x04not a complete zip')
        source = self.base / 'valid.xlsx'
        book = Workbook()
        book.active.append(('SKU', 'ASIN'))
        book.active.append(('ME123-Red-S', 'B000000001'))
        book.save(source)
        bad_sheet = self.base / 'broken-sheet.xlsx'
        with ZipFile(source) as original, ZipFile(bad_sheet, 'w', ZIP_DEFLATED) as damaged:
            for member in original.namelist():
                content = original.read(member)
                if member == 'xl/worksheets/sheet1.xml':
                    content = content.replace(b'</sheetData>', b'<broken>')
                damaged.writestr(member, content)

        routes = [('report-preview', '--source'), ('catalog', '--source'),
                  ('preview', '--mapping', '--session', session, '--output-root', self.output),
                  ('slot-preview', '--mapping', '--session', session, '--output-root', self.output)]
        for workbook in (empty_zip, bad_sheet):
            for route, file_flag, *args in routes:
                with self.subTest(workbook=workbook.name, route=route):
                    result = self.command(route, file_flag, workbook, *args, expect=2)
                    self.assertEqual(result['status'], 'failed')
                    self.assertIn(f'无法读取 XLSX 文件「{workbook.name}」', result['error'])
                    self.assertIn('重新另存', result['error'])
        self.assertEqual(pointer.read_bytes(), before)
        self.assertFalse(list(self.output.iterdir()))

    def test_invalid_incremental_does_not_replace_the_active_mapping(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()

        source = self.base / 'invalid.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\t\n', encoding='utf8')
        failed = self.command('catalog', '--incremental', '--source', source, expect=2)
        self.assertIn('原有效报告保留', failed['error'])
        self.assertEqual(pointer.read_bytes(), before)
        self.assertEqual(self.command('status')['catalog']['products']['ME123']['colors'], {'Red': ['B000000001']})

    def test_incremental_needs_a_usable_incoming_color_to_activate(self):
        valid = self.report_preview('valid', [
            ('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002'),
            ('ME123-Green-S', 'B000000003'), ('ME456-Red-S', 'B000000004'),
        ])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        snapshots = self.workspace / 'catalogs'
        before = pointer.read_bytes()
        saved = {file: file.read_bytes() for file in snapshots.rglob('*') if file.is_file()}
        versions = set(snapshots.iterdir())
        source = self.base / 'conflicting-increment.tsv'

        for rows in (
            [('ME123-Red-S', 'B000000005'), ('ME123-Blue-S', 'B000000005')],
            [('ME123-Red-S', 'B000000002')],
        ):
            with self.subTest(rows=rows):
                with source.open('w', encoding='utf8', newline='') as stream:
                    csv.writer(stream, delimiter='\t').writerows([('SKU', 'ASIN'), *rows])
                failed = self.command('catalog', '--incremental', '--source', source, expect=2)
                self.assertIn('增量报告没有可用的款号颜色映射', failed['error'])
                self.assertEqual(pointer.read_bytes(), before)
                self.assertEqual(set(snapshots.iterdir()), versions)
                self.assertEqual({file: file.read_bytes() for file in snapshots.rglob('*') if file.is_file()}, saved)
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['products']['ME123']['colors'],
                         {'Red': ['B000000001'], 'Blue': ['B000000002'], 'Green': ['B000000003']})

    def test_incremental_allows_partly_valid_incoming_canonical_colors(self):
        valid = self.report_preview('valid', [
            ('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002'),
            ('ME123-Green-S', 'B000000003'), ('ME456-Red-S', 'B000000004'),
        ])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        source = self.base / 'partly-valid-increment.tsv'
        with source.open('w', encoding='utf8', newline='') as stream:
            csv.writer(stream, delimiter='\t').writerows([
                ('SKU', 'ASIN'), ('ME123-Red-S', 'B000000005'), ('ME123-Blue-S', 'B000000005'),
                ('ME123-green-M', 'B000000006'),
            ])

        imported = self.command('catalog', '--incremental', '--source', source)
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['version'], imported['version'])
        self.assertTrue(catalog['products']['ME123']['blocked'])
        self.assertEqual(catalog['products']['ME123']['colors']['Green'], ['B000000003', 'B000000006'])
        self.assertEqual(catalog['products']['ME456']['colors'], {'Red': ['B000000004']})

    def test_incremental_chooses_exact_columns_instead_of_combining_aliases_by_row(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()
        source = self.base / 'aliases.tsv'
        source.write_text('seller-sku\tSKU\tasin1\tASIN\tparent-ASIN\n'
                          'ME123-Red-S\tME123-Blue-S\tB000000003\tB000000005\tB000000008\n'
                          '\tME123-Green-S\t\tB000000004\tB000000008\n', encoding='utf8')
        args = ('catalog', '--incremental', '--source', source)
        for flags, message in (((), '--sku-column'), (('--sku-column', 1), '--asin-column'),
                               (('--sku-column', 1, '--asin-column', 4), '不能选择父 ASIN')):
            with self.subTest(flags=flags):
                refused = self.command(*args, *flags, expect=2)
                self.assertIn(message, refused['error'])
                self.assertEqual(pointer.read_bytes(), before)

        result = self.command(*args, '--sku-column', 0, '--asin-column', 2)
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['source']['selection'], {'sheet': None, 'sku_column': 0, 'asin_column': 2})
        self.assertEqual(catalog['products']['ME123']['colors'], {'Red': ['B000000003'], 'Blue': ['B000000002']})
        pointer.write_bytes(before)
        alternate = self.command(*args, '--sku-column', 1, '--asin-column', 3)
        self.assertNotEqual(alternate['version'], result['version'])
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['products']['ME123']['colors'],
                         {'Red': ['B000000001'], 'Blue': ['B000000005'], 'Green': ['B000000004']})

    def test_incremental_excel_accepts_a_named_sheet_and_shared_header_aliases(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        source = self.base / 'sheets.xlsx'
        book = Workbook()
        book.active.title = 'Other'
        book.active.append(('SKU', 'ASIN'))
        book.active.append(('ME123-Red-S', 'B000000008'))
        report = book.create_sheet('Changes')
        report.append(('子体ASIN', '卖家编码'))
        report.append(('B000000009', 'ME123-Red-S'))
        book.save(source)
        args = ('catalog', '--incremental', '--source', source)
        self.assertIn('工作表不存在', self.command(*args, '--sheet', 'Missing', expect=2)['error'])
        result = self.command(*args, '--sheet', 'Changes')
        self.assertEqual(result['selection'], {'sheet': 'Changes', 'sku_column': 1, 'asin_column': 0})
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['products']['ME123']['colors'], {'Red': ['B000000009']})

    def test_incremental_retains_valid_old_rows_and_reports_invalid_changes(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        source = self.base / 'mixed.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000003\nME123-Red-S\t\n'
                          'ME123-Red-M\tinvalid\nME123-Blue-S\tB000000004\n', encoding='utf8')
        imported = self.command('catalog', '--incremental', '--source', source)
        self.assertEqual(imported['changes'], {'added': 0, 'removed': 0, 'changed': 1})
        self.assertGreater(imported['issues'], 0)
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['products']['ME123']['colors'], {'Red': ['B000000001'], 'Blue': ['B000000004']})
        self.assertFalse(catalog['products']['ME123']['blocked'])
        self.assertIn('ME123-Red-M', [issue['seller_sku'] for issue in catalog['issues']])

    def test_catalog_rejects_an_index_without_safe_mappings_before_activation(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()
        source = self.base / 'conflict.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000001\nME123-Blue-S\tB000000001\n', encoding='utf8')
        for flags in ((), ('--incremental',)):
            with self.subTest(flags=flags):
                failed = self.command('catalog', '--source', source, *flags, expect=2)
                self.assertIn('没有可用的款号颜色映射', failed['error'])
                self.assertEqual(pointer.read_bytes(), before)

    def test_report_with_no_safe_color_retains_original_active_catalog(self):
        valid = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.assertEqual(valid['usable_mappings'], 1)
        self.command('report-apply', '--preview-id', valid['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()

        conflict = self.report_preview('conflict', [('ME123-Red-S', 'B000000002'),
                                                    ('ME123-Blue-S', ' b000000002 ')])
        self.assertEqual(conflict['usable'], 2)
        self.assertEqual(conflict['usable_mappings'], 0)
        self.assertIn('B000000002', conflict['conflict_details']['ME123'][0])
        rejected = self.command('report-apply', '--preview-id', conflict['preview_id'], expect=2)
        self.assertIn('没有可用的款号颜色映射', rejected['error'])
        self.assertEqual(pointer.read_bytes(), before)
        self.assertEqual(self.command('status')['catalog']['version'], valid['version'])

    def test_partially_conflicted_report_still_allows_clean_color(self):
        report = self.report_preview('partially-conflicted', [
            ('ME123-Red-S', 'B000000002'), ('ME123-Blue-S', ' b000000002 '), ('ME123-Green-S', 'B000000003'),
        ])
        self.assertEqual(report['usable_mappings'], 1)
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red', 'Blue', 'Green')

        for color in ('Red', 'Blue'):
            blocked = self.command('slot-preview', '--session', session, '--color', color,
                                   '--slot', 'MAIN', '--output-root', self.output, expect=2)
            self.assertIn('范围外颜色', blocked['error'])
        green = self.command('slot-preview', '--session', session, '--color', 'Green',
                             '--slot', 'MAIN', '--output-root', self.output)
        self.assertEqual([entry['asin'] for entry in green['entries']], ['B000000003'])

    def test_conflicted_seller_sku_cannot_resolve_to_another_product_by_casefold(self):
        report = self.report_preview('conflicted-sku-case', [
            ('ME42-Red-M', 'B000000001'), ('ME42-Red-M', 'B000000002'),
            ('me42-Red-M', 'B000000003'), ('ME43-Red-M', 'B000000004'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()

        for sku in ('ME42-Red-M', 'Me42-Red-M'):
            with self.subTest(sku=sku):
                rejected = self.command('confirm-product', '--session', session, '--sku', sku, expect=2)
                self.assertIn('冲突', rejected['error'])
                self.assertEqual(draft.read_bytes(), before)

        confirmed = self.command('confirm-product', '--session', session, '--sku', 'me42-Red-M')
        self.assertEqual(confirmed['product'], 'me42')
        plan = self.command('slot-preview', '--session', session, '--slot', 'MAIN', '--output-root', self.output)
        self.assertEqual([entry['asin'] for entry in plan['entries']], ['B000000003'])
        other = self.command('confirm-product', '--session', session, '--sku', 'me43-RED-m')
        self.assertEqual(other['product'], 'ME43')

    @unittest.skipUnless(which('node'), 'requires Node for the standalone page script')
    def test_legacy_page_rejects_conflicted_seller_sku_and_ambiguous_fallback(self):
        report = self.report_preview('legacy-page-conflicts', [
            ('ME42-Red-M', 'B000000001'), ('ME42-Red-M', 'B000000002'),
            ('me42-Red-M', 'B000000003'), ('ME43-Red-M', 'B000000004'),
            ('ME44-Straße-M', 'B000000005'), ('ME44-Straße-M', 'B000000006'),
            ('me44-STRASSE-M', 'B000000007'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        page = self.base / 'legacy page.html'
        self.command('page', '--output', page)
        script = '''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const textContent = html.split('<script type="application/json" id="catalog-data">')[1].split('</script>')[0];
const app = html.split('<script id="order-app">')[1].split('function applyProduct')[0];
const resolve = vm.runInNewContext(app + 'resolve', {
    document: {getElementById(id) { return id === 'catalog-data' ? {textContent} : null; }}
});
assert.equal(resolve('ME42-Red-M'), null);
assert.equal(resolve('Me42-Red-M'), null);
assert.equal(resolve('me42-Red-M'), 'me42');
assert.equal(resolve('me43-RED-m'), 'ME43');
assert.equal(resolve('ME42'), 'ME42');
assert.equal(resolve('ME44-STRASSE-m'), null);
assert.equal(resolve('me44-STRASSE-M'), 'me44');
'''
        result = subprocess.run([which('node'), '-e', script, str(page)], capture_output=True,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_full_catalog_reactivation_reports_diff_against_the_active_version(self):
        first, second = self.base / 'original.tsv', self.base / 'updated.tsv'
        for path, rows in (
            (first, [('ME123-Red-S', 'B000000001'), ('ME123-Green-S', 'B000000002')]),
            (second, [('ME123-Red-S', 'B000000003'), ('ME123-Blue-S', 'B000000004'),
                      ('ME123-Pink-S', 'B000000005')]),
        ):
            with path.open('w', encoding='utf8', newline='') as stream:
                csv.writer(stream, delimiter='\t').writerows([('SKU', 'ASIN'), *rows])

        initial = self.command('catalog', '--source', first)
        self.assertEqual(initial['changes'], {'added': 2, 'removed': 0, 'changed': 0})
        snapshot = Path(initial['output'])
        immutable = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in snapshot.iterdir()}
        switched = self.command('catalog', '--source', second)
        self.assertEqual(switched['changes'], {'added': 2, 'removed': 1, 'changed': 1})

        restored = self.command('catalog', '--source', first)
        self.assertEqual(restored['version'], initial['version'])
        self.assertEqual(restored['changes'], {'added': 1, 'removed': 2, 'changed': 1})
        self.assertEqual(catalog_data.current_catalog(self.workspace)[0]['version'], initial['version'])
        repeated = self.command('catalog', '--source', first)
        self.assertEqual(repeated['changes'], {'added': 0, 'removed': 0, 'changed': 0})
        self.assertEqual({path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in snapshot.iterdir()},
                         immutable)

    def test_manual_mapping_checks_duplicates_against_unmatched_colors(self):
        report = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'temporary.json'
        mapping.write_text(json.dumps({'Red': ['B000000002'], 'Blue': ' b000000002 '}), encoding='utf8')

        arguments = ('--session', session, '--action', 'package', '--mapping', mapping,
                     '--output-root', self.output)
        for options in ((), ('--color', 'Red')):
            rejected = self.command('preview', *arguments, *options, expect=2)
            self.assertIn('所选 ASIN 同时对应', rejected['error'])

        mapping.write_text(json.dumps({
            'Red': ['B000000002', ' b000000002 '],
            'Blue': ['B000000009'],
            'Green': [' b000000009 '],
            'Yellow': {'malformed': True},
        }), encoding='utf8')
        plan = self.command('preview', *arguments)
        self.assertEqual(plan['asin_by_color'], {'Red': ['B000000002']})

    def test_temporary_excel_names_the_draft_product_in_both_output_routes(self):
        report = self.report_preview('two-products', [
            ('ME123-Red-S', 'B000000001'), ('ME124-Red-S', 'B000000002'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        self.command('confirm-product', '--session', session, '--sku', 'ME123')
        mapping = self.base / 'temporary.xlsx'
        book = Workbook()
        for row in ('SKU', 'ASIN'), ('ME123-Red-S', 'B000000081'), ('ME124-Red-S', 'B000000091'):
            book.active.append(row)
        book.save(mapping)
        arguments = ('--session', session, '--mapping', mapping, '--output-root', self.output)

        for preview_name, run_name in (('preview', 'run'), ('slot-preview', 'slot-run')):
            with self.subTest(preview=preview_name):
                stopped = self.command(preview_name, *arguments, '--sku', 'ME124-Red-S', expect=2)
                self.assertIn('临时 Excel 映射的款号与当前草稿不同', stopped['error'])
                plan = self.command(preview_name, *arguments, '--sku', ' me123-red-s ')
                task = self.command(run_name, '--preview-id', plan['preview_id'])
                self.assertEqual(task['product'], 'ME123')
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000081.MAIN.jpg'])

    def test_confirming_product_after_first_import_pins_that_report(self):
        session = self.open_session('Red')
        report = self.report_preview('first', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        confirmed = self.command('confirm-product', '--session', session, '--sku', 'ME123')
        self.assertEqual(confirmed['catalog_version'], report['version'])

        ordinary = self.command('preview', '--session', session, '--output-root', self.output)
        slots = self.command('slot-preview', '--session', session, '--output-root', self.output)
        self.assertEqual(ordinary['asin_by_color'], {'Red': ['B000000001']})
        self.assertEqual([entry['asin'] for entry in slots['entries']], ['B000000001'])

    def test_excel_filters_other_exact_products_when_report_case_is_ambiguous(self):
        report = self.report_preview('case-collision', [
            ('ME123-Red-S', 'B000000001'), ('me123-Red-S', 'B000000002'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'case-sensitive.xlsx'
        book = Workbook()
        for row in ('SKU', 'ASIN'), ('ME123-Red-S', 'B000000081'), ('me123-Red-S', 'B000000091'):
            book.active.append(row)
        book.save(mapping)
        for route in ('run', 'slot-run'):
            with self.subTest(route=route):
                task = self.command(route, '--session', session, '--mapping', mapping, '--output-root', self.output)
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000081.MAIN.jpg'])

    def test_excel_detects_case_ambiguity_present_only_in_workbook(self):
        report = self.report_preview('report-single-case', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'workbook-case-collision.xlsx'
        book = Workbook()
        for row in ('SKU', 'ASIN'), ('ME123-Red-S', 'B000000081'), ('me123-Red-S', 'B000000091'):
            book.active.append(row)
        book.save(mapping)
        options = ('--session', session, '--mapping', mapping, '--output-root', self.output)
        plan = self.command('slot-preview', *options)
        task = self.command('slot-run', '--preview-id', plan['preview_id'])
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000081.MAIN.jpg'])
        self.assertEqual(self.command('preview', *options)['asin_by_color'], {'Red': ['B000000081']})

        book.active.delete_rows(2)
        book.save(mapping)
        self.assertEqual(self.command('slot-preview', *options)['entries'][0]['asin'], 'B000000091')

    def test_explicit_temporary_excel_sheet_is_frozen_for_both_output_routes(self):
        report = self.report_preview('default', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'multi-sheet.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        old_sheet = book.active
        old_sheet.title = 'Old'
        old_sheet.append(('SKU', 'ASIN'))
        old_sheet.append(('ME123-Red-S', 'B000000081'))
        current_sheet = book.create_sheet('Current')
        current_sheet.append(('SKU', 'ASIN', 'Child ASIN'))
        current_sheet.append(('ME123-Red-S', 'B000000099', 'B000000091'))
        book.save(mapping)

        options = ('--session', session, '--mapping', mapping, '--output-root', self.output)
        for preview, run in (('slot-preview', 'slot-run'), ('preview', 'run')):
            with self.subTest(preview=preview):
                self.assertIn('Missing', self.command(preview, *options, '--sheet', 'Missing', expect=2)['error'])
                plan = self.command(preview, *options, '--sheet', 'Current')
                self.assertEqual(plan['mapping_sheet'], 'Current')
                pipeline = Pipeline(Sessions(self.workspace))
                if preview == 'slot-preview':
                    restored = pipeline.exports.from_manifest(pipeline.exports.manifest(plan))
                    self.assertEqual(restored['mapping_sheet'], 'Current')
                pipeline.validate_previous_mapping({**plan, 'output_preview_revision': 1},
                                                   pipeline.sessions.load(session))
                task = self.command(run, '--preview-id', plan['preview_id'])
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
        self.assertIn('--sheet', self.command('slot-preview', '--session', session, '--sheet', 'Current', expect=2)['error'])
        current_sheet['D1'] = '子 ASIN'
        current_sheet['D2'] = 'B000000092'
        book.save(mapping)
        self.assertIn('多个子 ASIN 列', self.command('slot-preview', *options, '--sheet', 'Current', expect=2)['error'])

    def test_unexecuted_old_output_ids_require_new_preview_even_if_hashes_agree(self):
        report = self.report_preview('known-punctuation', [
            ('ME123-BlueGreen-S', 'B000000012'), ('ME123-Blue-Green-S', 'B000000011'), ('ME123-Red-S', 'B000000013'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        Image.new('RGB', (7, 5), 'blue').save(self.root / 'BlueGreen-1.jpg')
        session = self.command('open', '--root', self.root, scripts=OLD_SCRIPTS)['session_id']
        mapping = self.base / 'cross-label.json'
        mapping.write_text(json.dumps({'Blue-Green': ['B000000011']}), encoding='utf8')
        for preview, run in (('preview', 'run'), ('slot-preview', 'slot-run')):
            options = ('--session', session, '--mapping', mapping, '--output-root', self.output)
            old = self.command(preview, *options, '--color', 'BlueGreen', scripts=OLD_SCRIPTS)
            refused = self.command(run, '--preview-id', old['preview_id'], expect=2)
            self.assertIn('旧版本的输出预览尚未执行', refused['error'])
        self.assertFalse(list(self.output.iterdir()))

    def test_older_failed_retries_validate_frozen_colors_before_output(self):
        report = self.report_preview('known-punctuation', [
            ('ME123-BlueGreen-S', 'B000000012'), ('ME123-Blue-Green-S', 'B000000011'), ('ME123-Red-S', 'B000000013'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        photo = self.root / 'BlueGreen-1.jpg'
        Image.new('RGB', (7, 5), 'blue').save(photo)
        content = photo.read_bytes()
        session = self.command('open', '--root', self.root, scripts=OLD_SCRIPTS)['session_id']
        for preview, writer in (('preview', 'archive_stage.write_batch'), ('slot-preview', 'image_zip.write_archives')):
            with self.subTest(route=preview):
                wrong = self.base / (preview + '-wrong.json')
                wrong.write_text(json.dumps({'Blue-Green': ['B000000011']}), encoding='utf8')
                old = self.command(preview, '--session', session, '--output-root', self.output, '--mapping', wrong,
                                   scripts=OLD_SCRIPTS)
                failed = self.fail_with_old_engine(old, writer)
                refused = self.command('retry', '--task', failed['task_id'], expect=2)
                self.assertIn('旧批次的 ASIN 映射无法核验', refused['error'])
                self.assertFalse(Path(old['delivery_root']).exists())
                self.assertEqual(photo.read_bytes(), content)

                correct = self.base / (preview + '-exact.json')
                correct.write_text(json.dumps({'BlueGreen': ['B000000012']}), encoding='utf8')
                safe = self.command(preview, '--session', session, '--output-root', self.output, '--mapping', correct,
                                    scripts=OLD_SCRIPTS)
                safe_failed = self.fail_with_old_engine(safe, writer)
                retried = self.command('retry', '--task', safe_failed['task_id'])
                with ZipFile(retried['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000012.MAIN.jpg'])
                    self.assertEqual(archive.read(archive.namelist()[0]), content)

    def test_old_slot_manifest_uses_only_unchanged_pinned_targets(self):
        report = self.report_preview('report', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        pipeline = Pipeline(Sessions(self.workspace))
        options = ('--session', session, '--output-root', self.output)
        old = self.command('slot-preview', *options, scripts=OLD_SCRIPTS)
        manifest = self.base / 'old-v5.json'
        manifest.write_text(json.dumps(pipeline.exports.manifest(old)), encoding='utf8')
        migrated = self.command('slot-run', '--order', manifest)
        with ZipFile(migrated['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.MAIN.jpg'])

        older_executed = self.command('slot-run', '--preview-id', old['preview_id'], scripts=OLD_SCRIPTS)
        repeated = self.command('slot-run', '--preview-id', old['preview_id'])
        self.assertEqual(repeated['task_id'], older_executed['task_id'])
        self.assertEqual(repeated['zip_files'], older_executed['zip_files'])

        mapping = self.base / 'manual-old.json'
        mapping.write_text(json.dumps({'Red': ['B000000091']}), encoding='utf8')
        temporary = self.command('slot-preview', *options, '--mapping', mapping, scripts=OLD_SCRIPTS)
        manifest.write_text(json.dumps(pipeline.exports.manifest(temporary)), encoding='utf8')
        refused = self.command('slot-run', '--order', manifest, expect=2)
        self.assertIn('旧版确认单使用临时映射', refused['error'])

    def test_cli_never_persists_a_preview_if_mapping_changes_while_being_read(self):
        report = self.report_preview('valid', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'temporary.json'
        read = image_zip.read_mapping

        def exchange(*args, **kwargs):
            result = read(*args, **kwargs)
            mapping.write_text(json.dumps({'Red': ['B000000002']}), encoding='utf8')
            return result

        for route in ('preview', 'slot-preview'):
            with self.subTest(route=route):
                mapping.write_text(json.dumps({'Red': ['B000000001']}), encoding='utf8')
                cli = list(map(str, ('workflow_v34.py', route, '--workspace', self.workspace, '--session', session,
                                     '--mapping', mapping, '--output-root', self.output)))
                stdout = StringIO()
                with patch.object(sys, 'argv', cli), patch.object(image_zip, 'read_mapping', exchange), redirect_stdout(stdout):
                    self.assertEqual(workflow_main(), 2, stdout.getvalue())
                self.assertIn('读取期间临时映射已变化', json.loads(stdout.getvalue())['error'])
                self.assertFalse(list((self.workspace / 'previews-v3').glob('*.json')))
                self.assertFalse(list(self.output.iterdir()))

    def test_temporary_mapping_of_a_known_punctuation_variant_must_name_it_exactly(self):
        report = self.report_preview('punctuation-conflict', [
            ('ME123-Blue-Green-S', 'B000000011'), ('ME123-BlueGreen-S', 'B000000012'),
            ('ME123-Red-S', 'B000000013'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        Image.new('RGB', (7, 5), 'blue').save(self.root / 'Blue-Green-1.jpg')
        session = self.command('open', '--root', self.root)['session_id']
        mapping = self.base / 'temporary.json'
        arguments = ('--session', session, '--mapping', mapping, '--output-root', self.output)
        mapping.write_text(json.dumps({'BlueGreen': ['B000000012']}), encoding='utf8')
        for route in ('preview', 'slot-preview'):
            rejected = self.command(route, *arguments, expect=2)
            self.assertIn('临时映射的颜色存在标点冲突', rejected['error'])
        mapping.write_text(json.dumps({'Blue-Green': ['B000000011']}), encoding='utf8')
        self.assertEqual(self.command('preview', *arguments)['asin_by_color'], {'Blue-Green': ['B000000011']})
        self.assertEqual(self.command('slot-preview', *arguments)['entries'][0]['asin'], 'B000000011')

    def test_old_unbound_draft_fails_with_a_report_instruction(self):
        session = self.open_session('Red')
        report = self.report_preview('first', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        draft = self.workspace / 'sessions-v3' / session / 'session.json'
        state = json.loads(draft.read_text(encoding='utf8'))
        state['product'] = 'ME123'
        self.assertIsNone(state['catalog_version'])
        draft.write_text(json.dumps(state), encoding='utf8')
        for entry in ('preview', 'slot-preview'):
            refused = self.command(entry, '--session', session, '--output-root', self.output, expect=2)
            self.assertIn('为当前草稿选择商品报告', refused['error'])

    def test_retained_31_engine_also_verifies_legacy_retry_mapping(self):
        from session_v3 import identity

        if not (LEGACY_SCRIPTS / 'pipeline_v31.py').is_file():
            self.skipTest('Set IMAGE_ORDERER_310_SCRIPTS to the frozen 3.1.0 scripts directory')
        legacy_python = os.environ.get('IMAGE_ORDERER_310_PYTHON')
        if sys.version_info >= (3, 13) and not legacy_python:
            self.skipTest('Set IMAGE_ORDERER_310_PYTHON to the legacy engine’s Python 3.11 interpreter')
        report = self.base / 'legacy.tsv'
        report.write_text('seller-sku\tasin1\nME123-Blue-Green-S\tB000000011\n', encoding='utf8')
        code = '''
import json, pathlib, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
root, output, workspace, report = map(pathlib.Path, sys.argv[2:6])
import catalog_data
from pipeline_v31 import Pipeline
from session_v31 import Sessions
catalog_data.update_catalog(report, workspace)
sessions = Sessions(workspace)
draft = sessions.open_root(root)
draft['files'][0]['color'] = sys.argv[6]
sessions.persist(draft)
pipeline = Pipeline(sessions)
plan = pipeline.prepare(draft['session_id'], 'package', output_root=output)
with patch('image_zip.build', side_effect=OSError('synthetic output unavailable')):
    batch = pipeline.start(plan['preview_id'], background=False)
print(json.dumps(batch))
'''
        for color, expected in (('BlueGreen', 2), ('Blue-Green', 0)):
            with self.subTest(color=color):
                original = self.root if color == 'BlueGreen' else self.base / 'ME123-safe'
                original.mkdir(exist_ok=True)
                image = original / 'Blue-Green-1.png'
                Image.new('RGB', (7, 5), 'green').save(image)
                before = image.read_bytes()
                previous = subprocess.run(
                    [legacy_python or sys.executable, '-B', '-X', 'utf8', '-c', code, *map(str, (
                        LEGACY_SCRIPTS, original, self.output, self.workspace, report, color))],
                    capture_output=True, text=True, encoding='utf8', timeout=15)
                self.assertEqual(previous.returncode, 0, previous.stderr)
                batch = json.loads(previous.stdout)
                self.assertEqual((batch['version'], batch['status']), ('3.1.0', 'package-failed'), batch.get('error'))
                session_path = self.workspace / 'sessions-v3' / batch['session_id'] / 'session.json'
                row = json.loads(session_path.read_text(encoding='utf8'))['files'][0]
                current_identity = identity(Path(row['source_path']))
                recorded_identity = row['file_id']
                if sys.version_info >= (3, 13) and current_identity != recorded_identity:
                    # The independent edition starts new workspaces. A Windows
                    # volume ID read by Python 3.11 may have only 32 bits.
                    self.assertEqual(current_identity[0] & 0xffffffff, recorded_identity[0])
                    self.assertEqual(current_identity[1], recorded_identity[1])
                    denied = self.command('retry', '--task', batch['task_id'], expect=2)
                    self.assertIn('图片缺失或已改动', denied['error'])
                    self.assertFalse(list(self.output.rglob('*.zip')))
                    continue
                result = self.command('retry', '--task', batch['task_id'], expect=expected)
                if expected:
                    self.assertIn('旧批次的 ASIN 映射无法核验', result['error'])
                    self.assertFalse(list(self.output.rglob('*.zip')))
                else:
                    with ZipFile(result['zip_files'][0]) as archive:
                        self.assertEqual(archive.namelist(), ['B000000011.MAIN.png'])
                        self.assertEqual(archive.read('B000000011.MAIN.png'), before)

    def test_scoped_report_mapping_cannot_borrow_a_different_color_spelling(self):
        from session_v34 import Sessions

        report = self.report_preview('single-hyphenated-color', [('ME123-Blue-Green-S', 'B000000011')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        for i, color in enumerate(('blue', 'green'), 1):
            Image.new('RGB', (7, 5), color).save(self.root / f'Blue-Green-{i}.png')
        sessions = Sessions(self.workspace)
        initial = sessions.open_root(self.root)
        sid = initial['session_id']
        exact, different = initial['files']
        sessions.update(sid, {'revision': initial['revision'], 'layout': [
            exact, {**different, 'color': 'BlueGreen', 'position': 1},
        ]})
        for route in ('preview', 'slot-preview'):
            command = ('--session', sid, '--output-root', self.output)
            bad = self.command(route, *command, '--color', 'BlueGreen', expect=2)
            self.assertIn('商品报告的颜色存在标点冲突', bad['error'])
            good = self.command(route, *command, '--color', 'Blue-Green')
            self.assertEqual(good['asin_count'], 1)
        done = self.command('slot-run', '--preview-id', good['preview_id'])
        with ZipFile(done['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000011.MAIN.png'])
            self.assertEqual(archive.read('B000000011.MAIN.png'), Path(exact['source_path']).read_bytes())

    def test_explicit_sku_is_checked_for_temporary_json_mapping_too(self):
        report = self.report_preview('two-products', [('ME123-Red-S', 'B000000011'), ('ME124-Red-S', 'B000000012')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        sid = self.open_session('Red')
        mapping = self.base / 'temporary.json'
        mapping.write_text(json.dumps({'Red': ['B000000012']}), encoding='utf8')
        for route in ('preview', 'slot-preview'):
            args = ('--session', sid, '--mapping', mapping, '--output-root', self.output)
            refused = self.command(route, *args, '--sku', 'ME124', expect=2)
            self.assertIn('临时 JSON 映射的款号与当前草稿不同', refused['error'])
            self.command(route, *args, '--sku', 'ME123-Red-S')


if __name__ == '__main__':
    unittest.main()
