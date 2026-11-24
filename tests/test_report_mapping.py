"""Check that a bad report or temporary mapping cannot authorize wrong ASINs."""
from contextlib import redirect_stdout
import csv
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

from openpyxl import Workbook
from PIL import Image


DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
OLD_SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_348_SCRIPTS', DEFAULT_SCRIPTS.parent.parent / 'tools/amazon-image-zip/3.4.8/scripts'))
LEGACY_SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_310_SCRIPTS', DEFAULT_SCRIPTS.parent.parent / 'tools/amazon-image-zip/3.1.0/scripts'))
sys.path.insert(0, str(SCRIPTS))

import catalog_data
import image_zip
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from workflow_v34 import main as workflow_main


class ReportMappingTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='image-orderer-report-mapping-'))
        self.base = Path(temporary)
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
