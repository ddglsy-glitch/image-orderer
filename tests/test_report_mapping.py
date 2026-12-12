"""Check that a bad report or temporary mapping cannot authorize wrong ASINs."""
from contextlib import redirect_stdout
import csv
from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
import re
from shutil import which
import subprocess
import sys
import tracemalloc
from tempfile import TemporaryDirectory
from threading import Thread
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
from local_app_v34 import LocalServer
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from workflow_v34 import main as workflow_main


class ReportMappingTests(unittest.TestCase):
    def test_report_confirmation_publishes_csv_and_backfills_an_existing_snapshot(self):
        source = self.base / 'report.tsv'
        source.write_text('SKU\tChild ASIN\nME123-Red-S\tB000000091\n@literal-note\tB000000092\n', encoding='utf8')
        preview = self.command('report-preview', '--source', source)
        self.command('report-apply', '--preview-id', preview['preview_id'])
        directory = self.workspace / 'catalogs' / preview['version']
        output = directory / 'sku-asin.csv'
        original = output.read_bytes()
        self.assertTrue(original.startswith(b'\xef\xbb\xbf'))
        with output.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row['seller_sku'] for row in rows], ['ME123-Red-S', "'@literal-note"])
        self.assertEqual([row['asin'] for row in rows], ['B000000091', 'B000000092'])
        snapshot = (directory / 'catalog.json').read_bytes()
        output.unlink()  # Simulate a snapshot activated before the CSV was published by this entry point.
        self.command('report-apply', '--preview-id', preview['preview_id'])
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual((directory / 'catalog.json').read_bytes(), snapshot)

    def test_preview_streams_long_unselected_columns_and_preserves_the_selected_rows(self):
        reports = Reports(Sessions(self.workspace))
        count, width = 192, 16384
        def rows():
            yield ('note1', 'SKU', 'note2', 'Child ASIN', 'note3', 'note4')
            for index in range(count):
                note = f'{index:04d}' + 'x' * (width - 4)
                yield note, 'ME123-Red-M', note, 'B000000091', note, note
            yield 'bad row', 'ME456-Blue-M', '', 'invalid', '', ''

        for suffix in ('csv', 'xlsx'):
            source = self.base / ('wide.' + suffix)
            if suffix == 'csv':
                with source.open('w', encoding='utf-8-sig', newline='') as stream:
                    csv.writer(stream).writerows(rows())
                sheet_name = None
            else:
                book = Workbook(write_only=True)
                book.create_sheet('Cover').append(('notes only',))
                sheet_name = 'Report'
                sheet = book.create_sheet(sheet_name)
                for row in rows():
                    sheet.append(row)
                book.save(source)
                book.close()
            with self.subTest(suffix=suffix):
                tracemalloc.start()
                try:
                    preview = reports.preview(source, sheet=sheet_name)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, count * width * 2, 'unselected 12 MiB of descriptions retained')
                self.assertEqual((preview['sku_column'], preview['asin_column'], preview['sheet']), (1, 3, sheet_name))
                self.assertEqual((preview['records'], preview['usable_mappings']), (count + 1, 1))
                self.assertEqual(preview['issue_details'][0]['source_row'], count + 2)
                reports.apply(preview['preview_id'])
                active, _ = catalog_data.current_catalog(self.workspace)
                self.assertEqual(active['products']['ME123']['colors'], {'Red':['B000000091']})

    def test_broken_quoted_report_cannot_replace_or_extend_the_active_catalog(self):
        reports = Reports(Sessions(self.workspace))
        good = self.base / 'good.tsv'
        good.write_text('SKU\tChild ASIN\nME123-Red-M\tB000000001\n', encoding='utf8')
        reports.apply(reports.preview(good)['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        original = pointer.read_bytes()
        frozen = {f: f.read_bytes() for f in (self.workspace / 'catalogs').glob('*/catalog.json')}
        for suffix, delimiter in (('csv', ','), ('tsv', '\t'), ('txt', '\t')):
            source = self.base / ('broken.' + suffix)
            with source.open('w', encoding='utf8', newline='') as stream:
                w = csv.writer(stream, delimiter=delimiter)
                w.writerow(('SKU', 'Child ASIN', 'title'))
                w.writerow(('ME123-Blue-M', 'B000000002', 'length 8"\nsecond line'))
                stream.write(delimiter.join(('ME123-Green-M', 'B000000003', '"unfinished title')) + '\n')
                w.writerow(('ME123-Red-M', 'B000000004', 'later product'))
            with self.subTest(suffix=suffix):
                for run in (lambda: reports.preview(source),
                            lambda: catalog_data.update_catalog(source, self.workspace),
                            lambda: catalog_data.update_catalog(source, self.workspace, incremental=True)):
                    with self.assertRaisesRegex(catalog_data.ReportReadError, '第 4 行的文本字段'):
                        run()
                self.assertEqual(pointer.read_bytes(), original)
                self.assertEqual({f: f.read_bytes() for f in (self.workspace / 'catalogs').glob('*/catalog.json')}, frozen)

    def test_selected_report_fields_keep_title_only_rows_and_skip_wholly_blank_rows(self):
        rows = [('Title', 'Child ASIN', 'SKU'),
                ('regular "quoted" title\nsecond line', 'B000000001', 'ME123-Red-M'),
                ('  ', '', ' '),
                ('note with missing fields\nsecond line', '', ''),
                ('title only',),
                ('last', 'B000000002', 'ME123-Blue-M')]
        for suffix, delimiter in (('csv', ','), ('tsv', '\t'), ('txt', ','), ('xlsx', None)):
            with self.subTest(suffix=suffix):
                source = self.base / ('notes.' + suffix)
                if suffix == 'xlsx':
                    workbook = Workbook()
                    for row in rows:
                        workbook.active.append(row)
                    workbook.save(source)
                    workbook.close()
                    expected = [4, 5]
                else:
                    with source.open('w', encoding='utf8', newline='') as stream:
                        csv.writer(stream, delimiter=delimiter).writerows(rows)
                    expected = [5, 7]
                workspace = self.base / ('workspace-' + suffix)
                reports = Reports(Sessions(workspace))
                preview = reports.preview(source, sku_column=2, asin_column=1)
                self.assertEqual((preview['records'], preview['issues'], preview['usable_mappings']), (4, 2, 2))
                self.assertEqual([i['source_row'] for i in preview['issue_details']], expected)
                reports.apply(preview['preview_id'])
                full, _ = catalog_data.update_catalog(source, workspace)
                baseline, _ = catalog_data.update_catalog(source, workspace, incremental=True)
                for stage in (full, baseline):
                    self.assertEqual([i['source_row'] for i in stage['issues']], expected)
                    for issue in stage['issues']:
                        self.assertIn('missing_or_invalid_sku_asin', issue['reasons'])
                        self.assertEqual((issue['seller_sku'], issue['asin']), ('', ''))
                    self.assertEqual(stage['products']['ME123']['colors'], {'Red': ['B000000001'], 'Blue': ['B000000002']})

    def test_report_apply_binds_the_confirmed_worksheet_and_restored_preview_parts(self):
        from copy import deepcopy

        reports = Reports(Sessions(self.workspace))
        first = self.base / 'previous.tsv'
        first.write_text('SKU\tChild ASIN\nME10-Green-S\tB000000010\n', encoding='utf8')
        baseline = reports.apply(reports.preview(first)['preview_id'])
        source = self.base / 'two-sheets.xlsx'
        book = Workbook()
        book.active.title = 'Red sheet'
        blue = book.create_sheet('Blue sheet')
        for sheet, asin in ((book.active, 'B000000021'), (blue, 'B000000022')):
            sheet.append(('SKU', 'Child ASIN', 'Note'))
            sheet.append(('ME20-Red-S', asin, 'a normal title'))
        book.save(source)
        book.close()
        a = reports.preview(source, sheet='Red sheet')
        b = reports.preview(source, sheet='Blue sheet')
        self.assertNotEqual(a['version'], b['version'])
        staged = reports.staging / (a['preview_id'] + '.json')
        approved = json.loads(staged.read_bytes())
        other = json.loads((reports.staging / (b['preview_id'] + '.json')).read_bytes())
        pointer = self.workspace / 'catalog-current.json'
        prior = pointer.read_bytes()
        old_snapshot = self.workspace / 'catalogs' / baseline['version'] / 'catalog.json'
        original = old_snapshot.read_bytes()
        cases = {}
        mixed = deepcopy(approved)
        mixed['data'] = other['data']
        cases['entire data block'] = mixed
        mixed = deepcopy(approved)
        mixed['data']['version'] = mixed['public']['version'] = b['version']
        cases['incorrect derived version'] = mixed
        mixed = deepcopy(approved)
        mixed['public']['source'] = str(first)
        cases['incorrect displayed source'] = mixed
        mixed = deepcopy(approved)
        mixed['public']['sku_column'] = 2
        cases['incorrect displayed column'] = mixed
        mixed = deepcopy(approved)
        mixed['public']['headers'] = ['ASIN', 'SKU', 'Note']
        cases['incorrect displayed headers'] = mixed
        mixed = deepcopy(approved)
        mixed['public']['sheets'] = ['Red sheet']
        cases['incomplete worksheet list'] = mixed
        mixed = deepcopy(approved)
        for key in ('records', 'issues', 'products', 'sku_lookup', 'all_colors'):
            mixed['data'][key] = other['data'][key]
        cases['rows and consistent indexes from another worksheet'] = mixed
        mixed = deepcopy(approved)
        mixed['changes'] = {'added': [], 'removed': [], 'changed': []}
        cases['unrelated change list'] = mixed
        for name, saved in cases.items():
            with self.subTest(name=name):
                staged.write_text(json.dumps(saved), encoding='utf8')
                with self.assertRaisesRegex(image_zip.InputError, '重新预览'):
                    reports.apply(a['preview_id'])
                self.assertEqual(pointer.read_bytes(), prior)
                self.assertEqual(old_snapshot.read_bytes(), original)
                self.assertEqual(set(p.name for p in old_snapshot.parent.parent.iterdir()), {baseline['version']})

        staged.write_text(json.dumps(approved), encoding='utf8')
        for _ in range(2):
            result = reports.apply(a['preview_id'])
            self.assertEqual((result['sheet'], result['version']), ('Red sheet', a['version']))
            active, _ = catalog_data.current_catalog(self.workspace)
            self.assertEqual(active['products']['ME20']['colors']['Red'], ['B000000021'])
            self.assertEqual(active['version'], a['version'])
        already_active = pointer.read_bytes()
        staged.write_text(json.dumps(cases['rows and consistent indexes from another worksheet']), encoding='utf8')
        with self.assertRaisesRegex(image_zip.InputError, '重新预览'):
            reports.apply(a['preview_id'])
        self.assertEqual(pointer.read_bytes(), already_active)

    def test_native_legacy_report_with_separate_conflict_details_can_apply_and_replay(self):
        reports = Reports(Sessions(self.workspace))
        source = self.base / 'native.csv'
        source.write_text('seller-sku,asin1\nME21-Red-S,B000000022\nME21-Blue-S,B000000022\nME22-Green-S,B000000033\n',
                          encoding='utf8')
        with patch.object(catalog_data, 'CLEANER_SCHEMA', 3):
            preview = reports.preview(source)
        path = reports.staging / (preview['preview_id'] + '.json')
        legacy = json.loads(path.read_bytes())
        # Native 3.4.0 previews showed conflicts on their own, and recorded only SKU changes.
        for field in ('changes', 'change_details'):
            legacy['public'][field].pop('mapping_conflicts_added', None)
        legacy['changes'].pop('mapping_conflicts_added', None)
        legacy['public'].pop('usable_mappings')
        for row in legacy['data']['records']:
            row.pop('source_cleaner_schema')
        path.write_text(json.dumps(legacy), encoding='utf8')
        for _ in range(2):
            result = reports.apply(preview['preview_id'])
            self.assertEqual((result['version'], result['usable_mappings'], result['conflicts']), (preview['version'], 1, 1))
            self.assertEqual(catalog_data.current_catalog(self.workspace)[0]['products']['ME22']['colors'], {'Green': ['B000000033']})

    def test_strict_streaming_schema_rechecks_old_previews_and_preserves_old_snapshots(self):
        source = self.base / 'notes.csv'
        source.write_text('SKU,Child ASIN,Title\nME123-Red-S,B000000001,valid\n,,notes only\n', encoding='utf8')
        reports = Reports(Sessions(self.workspace))

        def old_columns(headers, rows, sku_column, asin_column):
            selected = ((n, [r[i] if i < len(r) else '' for i in (sku_column, asin_column)]) for n, r in rows)
            return catalog_data.clean_rows(['SKU', 'Child ASIN'], selected)

        read = csv.reader
        def old_reader(*args, **kwargs):
            return read(*args, **{**kwargs, 'strict': False})

        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 13),
              patch.object(catalog_data, 'clean_selected_rows', old_columns), patch.object(csv, 'reader', old_reader)):
            old = reports.preview(source)
            reports.apply(old['preview_id'])
            broken = self.base / 'old-broken.csv'
            broken.write_text('SKU,Child ASIN,Title\nME123-Red-S,B000000001,"open\nnext row', encoding='utf8')
            old_broken = reports.preview(broken)
        _, immutable = catalog_data.current_catalog(self.workspace)
        saved = immutable.read_bytes()
        self.assertEqual(old['issues'], 0)
        for legacy in (old, old_broken):
            with self.assertRaisesRegex(image_zip.InputError, '重新预览'):
                reports.apply(legacy['preview_id'])
        new = reports.preview(source)
        self.assertNotEqual(old['version'], new['version'])
        self.assertEqual((new['issues'], new['issue_details'][0]['source_row']), (1, 3))
        reports.apply(new['preview_id'])
        self.assertEqual(immutable.read_bytes(), saved)
        self.assertEqual(catalog_data.mapping_for(json.loads(saved), 'ME123'), {'Red': ['B000000001']})

    def test_unresolved_columns_still_report_unreadable_tail_records(self):
        baseline = self.report_preview('good', [('ME123-Red-M', 'B000000091')])
        self.command('report-apply', '--preview-id', baseline['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        original = pointer.read_bytes()
        source = self.base / 'ambiguous.csv'
        source.write_text('SKU,MSKU,ASIN\nME123-Red-M,key,B000000091\n'
                          + 'x' * (csv.field_size_limit() + 1) + ',y,z\n', encoding='utf8')
        self.assertIn('文本字段', self.command('report-preview', '--source', source, expect=2)['error'])
        self.assertIn('文本字段', self.command('catalog', '--incremental', '--source', source, expect=2)['error'])
        workbook = self.base / 'ambiguous.xlsx'
        book = Workbook()
        book.active.append(('SKU', 'MSKU', 'ASIN'))
        book.active.append(('ME123-Red-M', 'key', 'B000000091'))
        book.active.append((1234567, 'a', 'b'))
        book.save(workbook)
        book.close()
        damaged = self.base / 'damaged-tail.xlsx'
        with ZipFile(workbook) as source_zip, ZipFile(damaged, 'w', compression=ZIP_DEFLATED) as result_zip:
            for item in source_zip.infolist():
                raw = source_zip.read(item)
                if item.filename == 'xl/worksheets/sheet1.xml':
                    self.assertIn(b'<v>1234567</v>', raw)
                    raw = raw.replace(b'<v>1234567</v>', b'<v>notNumeric</v>')
                result_zip.writestr(item, raw)
        self.assertIn('无法读取 XLSX', self.command('report-preview', '--source', damaged, expect=2)['error'])
        self.assertEqual(pointer.read_bytes(), original)

    def test_catalog_reads_reject_disagreement_between_snapshot_indexes_and_rows(self):
        from workflow import pinned_catalog

        first = self.report_preview('full', [('ME123-Red-S', 'B000000091'), ('ME456-Blue-S', 'B000000095')])
        self.command('report-apply', '--preview-id', first['preview_id'])
        session = self.open_session('Red')
        delta = self.base / 'delta.tsv'
        delta.write_text('SKU\tASIN\nME123-Red-M\tB000000092\n', encoding='utf8')
        second = self.command('catalog', '--incremental', '--source', delta)
        for version in (first['version'], second['version']):
            directory = self.workspace / 'catalogs' / version
            path = directory / 'catalog.json'
            original = path.read_bytes()
            if version == second['version']:
                switch = self.command('switch-preview', '--session', session)
                self.command('switch-apply', '--session', session, '--version', version, '--revision', switch['revision'])
            draft = self.command('confirm-product', '--session', session, '--sku', 'ME123-Red-S')
            source = self.root / 'Red.jpg'
            source_bytes = source.read_bytes()
            opts = ('--session', session, '--output-root', self.output)
            for key in ('products', 'sku_lookup', 'all_colors'):
                with self.subTest(version=version, key=key):
                    data = json.loads(original)
                    if key == 'products':
                        data[key]['ME123']['colors']['Red'][0] = 'B000000099'
                    elif key == 'sku_lookup':
                        data[key]['ME123-Red-S']['spu'] = 'ME456'
                    else:
                        data[key].remove('Red')
                    damaged = json.dumps(data).encode()
                    path.write_bytes(damaged)
                    for command, args in [('run', ()), ('run', ('--color', 'Red')),
                                          ('slot-run', ('--color', 'Red'))]:
                        self.assertIn('索引', self.command(command, *opts, *args, expect=2)['error'])
                    with self.assertRaisesRegex(ValueError, '索引'):
                        pinned_catalog(self.workspace, {'catalog_version':version})
                    self.assertEqual(source.read_bytes(), source_bytes)
                    self.assertEqual(path.read_bytes(), damaged)
                    self.assertFalse(any(self.output.iterdir()))
                    path.write_bytes(original)
            self.assertEqual(self.command('preview', *opts)['output_count'], 1 if version == first['version'] else 2)
            self.assertEqual(Sessions(self.workspace).load(session)['product_proof'], draft['product_proof'])

    def test_global_color_aliases_keep_both_products_across_hash_seeds_and_old_snapshots(self):
        source = self.base / 'two-spellings.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000001\nME456-RED-M\tB000000002\n', encoding='utf8')
        other = self.base / 'other.tsv'
        other.write_text('SKU\tASIN\nME789-Blue-S\tB000000003\n', encoding='utf8')
        def activate(route, path):
            if route == 'catalog':
                return self.command('catalog', '--source', path, entry='workflow.py')
            plan = self.command('report-preview', '--source', path)
            return self.command('report-apply', '--preview-id', plan['preview_id'])
        for route in ('report-apply', 'catalog'):
            with self.subTest(route=route):
                with patch.dict(os.environ, PYTHONHASHSEED='0'):
                    first = activate(route, source)
                snapshot = self.workspace / 'catalogs' / first['version'] / 'catalog.json'
                original = json.loads(snapshot.read_bytes())
                activate(route, other)
                with patch.dict(os.environ, PYTHONHASHSEED='2'):
                    again = activate(route, source)
                self.assertEqual(again['version'], first['version'])
                self.assertEqual(original['all_colors'], ['RED', 'Red'])
                self.assertEqual(original['products']['ME123']['colors'], {'Red':['B000000001']})
                self.assertEqual(original['products']['ME456']['colors'], {'RED':['B000000002']})
                activate(route, other)
                legacy = json.dumps({**original, 'all_colors': ['Red', 'RED']}).encode()
                snapshot.write_bytes(legacy)
                self.assertEqual(activate(route, source)['version'], first['version'])
                self.assertEqual(snapshot.read_bytes(), legacy)
                activate(route, other)
                unchanged_pointer = (self.workspace / 'catalog-current.json').read_bytes()
                for invalid in (['RED'], ['Red', 'RED', 'Red'], ['Red', 'red']):
                    invalid_bytes = json.dumps({**original, 'all_colors': invalid}).encode()
                    snapshot.write_bytes(invalid_bytes)
                    if route == 'catalog':
                        error = self.command('catalog', '--source', source, entry='workflow.py', expect=2)
                    else:
                        preview = self.command('report-preview', '--source', source)
                        error = self.command('report-apply', '--preview-id', preview['preview_id'], expect=2)
                    self.assertIn('快照', error['error'])
                    self.assertEqual((self.workspace / 'catalog-current.json').read_bytes(), unchanged_pointer)
                    self.assertEqual(snapshot.read_bytes(), invalid_bytes)

        with patch.object(catalog_data, 'CLEANER_SCHEMA', catalog_data.CLEANER_SCHEMA - 1):
            previous = Reports(Sessions(self.workspace)).preview(source)
        staged = self.workspace / 'report-previews-v31' / (previous['preview_id'] + '.json')
        old_preview = json.loads(staged.read_bytes())
        old_preview['data']['all_colors'] = ['Red', 'RED']
        staged.write_text(json.dumps(old_preview), encoding='utf8')
        self.assertEqual(self.command('report-apply', '--preview-id', previous['preview_id'])['version'],
                         previous['version'])

    def test_reactivating_existing_snapshots_checks_approved_contents_before_changing_default(self):
        self.install_reviewed_test_server()
        first = self.base / 'first.tsv'
        duplicate = self.base / 'identical-copy.tsv'
        current = self.base / 'current.tsv'
        first.write_text('SKU\tASIN\nME123-Red-S\tB000000091\n', encoding='utf8')
        duplicate.write_bytes(first.read_bytes())
        current.write_text('SKU\tASIN\nME123-Red-S\tB000000092\n', encoding='utf8')
        pointer = self.workspace / 'catalog-current.json'
        for route in ('catalog', 'report-apply'):
            def activate(source):
                if route == 'catalog':
                    return self.command(route, '--source', source, entry='workflow.py')
                preview = self.command('report-preview', '--source', source)
                return self.command(route, '--preview-id', preview['preview_id'])
            with self.subTest(route=route):
                version = activate(first)['version']
                snapshot = self.workspace / 'catalogs' / version / 'catalog.json'
                frozen = snapshot.read_bytes()
                original = json.loads(frozen)
                activate(current)
                prior = pointer.read_bytes()
                options = ['--source', duplicate] if route == 'catalog' else [
                    '--preview-id', self.command('report-preview', '--source', duplicate)['preview_id']]
                for damaged in (b'{', json.dumps({**original, 'version': '1234567890abcdef'}).encode(),
                                json.dumps({**original, 'products': {}}).encode(),
                                json.dumps({**original, 'records': [dict(original['records'][0], asin='B000000099')]}).encode(),
                                json.dumps({**original, 'sku_lookup': {}}).encode()):
                    snapshot.write_bytes(damaged)
                    entry = 'workflow.py' if route == 'catalog' else 'workflow_v34.py'
                    error = self.command(route, *options, entry=entry, expect=2)
                    self.assertIn('快照', error['error'])
                    if route == 'report-apply':
                        status, body = self.reviewed_test_request('/api/report/apply', {'preview_id': options[1]})
                        self.assertEqual(status, 400, body)
                        self.assertIn('快照', json.loads(body)['error'])
                    self.assertEqual((pointer.read_bytes(), snapshot.read_bytes()), (prior, damaged))
                snapshot.write_bytes(frozen)
                self.assertEqual(activate(duplicate)['version'], version)
                self.assertEqual(snapshot.read_bytes(), frozen)

    def test_incremental_reactivation_checks_inherited_rows_and_accepts_equivalent_input_copies(self):
        base_report = self.base / 'base.tsv'
        base_report.write_text('SKU\tASIN\nME123-Red-S\tB000000091\nME456-Blue-S\tB000000092\n'
                               'ME123-Green-S\tinvalid\n', encoding='utf8')
        first = self.command('catalog', '--source', base_report, entry='workflow.py')
        delta = self.base / 'add.tsv'
        delta.write_text('SKU\tASIN\nME123-Red-S\tB000000001\nME456-Blue-S\tB000000001\n'
                         'ME456-Blue-S\tB000000002\nME123-Yellow-S\tB000000004\n', encoding='utf8')
        applied = self.command('catalog', '--incremental', '--source', delta)
        snapshot = self.workspace / 'catalogs' / applied['version'] / 'catalog.json'
        snapshot_bytes = snapshot.read_bytes()
        saved = json.loads(snapshot_bytes)
        self.assertTrue(saved['sku_conflict_asin_claims'])
        self.assertTrue(saved['issues'])
        self.assertEqual(self.command('catalog', '--source', base_report, entry='workflow.py')['version'], first['version'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()
        copy = self.base / 'delta-copy.tsv'
        copy.write_bytes(delta.read_bytes())
        args = ('catalog', '--incremental', '--source', copy)
        for field in ('issues', 'sku_conflict_asin_claims'):
            damaged = json.dumps({**saved, field: []}).encode()
            snapshot.write_bytes(damaged)
            self.assertIn('快照', self.command(*args, expect=2)['error'])
            self.assertEqual((pointer.read_bytes(), snapshot.read_bytes()), (before, damaged))
        snapshot.write_bytes(snapshot_bytes)
        self.assertEqual(self.command(*args)['version'], applied['version'])
        self.assertEqual(snapshot.read_bytes(), snapshot_bytes)

    def test_status_preserves_workspace_recovery_when_the_default_catalog_is_unavailable(self):
        first = self.report_preview('first', [('ME123-Red-S', 'B000000091')])
        self.command('report-apply', '--preview-id', first['preview_id'])
        state = self.open_session('Red')
        job = self.command('run', '--session', state, '--only-organize')
        journal = self.workspace / 'tasks' / job['task_id'] / 'task.json'
        original_job = journal.read_bytes()
        pointer = self.workspace / 'catalog-current.json'
        snapshot = self.workspace / 'catalogs' / first['version'] / 'catalog.json'
        healthy_pointer, healthy_snapshot = pointer.read_bytes(), snapshot.read_bytes()
        self.install_reviewed_test_server()
        for bad_path, content in ((pointer, b'{'), (pointer, b'{}'), (pointer, None),
                                  (snapshot, b''), (snapshot, None),
                                  (snapshot, json.dumps({'version': first['version']}).encode())):
            with self.subTest(path=bad_path.name, content=content):
                pointer.write_bytes(healthy_pointer)
                snapshot.write_bytes(healthy_snapshot)
                if content is None:
                    bad_path.unlink()
                else:
                    bad_path.write_bytes(content)
                for script in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
                    result = self.command('status', entry=script)
                    self.assertIn('报告', result['catalog_warning'])
                    self.assertIn(state, [item['session_id'] for item in result['recent_sessions']])
                    self.assertIn(job['task_id'], [item['task_id'] for item in result['recent_tasks']])
                specific = self.command('status', '--session', state)
                self.assertEqual(specific['session_batches']['visible_job'], job['task_id'])
                self.assertEqual(specific['session_batches']['undo_job'], job['task_id'])
                self.assertEqual(self.reviewed_test_request('/api/session/' + state)[0], 200)
                self.assertEqual(journal.read_bytes(), original_job)
                if bad_path is snapshot:
                    self.command('slot-run', '--session', state, '--output-root', self.output, expect=2)
        pointer.write_bytes(healthy_pointer)
        snapshot.write_bytes(healthy_snapshot)
        self.assertNotIn('catalog_warning', self.command('status', '--session', state))
        self.assertEqual(self.command('status', entry='workflow.py')['catalog'], json.loads(healthy_pointer))

    def test_bad_automatic_text_columns_can_be_reselected_without_replacing_the_report(self):
        prior = self.report_preview('active', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', prior['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        initial = pointer.read_bytes()
        for suffix, delimiter in [('csv', ','), ('tsv', '\t'), ('txt', '\t')]:
            with self.subTest(suffix=suffix):
                source = self.base / ('wrong-default.' + suffix)
                headers = ('SKU', 'Vendor code', 'ASIN')
                source.write_text(delimiter.join(headers) + '\n' +
                                  delimiter.join(('warehouse code', 'ME123-Red-S', 'B000000093')),
                                  encoding='utf8')
                preview = self.command('report-preview', '--source', source)
                self.assertEqual(preview['headers'], list(headers))
                self.assertTrue(preview['needs_columns'])
                self.assertIn('未识别到款号与颜色', preview['message'])
                self.assertNotIn('preview_id', preview)
                self.assertEqual(pointer.read_bytes(), initial)
                chosen = self.command('report-preview', '--source', source, '--sku-column', 1, '--asin-column', 2)
                self.assertEqual(chosen['usable_mappings'], 1)
        applied = self.command('report-apply', '--preview-id', chosen['preview_id'])
        self.assertEqual(applied['sku_column'], 1)

    def test_conflict_only_changes_appear_in_both_report_and_session_previews(self):
        good = [('ME123-Red-S', 'B000000001'), ('ME456-Blue-S', 'B000000002')]
        initial = self.report_preview('without-conflict', good)
        self.command('report-apply', '--preview-id', initial['preview_id'])
        sid = self.open_session('Red')
        changed = self.report_preview('with-conflict', [*good, ('ME123-Red-M', 'invalid')])
        self.command('report-apply', '--preview-id', changed['preview_id'])
        switch = self.command('switch-preview', '--session', sid)
        for result in changed, switch:
            self.assertEqual([result['changes'][k] for k in ('added', 'removed', 'changed')], [0, 0, 0])
            self.assertEqual(result['changes']['mapping_conflicts_added'], 1)
            difference, = result['change_details']['mapping_conflicts_added']
            self.assertEqual(difference['product'], 'ME123')
            self.assertIn('ME123-Red-M', difference['reason'])
        self.command('switch-apply', '--session', sid, '--version', switch['version'], '--revision', switch['revision'])
        self.command('slot-run', '--session', sid, '--output-root', self.output, expect=2)
        restored = self.report_preview('restored', good)
        self.command('report-apply', '--preview-id', restored['preview_id'])
        switch = self.command('switch-preview', '--session', sid)
        for result in restored, switch:
            self.assertEqual(result['changes']['mapping_conflicts_removed'], 1)
            self.assertEqual(result['change_details']['mapping_conflicts_removed'], [difference])
        self.command('switch-apply', '--session', sid, '--version', switch['version'], '--revision', switch['revision'])
        self.assertEqual(self.command('slot-run', '--session', sid, '--output-root', self.output)['status'], 'packaged')

    def test_incremental_keeps_diagnostics_for_retained_rows_until_the_same_sku_is_corrected(self):
        original = self.report_preview('original', [('ME123-Red-M', 'invalid'), ('ME456-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', original['preview_id'])
        history = self.workspace / 'catalogs' / original['version'] / 'issues.json'
        frozen = history.read_bytes()
        updates = self.base / 'more.tsv'
        updates.write_text('SKU\tASIN\nME456-Blue-S\tB000000003\n', encoding='utf8')
        changed = self.command('catalog', '--incremental', '--source', updates)
        catalog, path = catalog_data.current_catalog(self.workspace)
        self.assertEqual(changed['issues'], 1)
        self.assertEqual(json.loads((path.parent / 'issues.json').read_bytes()), catalog['issues'])
        old_issue, = catalog['issues']
        self.assertEqual(old_issue['source_path'], str(self.base / 'original.tsv'))
        self.assertEqual(old_issue['source_sha256'], image_zip.sha256(self.base / 'original.tsv'))
        self.assertEqual((old_issue['source_row'], old_issue['seller_sku'], old_issue['reasons']),
                         (2, 'ME123-Red-M', ['missing_or_invalid_sku_asin']))
        self.assertEqual(history.read_bytes(), frozen)
        updates.write_text('SKU\tASIN\nME123-Red-M\tB000000004\n', encoding='utf8')
        corrected = self.command('catalog', '--incremental', '--source', updates)
        self.assertEqual(corrected['issues'], 0)
        self.assertEqual(catalog_data.current_catalog(self.workspace)[0]['issues'], [])

    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix='image-orderer-report-mapping-'))
        self.base = Path(temporary)
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(self.base / 'locks')}))
        self.workspace = self.base / 'workspace'
        self.root = self.base / 'ME123'
        self.output = self.base / 'output'
        self.root.mkdir()
        self.output.mkdir()

    def command(self, name, *args, expect=0, scripts=SCRIPTS, entry="workflow_v34.py"):
        if scripts == OLD_SCRIPTS and not (scripts / 'workflow_v34.py').is_file():
            self.skipTest('Set IMAGE_ORDERER_348_SCRIPTS to the frozen 3.4.8 scripts directory')
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(scripts / entry),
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

    def test_reviewed_output_checks_frozen_old_parent_mapping_but_preserves_delivered_zip(self):
        source = self.base / 'legacy-reviewed-mapping.csv'
        source.write_text('Seller SKU,ASIN,Child ASIN\nME123-Red-S,B000000081,B000000091\n', encoding='utf8')
        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        wrong_batches = []
        safe_batches = []
        for column, batches in ((1, wrong_batches), (2, safe_batches)):
            with (patch.object(catalog_data, 'CLEANER_SCHEMA', 4),
                  patch.object(catalog_data, 'require_child_asin_header')):
                report = reports.preview(source, sku_column=0, asin_column=column)
                reports.apply(report['preview_id'])
            root = self.base / f'column-{column}' / 'ME123'
            root.mkdir(parents=True)
            Image.new('RGB', (7, 5), 'red').save(root / 'Red.jpg')
            sid = self.command('open', '--root', root)['session_id']
            pipeline = Pipeline(sessions)
            for prepare in (pipeline.exports.prepare, pipeline.prepare):
                with (patch.object(Pipeline, 'output_preview_revision', 4),
                      patch.object(Pipeline, '_validate_reviewed_mapping'),
                      patch.object(catalog_data, 'require_output_catalog')):
                    plan = prepare(sid, 'images', output_root=self.output)
                    task = pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(task['status'], 'images-ready', task)
                    job = task['task_id']
                    if column == 1:
                        historical = pipeline.preview_output(job)
                        packed = pipeline.pack_output(historical['preview_id'], background=False)
                        self.assertEqual(packed['status'], 'packaged', packed)
                        old_path = Path(packed['zip_files'][0])
                    else:
                        historical, old_path = None, None
                    pending = pipeline.preview_output(job)
                batches.append((task, pending, historical, old_path))

        # Reviewed packaging is independent of whether the original draft is still usable.
        for task, _, _, _ in wrong_batches + safe_batches:
            sessions.file(task['session_id']).unlink(missing_ok=True)

        self.install_reviewed_test_server()
        for task, pending, historical, old_path in wrong_batches:
            with self.subTest(operation=task.get('operation', 'ordinary')):
                folder = Path(task['delivery_root'])
                before = set(folder.iterdir())
                approved = old_path.read_bytes()
                for command, args in (('output-preview', ('--task', task['task_id'])),
                                      ('output-package', ('--preview-id', pending['preview_id']))):
                    refusal = self.command(command, *args, expect=2)
                    self.assertIn('旧商品报告的子 ASIN 无法核验', refusal['error'])
                for endpoint, payload in (('/api/output/preview', {'job_id': task['task_id']}),
                                          ('/api/output/package', {'preview_id': pending['preview_id']})):
                    status, body = self.reviewed_test_request(endpoint, payload)
                    self.assertEqual(status, 400, body)
                    self.assertIn('旧商品报告的子 ASIN 无法核验', json.loads(body)['error'])

                replay = self.command('output-package', '--preview-id', historical['preview_id'])
                self.assertEqual(replay['zip_files'], [str(old_path)])
                replay_status, replay_body = self.reviewed_test_request('/api/output/package',
                                                                        {'preview_id': historical['preview_id']})
                self.assertEqual(replay_status, 200, replay_body)
                self.assertEqual(json.loads(replay_body)['zip_files'], [str(old_path)])
                status, downloaded = self.reviewed_test_request(f"/api/download/{task['task_id']}/0")
                self.assertEqual((status, downloaded), (200, approved))
                self.assertEqual(old_path.read_bytes(), approved)
                self.assertEqual(set(folder.iterdir()), before)

        for task, pending, _, _ in safe_batches:
            with self.subTest(operation=task.get('operation', 'ordinary')):
                fresh = self.command('output-preview', '--task', task['task_id'])
                self.assertEqual(list(fresh['files']), ['B000000091.MAIN.jpg'])
                result = self.command('output-package', '--preview-id', pending['preview_id'])
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

    def install_reviewed_test_server(self):
        self.reviewed_server = self.enterContext(LocalServer(self.workspace, runtime_directory=self.base / 'review-runtime'))
        worker = Thread(target=self.reviewed_server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.reviewed_server.shutdown)

    def reviewed_test_request(self, endpoint, payload=None):
        server = self.reviewed_server
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        try:
            conn.request('GET' if payload is None else 'POST', endpoint,
                         body=None if payload is None else json.dumps(payload),
                         headers={'X-Glassbox-Token': server.token, 'Content-Type': 'application/json'})
            result = conn.getresponse()
            return result.status, result.read()
        finally:
            conn.close()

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

    def test_retained_switches_keep_a_case_split_first_seen_by_either_entry(self):
        for entry, chosen, other in (('workflow_v31.py', 'A1', 'a1'), ('workflow_v32.py', 'a1', 'A1')):
            with self.subTest(entry=entry, chosen=chosen):
                case = self.base / Path(entry).stem
                root = case / f'{chosen} photos'
                root.mkdir(parents=True)
                photo = root / 'Red-1.png'
                Image.new('RGB', (7, 5), 'red').save(photo)
                prefix = Path(entry).stem + '-'

                def activate(label, rows):
                    report = self.report_preview(prefix + label, rows)
                    self.command('report-apply', '--preview-id', report['preview_id'])
                    return report['version']

                initial = (f'{chosen}-Red-S', 'B000000001')
                sibling = (f'{other}-Red-S', 'B000000002')
                old = activate('initial', [initial])
                draft = self.command('open', '--root', root, entry=entry)
                sid = draft['session_id']
                self.assertEqual(draft['catalog_version'], old)
                self.assertEqual(draft['product'], chosen)
                self.assertNotIn('exact_product_catalog_version', draft)

                witness = activate('split', [initial, sibling])
                for version in (witness, None):
                    target = version or activate('middle', [(f'{chosen}-Red-S', 'B000000003')])
                    preview = self.command('switch-preview', '--session', sid, entry=entry)
                    self.assertEqual(preview['version'], target)
                    switched = self.command('switch-apply', '--session', sid, '--version', target,
                                            '--revision', preview['revision'], entry=entry)
                    self.assertEqual(switched['catalog_version'], target)
                    self.assertEqual(switched['product'], chosen)
                    self.assertEqual(switched['exact_product_catalog_version'], witness)

                destination = activate('opposite', [sibling])
                draft_path = Sessions(self.workspace).file(sid)
                before = draft_path.read_bytes()
                for script in ('workflow_v31.py', 'workflow_v32.py', 'workflow_v34.py'):
                    for command, extra in (('switch-preview', ()), ('switch-apply',
                                ('--version', destination, '--revision', switched['revision']))):
                        rejected = self.command(command, '--session', sid, *extra, entry=script, expect=2)
                        self.assertIn(f'精确款号 {chosen}', rejected['error'])
                self.assertEqual(draft_path.read_bytes(), before)
                output = self.command('slot-run', '--session', sid, '--output-root', self.output)
                with ZipFile(output['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000003.MAIN.png'])
                    self.assertEqual(archive.read(archive.namelist()[0]), photo.read_bytes())

    def test_retained_switches_respect_a_current_drafts_saved_case_evidence(self):
        state = self.case_bound_draft()
        sid = state['session_id']
        report = self.report_preview('remove-confirmed-spelling', [('me123-Red-S', 'B000000002')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        file = Sessions(self.workspace).file(sid)
        before = file.read_bytes()
        for entry in ('workflow_v31.py', 'workflow_v32.py'):
            for command, extras in (('switch-preview', ()), ('switch-apply',
                        ('--version', report['version'], '--revision', state['revision']))):
                result = self.command(command, '--session', sid, *extras, expect=2, entry=entry)
                self.assertIn('精确款号 ME123', result['error'])
        self.assertEqual(file.read_bytes(), before)

    def test_retained_switches_preserve_a_manual_choice_across_unique_case_aliases(self):
        report = self.report_preview('start-manual', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        sid = self.open_session('Red')
        self.command('confirm-product', '--session', sid, '--sku', 'ME123')
        for entry, normalized, asin in (('workflow_v31.py', 'me123', 'B000000002'),
                                         ('workflow_v32.py', 'Me123', 'B000000003')):
            with self.subTest(entry=entry):
                alias = self.report_preview(normalized + '-unique', [(normalized + '-Red-S', asin)])
                self.command('report-apply', '--preview-id', alias['preview_id'])
                preview = self.command('switch-preview', '--session', sid, entry=entry)
                switched = self.command('switch-apply', '--session', sid, '--version', preview['version'],
                                        '--revision', preview['revision'], entry=entry)
                self.assertEqual(switched['product'], normalized)
                self.assertNotIn('exact_product_catalog_version', switched)
                self.assertEqual(switched['product_proof']['product'], normalized)
                self.assertEqual(switched['product_proof']['confirmed_product'], 'ME123')
                self.assertEqual(switched['product_proof']['confirmed_catalog_version'], report['version'])
        output = self.command('slot-run', '--session', sid, '--output-root', self.output)
        with ZipFile(output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000003.MAIN.jpg'])
            self.assertEqual(archive.read(archive.namelist()[0]), (self.root / 'Red.jpg').read_bytes())

    def test_inferred_product_retains_case_split_across_chained_cli_switches(self):
        cases = [('A1', 'a1', True), ('a1', 'A1', False)]
        for chosen, other, starts_split in cases:
            with self.subTest(chosen=chosen, starts_split=starts_split):
                folder = self.base / ('first' if starts_split else 'later') / f'{chosen} photos'
                folder.mkdir(parents=True)
                photo = folder / 'Red-1.png'
                Image.new('RGB', (7, 5), 'red').save(photo)
                prefix = 'first-' if starts_split else 'later-'

                def activate(label, sku_rows):
                    report = self.report_preview(prefix + label, sku_rows)
                    self.command('report-apply', '--preview-id', report['preview_id'])
                    return report['version']

                def switch(sid):
                    preview = self.command('switch-preview', '--session', sid)
                    return self.command('switch-apply', '--session', sid, '--version', preview['version'],
                                        '--revision', preview['revision'])

                split = [(f'{chosen}-Red-S', 'B000000001'), (f'{other}-Red-S', 'B000000002')]
                activate('start', split if starts_split else [split[0]])
                state = self.command('open', '--root', folder)
                self.assertEqual(state['product'], chosen)
                self.assertNotIn('product_proof', state)
                sid = state['session_id']

                witness = state['catalog_version']
                if not starts_split:
                    witness = activate('first-split', split)
                    self.assertEqual(switch(sid)['product'], chosen)
                middle = activate('middle', [(f'{chosen}-Red-S', 'B000000003')])
                switched = switch(sid)
                self.assertEqual(switched['catalog_version'], middle)
                self.assertEqual(switched['exact_product_catalog_version'], witness)
                self.assertEqual(switched['product'], chosen)
                target = activate('other', [split[1]])
                sessions = Sessions(self.workspace)
                draft = sessions.file(sid)
                before = draft.read_bytes()
                for command, options in (('switch-preview', ()), ('switch-apply',
                        ('--version', target, '--revision', switched['revision']))):
                    refused = self.command(command, '--session', sid, *options, expect=2)
                    self.assertIn(f'精确款号 {chosen}', refused['error'])
                with self.assertRaisesRegex(image_zip.InputError, '精确款号'):
                    sessions.update(sid, {'revision': switched['revision'], 'catalog_version': target,
                                          'layout': switched['files']})
                self.assertEqual(draft.read_bytes(), before)
                actual = self.command('slot-run', '--session', sid, '--output-root', self.output)
                with ZipFile(actual['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000003.MAIN.png'])
                    self.assertEqual(archive.read('B000000003.MAIN.png'), photo.read_bytes())

    def test_inferred_product_can_follow_several_unique_case_aliases(self):
        start = self.report_preview('start-unique', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', start['preview_id'])
        sid = self.open_session('Red')
        for label, asin in (('me123', 'B000000002'), ('Me123', 'B000000003')):
            report = self.report_preview(label + '-unique', [(label + '-Red-S', asin)])
            self.command('report-apply', '--preview-id', report['preview_id'])
            preview = self.command('switch-preview', '--session', sid)
            switched = self.command('switch-apply', '--session', sid, '--version', preview['version'],
                                    '--revision', preview['revision'])
            self.assertEqual(switched['product'], label)
            self.assertNotIn('exact_product_catalog_version', switched)
        task = self.command('slot-run', '--session', sid, '--output-root', self.output)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000003.MAIN.jpg'])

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

    def test_plus_sizes_keep_all_of_a_colors_asins_in_both_report_and_excel_routes(self):
        variants = [('ME123-Red-S', 'B000000001'), ('ME123-Red-1X', 'B000000002'),
                    ('ME123-Red-2X', 'B000000003'), ('ME123-Red-3XL', 'B000000004')]
        report = self.report_preview('plus-sizes', variants)
        self.command('report-apply', '--preview-id', report['preview_id'])
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(catalog['products']['ME123']['colors'],
                         {'Red': [asin for _, asin in variants]})
        session = self.open_session('Red')
        mapping = self.base / 'plus-sizes.xlsx'
        book = Workbook()
        book.active.append(('SKU', 'ASIN'))
        for sku, asin in variants:
            book.active.append((sku, asin))
        book.save(mapping)
        self.addCleanup(book.close)

        for route, flags in (('run', ('--mapping', mapping)), ('slot-run', ())):
            with self.subTest(route=route):
                task = self.command(route, '--session', session, '--color', 'Red',
                                    '--output-root', self.output, *flags)
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(set(archive.namelist()), {asin + '.MAIN.jpg' for _, asin in variants})

    def test_single_digit_sizes_keep_red_asins_and_preserve_numeric_color_codes(self):
        rows = [('ME123-Red-S', 'B000000001'), ('ME123-Red-2', 'B000000002'), ('ME123-Red-4', 'B000000003'),
                ('ME123-2-S', 'B000000004'), ('ME123-07-M', 'B000000005'), ('ME123-Red-2-S', 'B000000006')]
        report = self.report_preview('single-digit-sizes', rows)
        self.command('report-apply', '--preview-id', report['preview_id'])
        catalog, _ = catalog_data.current_catalog(self.workspace)
        expected = {'Red': ['B000000001', 'B000000002', 'B000000003'], '2': ['B000000004'],
                    '07': ['B000000005'], 'Red-2': ['B000000006']}
        self.assertEqual(catalog['products']['ME123']['colors'], expected)
        mapping = self.base / 'single-digit-sizes.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in [('SKU', 'ASIN'), *rows]:
            book.active.append(row)
        book.save(mapping)
        self.assertEqual(image_zip.read_mapping(mapping, 'ME123'), expected)
        self.assertEqual(image_zip.sku_color('ME123-Red-2-Green', 'ME123'), 'Red-2-Green')

        sid = self.open_session('Red')
        photo = (self.root / 'Red.jpg').read_bytes()
        options = ('--session', sid, '--output-root', self.output, '--color', 'Red')
        for route in ('slot-run', 'run'):
            for overrides in ((), ('--mapping', mapping)):
                with self.subTest(route=route, temporary=bool(overrides)):
                    task = self.command(route, *options, *overrides)
                    with ZipFile(task['zip_files'][0]) as archive:
                        self.assertEqual(set(archive.namelist()), {asin + '.MAIN.jpg' for asin in expected['Red']})
                        self.assertEqual({archive.read(name) for name in archive.namelist()}, {photo})

    def test_compound_color_with_internal_size_tokens_survives_report_and_excel_output(self):
        rows = [('ME123-Red-12', 'B000000001'), ('ME123-Red-120-FBA', 'B000000002'),
                ('ME123-Red-XL-fbm', 'B000000003'), ('ME123-Red-12-Green', 'B000000004'),
                ('ME123-Red-12-Green-S', 'B000000005'), ('ME123-12-M', 'B000000006'),
                ('ME123-Red-S-Green', 'B000000007')]
        report = self.report_preview('compound-colors', rows)
        self.command('report-apply', '--preview-id', report['preview_id'])
        expected = {'Red': ['B000000001', 'B000000002', 'B000000003'], 'Red-12-Green': ['B000000004', 'B000000005'],
                    '12': ['B000000006'], 'Red-S-Green': ['B000000007']}
        self.assertEqual(Sessions(self.workspace).catalog(report['version'])['products']['ME123']['colors'], expected)
        mapping = self.base / 'compound.xlsx'
        book = Workbook()
        try:
            for row in [('SKU', 'ASIN'), *rows]:
                book.active.append(row)
            book.save(mapping)
        finally:
            book.close()
        self.assertEqual(image_zip.read_mapping(mapping, 'ME123'), expected)
        for label, color in [('Red', 'red'), ('Red-12-Green', 'green')]:
            Image.new('RGB', (7, 5), color).save(self.root / (label + '.jpg'))
        sid = self.command('open', '--root', self.root)['session_id']
        originals = {p.stem: p.read_bytes() for p in self.root.iterdir()}
        for route, override in [('run', ()), ('slot-run', ('--mapping', mapping))]:
            for label in originals:
                task = self.command(route, '--session', sid, '--color', label, '--output-root', self.output, *override)
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(set(archive.namelist()), {asin + '.MAIN.jpg' for asin in expected[label]})
                    self.assertEqual({archive.read(name) for name in archive.namelist()}, {originals[label]})

    def test_fulfillment_suffix_without_size_keeps_all_color_asins_in_report_and_workbook(self):
        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        pipeline = Pipeline(sessions)
        source = self.base / 'channels.tsv'
        rows = [('SKU', 'ASIN'), ('ME123-Red-S', 'B000000091'), ('ME123-Red-FBA', 'B000000092'),
                ('ME123-Red-fbm', 'B000000093'), ('ME123-Red-50-FBA', 'B000000094'),
                ('ME123-Blue-S', 'B000000095'), ('ME123-FBA-Blue-S', 'B000000096')]
        source.write_text(''.join('\t'.join(row) + '\n' for row in rows), encoding='utf8')
        mapping = source.with_suffix('.xlsx')
        book = Workbook()
        try:
            for row in rows:
                book.active.append(row)
            book.save(mapping)
        finally:
            book.close()

        def old_color(sku, product):
            if sku in ('ME123-Red-FBA', 'ME123-Red-fbm'):
                return sku[len(product) + 1:]
            return image_zip.sku_color(sku, product)

        with patch.multiple(catalog_data, CLEANER_SCHEMA=14, sku_color=old_color):
            old = reports.preview(source)
            reports.apply(old['preview_id'])
            frozen = self.workspace / 'catalogs' / old['version'] / 'catalog.json'
            original = frozen.read_bytes()
            sid = self.open_session('Red', 'Blue')
            with patch.object(Pipeline, 'output_preview_revision', 15):
                stale = pipeline.exports.prepare(sid, colors=['Red'], output_root=self.output, mapping_path=mapping,
                                                 mapping_override={'Red': ['B000000091', 'B000000094']})
                with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic failure')):
                    failed = pipeline.start(stale['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
        args = ('--session', sid, '--output-root', self.output, '--color', 'Red')
        for command in ('preview', 'slot-preview'):
            self.assertIn('旧颜色已变化', self.command(command, *args, expect=2)['error'])
        self.assertIn('重新核对结果不同', self.command('retry', '--task', failed['task_id'], expect=2)['error'])
        self.assertEqual(self.command('slot-preview', '--session', sid, '--color', 'Blue',
                                      '--output-root', self.output)['entries'][0]['asin'], 'B000000095')

        current = reports.preview(source)
        self.assertNotEqual(old['version'], current['version'])
        reports.apply(current['preview_id'])
        change = self.command('switch-preview', '--session', sid)
        self.command('switch-apply', '--session', sid, '--version', change['version'], '--revision', change['revision'])
        self.assertEqual(image_zip.sku_color('ME123-FBA', 'ME123'), 'FBA')
        expected = {f'B00000009{n}.MAIN.jpg' for n in range(1, 5)}
        for route, overrides in [('slot-run', ()), ('run', ('--mapping', mapping))]:
            result = self.command(route, *args, *overrides)
            with ZipFile(result['zip_files'][0]) as archive:
                self.assertEqual(set(archive.namelist()), expected)
        self.assertEqual(frozen.read_bytes(), original)

    def test_old_compound_color_report_and_frozen_workbook_require_fresh_output(self):
        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        pipeline = Pipeline(sessions)
        source = self.base / 'old-compound.tsv'
        rows = [('SKU', 'ASIN'), ('ME123-Red-S', 'B000000091'), ('ME123-Red-12-Green', 'B000000092')]
        source.write_text(''.join('\t'.join(row) + '\n' for row in rows), encoding='utf8')
        mapping = source.with_suffix('.xlsx')
        book = Workbook()
        try:
            for row in rows:
                book.active.append(row)
            book.save(mapping)
        finally:
            book.close()
        with patch.multiple(catalog_data, CLEANER_SCHEMA=11, sku_color=lambda sku, product: 'Red'):
            old = reports.preview(source)
            reports.apply(old['preview_id'])
            frozen = self.workspace / 'catalogs' / old['version'] / 'catalog.json'
            original = frozen.read_bytes()
            sid = self.open_session('Red')
            with patch.object(Pipeline, 'output_preview_revision', 10):
                images = pipeline.prepare(sid, 'images', output_root=self.output)
                ready = pipeline.start(images['preview_id'], background=False)
                self.assertEqual(ready['status'], 'images-ready', ready)
                prior = pipeline.preview_output(ready['task_id'])
                published = pipeline.pack_output(prior['preview_id'], background=False)
                pending = pipeline.preview_output(ready['task_id'])
                slot = pipeline.exports.prepare(sid, 'package', mapping_override={'Red': ['B000000091', 'B000000092']},
                                                mapping_path=mapping, output_root=self.output)
                with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic write failure')):
                    failed = pipeline.start(slot['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
        archive = Path(published['zip_files'][0])
        delivered = archive.read_bytes()
        for route in ('run', 'slot-run'):
            blocked = self.command(route, '--session', sid, '--output-root', self.output, expect=2)
            self.assertIn('旧颜色已变化', blocked['error'])
        for route, args in [('retry', ('--task', failed['task_id'])),
                            ('output-package', ('--preview-id', pending['preview_id']))]:
            self.assertIn('旧批次的 ASIN 映射无法核验', self.command(route, *args, expect=2)['error'])
        replay = self.command('output-package', '--preview-id', prior['preview_id'])
        self.assertEqual((replay['zip_files'], archive.read_bytes()), ([str(archive)], delivered))
        new = self.command('report-preview', '--source', source)
        self.assertNotEqual(old['version'], new['version'])
        self.command('report-apply', '--preview-id', new['preview_id'])
        switch = self.command('switch-preview', '--session', sid)
        self.command('switch-apply', '--session', sid, '--version', switch['version'], '--revision', switch['revision'])
        task = self.command('slot-run', '--session', sid, '--output-root', self.output)
        with ZipFile(task['zip_files'][0]) as fixed:
            self.assertEqual(fixed.namelist(), ['B000000091.MAIN.jpg'])
        self.assertEqual((frozen.read_bytes(), archive.read_bytes()), (original, delivered))

    def test_active_old_single_digit_size_snapshot_requires_reimport_before_output(self):
        source = self.base / 'historical-single-digit-sizes.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000001\nME123-Red-2\tB000000002\nME123-Red-4\tB000000003\n',
                          encoding='utf8')
        current_parse = catalog_data.sku_color
        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        with patch.multiple(catalog_data, CLEANER_SCHEMA=7, sku_color=lambda sku, product:
                            sku.removeprefix(product + '-') if sku.endswith(('-2', '-4')) else current_parse(sku, product)):
            previous = reports.preview(source)
            reports.apply(previous['preview_id'])
        old_path = self.workspace / 'catalogs' / previous['version'] / 'catalog.json'
        old_bytes = old_path.read_bytes()
        sid = self.open_session('Red')
        for route in ('run', 'slot-run'):
            denied = self.command(route, '--session', sid, '--color', 'Red', '--output-root', self.output, expect=2)
            self.assertIn('重新导入商品报告', denied['error'])
        self.assertFalse(list(self.output.iterdir()))
        newer = self.command('report-preview', '--source', source)
        self.assertNotEqual(newer['version'], previous['version'])
        self.command('report-apply', '--preview-id', newer['preview_id'])
        switch = self.command('switch-preview', '--session', sid)
        self.command('switch-apply', '--session', sid, '--version', switch['version'], '--revision', switch['revision'])
        task = self.command('slot-run', '--session', sid, '--output-root', self.output)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {'B000000001.MAIN.jpg', 'B000000002.MAIN.jpg', 'B000000003.MAIN.jpg'})
        self.assertEqual(old_path.read_bytes(), old_bytes)

    def test_old_catalog_sizes_cannot_silently_omit_asins_from_selected_color(self):
        source = self.base / 'old-plus-sizes.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000001\nME123-Red-1X\tB000000002\n', encoding='utf8')
        current_parse = catalog_data.sku_color
        reports = Reports(Sessions(self.workspace))
        with patch.multiple(catalog_data, CLEANER_SCHEMA=6, sku_color=lambda sku, product:
                            'Red-1X' if sku.endswith('-1X') else current_parse(sku, product)):
            old = reports.preview(source)
            reports.apply(old['preview_id'])
        session = self.open_session('Red')
        for route in ('run', 'slot-run'):
            with self.subTest(route=route):
                rejected = self.command(route, '--session', session, '--color', 'Red',
                                        '--output-root', self.output, expect=2)
                self.assertIn('重新导入商品报告', rejected['error'])
        self.assertFalse(list(self.output.iterdir()))

    def test_v1_order_keeps_workbook_exact_case_with_an_unrelated_active_report(self):
        self.open_session('Red')
        photo = self.root / 'Red.jpg'
        manifest = self.base / 'old-exact-case.json'
        manifest.write_text(json.dumps({
            'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
            'folder_name': self.root.name, 'product': 'ME123', 'unassigned': [],
            'files': [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': image_zip.sha256(photo)}],
            'groups': [{'id': 'g1', 'label': 'Red', 'order': [photo.name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-11-01T00:00:00Z'}],
        }), encoding='utf8')
        mapping = self.base / 'exact-products.xlsx'
        book = Workbook()
        for row in ('SKU', 'ASIN'), ('ME123-Red-M', 'B000000001'), ('me123-Red-M', 'B000000002'):
            book.active.append(row)
        book.save(mapping)
        self.addCleanup(book.close)
        report = self.report_preview('unrelated-active', [('me123-Red-S', 'B000000002')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        args = ('--root', self.root, '--order', manifest, '--mapping', mapping)
        self.assertIn('指定款号与确认清单不同', self.command('package', *args, '--sku', 'me123', expect=2)['error'])
        task = self.command('package', *args)
        self.assertEqual(task['product'], 'ME123')
        with ZipFile(Path(task['zip_output']) / task['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.MAIN.jpg'])
            self.assertEqual(archive.read('B000000001.MAIN.jpg'), photo.read_bytes())

    def test_standalone_and_retained_xlsx_do_not_relabel_a_bound_legacy_order(self):
        self.open_session('Red')
        photo = self.root / 'Red.jpg'
        data = photo.read_bytes()
        order = {'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
                 'folder_name': self.root.name, 'product': 'ME123', 'unassigned': [],
                 'files': [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': image_zip.sha256(photo)}],
                 'groups': [{'id': 'red', 'label': 'Red', 'order': [photo.name], 'excluded': [],
                             'confirmed': True, 'confirmed_at': '2026-12-01T00:00:00Z'}]}
        manifest = self.base / 'legacy-order.json'
        manifest.write_text(json.dumps(order), encoding='utf8')
        mapping = self.base / 'standalone-case-product.xlsx'
        self.temporary_excel(mapping, 'me123', 'B000000042')
        options = ('--root', self.root, '--order', manifest, '--mapping', mapping)

        def standalone(command, *extra, expect=0):
            output = ('--output', self.output) if command == 'build' else ()
            result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'image_zip.py'),
                                     command, '--workspace', str(self.workspace), *map(str, (*options, *output, *extra))],
                                    capture_output=True, text=True, encoding='utf8', timeout=20)
            self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
            return json.loads(result.stdout)

        for command, extra in (('check', ()), ('build', ()), ('build', ('--spu', 'ME123'))):
            with self.subTest(command=command, extra=extra):
                failed = standalone(command, *extra, expect=2)
                self.assertIn('未找到款号 ME123', failed['error'])
        legacy = self.command('package', *options, expect=2)
        self.assertIn('未找到款号 ME123', legacy['error'])
        self.assertFalse(list(self.output.iterdir()))

        self.temporary_excel(mapping, 'ME123', 'B000000041')
        result = standalone('build')
        with ZipFile(Path(result['output']) / result['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B000000041.MAIN.jpg'])
            self.assertEqual(archive.read(archive.namelist()[0]), data)

        order.pop('product')
        manifest.write_text(json.dumps(order), encoding='utf8')
        self.temporary_excel(mapping, 'me123', 'B000000042')
        self.assertIn('--spu', standalone('check', expect=2)['error'])
        for requested in ('me123', 'ME123'):
            built = standalone('build', '--spu', requested)
            with ZipFile(Path(built['output']) / built['packages'][0]['name']) as archive:
                self.assertEqual(archive.namelist(), ['B000000042.MAIN.jpg'])
                self.assertEqual(archive.read(archive.namelist()[0]), data)

        split = self.report_preview('distinct-products', [('ME123-Red-S', 'B000000041'), ('me123-Red-S', 'B000000042')])
        self.command('report-apply', '--preview-id', split['preview_id'])
        previous = {path: path.read_bytes() for path in self.output.rglob('*.zip')}
        for requested, expected in (('ME123', '未找到款号 ME123'), ('Me123', '该款号有多个大小写写法')):
            for command in ('check', 'build'):
                with self.subTest(command=command, requested=requested):
                    self.assertIn(expected, standalone(command, '--spu', requested, expect=2)['error'])
            self.assertIn(expected, self.command('package', *options, '--sku', requested, expect=2)['error'])
        self.assertEqual({path: path.read_bytes() for path in self.output.rglob('*.zip')}, previous)
        for requested, asin in (('me123', 'B000000042'), ('ME123', 'B000000041')):
            self.temporary_excel(mapping, requested, asin)
            self.assertEqual(standalone('check', '--spu', requested)['entries'][0]['asin'], asin)
            built = standalone('build', '--spu', requested)
            archive_path = Path(built['output']) / built['packages'][0]['name']
            with ZipFile(archive_path) as archive:
                self.assertEqual(archive.namelist(), [asin + '.MAIN.jpg'])
                self.assertEqual(archive.read(archive.namelist()[0]), data)

    def test_v2_order_preserves_explicit_slots_when_another_group_is_sequential(self):
        self.open_session('Red', 'Blue')
        manifest = self.base / 'mixed-slots.json'
        photos = [{'path': path.name, 'size': path.stat().st_size, 'sha256': image_zip.sha256(path)}
                  for path in sorted(self.root.glob('*.jpg'))]
        groups = [
            {'id': 'r', 'label': 'Red', 'order': ['Red.jpg'], 'excluded': [], 'slots': {'Red.jpg': 'PT06'}},
            {'id': 'b', 'label': 'Blue', 'order': ['Blue.jpg'], 'excluded': []},
        ]
        order = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                 'folder_name': self.root.name, 'product': 'ME123', 'untouched': [], 'unmarked_policy': 'keep',
                 'files': photos, 'groups': [dict(group, confirmed=True, confirmed_at='2026-11-01T00:00:00Z')
                                            for group in groups]}
        manifest.write_text(json.dumps(order), encoding='utf8')
        mapping = self.base / 'v2-colors.json'
        mapping.write_text(json.dumps({'Red': 'B000000001', 'Blue': 'B000000002'}), encoding='utf8')
        args = ('--root', self.root, '--order', manifest, '--mapping', mapping)
        task = self.command('package', *args)
        with ZipFile(Path(task['zip_output']) / task['packages'][0]['name']) as archive:
            self.assertEqual(set(archive.namelist()), {'B000000001.PT06.jpg', 'B000000002.MAIN.jpg'})
        self.assertIn('--slots', self.command('package', *args, '--mode', 'aux', expect=2)['error'])
        order['groups'][0]['slots'] = None
        manifest.write_text(json.dumps(order), encoding='utf8')
        self.assertIn('内嵌槽位', self.command('package', *args, expect=2)['error'])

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
        review = self.command('open', '--root', self.root, expect=2)['reorder_review']
        self.assertTrue(review['catalog_changed'])
        self.assertEqual(review['unplaced'], ['Dk-Blue-1.jpg'])
        active = self.command('open', '--root', self.root, '--confirm-reorder', review['review_id'])['session_id']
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
        self.assertIn('report-preview', self.command('catalog', '--source', source, entry='workflow.py', expect=2)['error'])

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
                                     (('--sheet', 'Notes Only'), 'Notes Only', '所选 SKU 与子 ASIN 列均为空')):
            with self.subTest(sheet=chosen):
                result = self.command('report-preview', '--source', source, *args)
                self.assertEqual(result['sheets'], ['Wrong Data', 'Notes Only', 'Report'])
                self.assertEqual(result['sheet'], chosen)
                self.assertEqual(result['headers'], ['SKU', 'ASIN', 'Notes'])
                self.assertEqual((result['sku_column'], result['asin_column']), (0, 1))
                self.assertTrue(result['needs_columns'])
                self.assertIn(reason, result['message'])
                self.assertNotIn('preview_id', result)
                self.assertEqual((result['records'], result['issues']), (1, 1))
                self.assertEqual(result['issue_details'][0]['source_row'], 2)
                self.assertIn('missing_or_invalid_sku_asin', result['issue_details'][0]['reasons'])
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

        routes = [('workflow_v34.py', 'report-preview', '--source'),
                  ('workflow.py', 'catalog', '--source'),
                  ('workflow_v34.py', 'preview', '--mapping', '--session', session, '--output-root', self.output),
                  ('workflow_v34.py', 'slot-preview', '--mapping', '--session', session, '--output-root', self.output)]
        for workbook in (empty_zip, bad_sheet):
            for entry, route, file_flag, *args in routes:
                with self.subTest(workbook=workbook.name, route=route):
                    result = self.command(route, file_flag, workbook, *args, entry=entry, expect=2)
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

    def test_incremental_prefix_evidence_matches_a_full_workbook_across_sheets(self):
        path = self.base / 'prefix-colors.xlsx'
        blue = ('ME123-Blue-S', 'B000000002')
        coded_blue = ('ME123-AB-Blue-M', 'B000000003')
        red = ('ME123-AB-Red-S', 'B000000001')
        green = ('ME123-Green-S', 'B000000004')
        book = Workbook()
        book.remove(book.active)
        for name, records in [('Red', [red, green]), ('Blue', [blue, coded_blue]),
                              ('OneColor', [blue, coded_blue, green]), ('All', [red, green, blue, coded_blue]),
                              ('InvalidRed', [(red[0], '')]),
                              ('NoEvidence', [blue, coded_blue, (red[0], '')]),
                              ('ConflictingEvidence', [blue, coded_blue, red, (red[0], 'B000000009')])]:
            sheet = book.create_sheet(name)
            for row in [('SKU', 'Child ASIN'), *records]:
                sheet.append(row)
        book.save(path)
        book.close()

        expected = {'B000000002.MAIN.jpg', 'B000000003.MAIN.jpg'}
        for branch, base_sheet, delta in [('full', 'All', None), ('split', 'Red', 'Blue'),
                                          ('old-ambiguity', 'OneColor', 'Red')]:
            with self.subTest(branch=branch):
                self.workspace = self.base / branch
                preview = self.command('report-preview', '--source', path, '--sheet', base_sheet)
                self.command('report-apply', '--preview-id', preview['preview_id'])
                original = self.workspace / 'catalogs' / preview['version'] / 'catalog.json'
                before = original.read_bytes()
                if base_sheet == 'OneColor':
                    sid = self.open_session('Blue', 'Green')
                    options = ('--session', sid, '--color', 'Blue', '--output-root', self.output)
                    self.assertIn('短前缀', self.command('slot-run', *options, expect=2)['error'])
                    for name in ('InvalidRed', 'Blue'):
                        refused = self.command('catalog', '--incremental', '--source', path, '--sheet', name, expect=2)
                        self.assertIn('没有可用的款号颜色映射', refused['error'])
                if delta:
                    self.command('catalog', '--incremental', '--source', path, '--sheet', delta)
                current = catalog_data.current_catalog(self.workspace)[0]
                self.assertEqual(current['issues'], [])
                sid = self.open_session('Blue')
                result = self.command('slot-run', '--session', sid, '--color', 'Blue', '--output-root', self.output)
                with ZipFile(result['zip_files'][0]) as package:
                    self.assertEqual(set(package.namelist()), expected)
                self.assertEqual(original.read_bytes(), before)
                if branch == 'full':
                    common = ('--session', sid, '--color', 'Blue', '--output-root', self.output, '--mapping', path)
                    for route in ('preview', 'slot-run'):
                        for sheet in ('OneColor', 'NoEvidence', 'ConflictingEvidence'):
                            refused = self.command(route, *common, '--sheet', sheet, expect=2)
                            self.assertIn('短前缀', refused['error'])
                    valid = self.command('slot-run', *common, '--sheet', 'All')
                    with ZipFile(valid['zip_files'][0]) as package:
                        self.assertEqual(set(package.namelist()), expected)

    def test_previous_increment_with_a_missing_variant_requires_resubmission_for_only_that_color(self):
        report = self.report_preview('base', [('ME123-AB-Red-S', 'B000000001'), ('ME123-Green-S', 'B000000004')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        source = self.base / 'increment.csv'
        source.write_text('SKU,ASIN1\nME123-Blue-S,B000000002\nME123-AB-Blue-M,B000000003\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', source)
        previous, snapshot = catalog_data.current_catalog(self.workspace)
        # On disk, the older increment retained the issue but excluded the second Blue SKU.
        missing = previous['records'].pop()
        self.assertEqual(missing['seller_sku'], 'ME123-AB-Blue-M')
        previous.update(catalog_data.build_index(previous['records']))
        catalog_data.flag_catalog_row(missing, previous['issues'], 'ambiguous_color_variant')
        snapshot.write_text(json.dumps(previous), encoding='utf8')
        original = snapshot.read_bytes()
        green = self.base / 'green.csv'
        green.write_text('SKU,ASIN1\nME123-Green-L,B000000005\n', encoding='utf8')
        for changes in ((), (green,)):
            for change in changes:
                self.command('catalog', '--incremental', '--source', change)
            sid = self.open_session('Blue', 'Green')
            for route in ('preview', 'slot-preview'):
                options = ('--session', sid, '--output-root', self.output)
                self.assertIn('ME123-AB-Blue-M', self.command(route, *options, '--color', 'Blue', expect=2)['error'])
                self.command(route, *options, '--color', 'Green')
        self.command('catalog', '--incremental', '--source', source)
        sid = self.open_session('Blue')
        result = self.command('slot-run', '--session', sid, '--color', 'Blue', '--output-root', self.output)
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(set(package.namelist()), {'B000000002.MAIN.jpg', 'B000000003.MAIN.jpg'})
        self.assertEqual(snapshot.read_bytes(), original)

    def test_ambiguous_replacement_keeps_previous_asin_and_does_not_claim_the_ignored_asin(self):
        base = self.report_preview('base', [('ME123-AB-Blue-M', 'B000000001')])
        self.command('report-apply', '--preview-id', base['preview_id'])
        change = self.base / 'change.csv'
        change.write_text('SKU,ASIN1\nME123-Blue-S,B000000002\nME123-AB-Blue-M,B000000003\n'
                          'ME123-Green-S,B000000003\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', change)
        catalog = catalog_data.current_catalog(self.workspace)[0]
        self.assertTrue(any(r['seller_sku'] == 'ME123-AB-Blue-M' and r['asin'] == 'B000000003'
                            and 'ambiguous_variant_update_kept_previous' in r['reasons'] for r in catalog['issues']))
        sid = self.open_session('Green', 'Blue')
        options = ('--session', sid, '--output-root', self.output)
        self.assertIn('短前缀', self.command('slot-run', *options, '--color', 'Blue', expect=2)['error'])
        green = self.command('slot-run', *options, '--color', 'Green')
        with ZipFile(green['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B000000003.MAIN.jpg'])
        change.write_text('SKU,ASIN1\nME123-AB-Red-L,B000000005\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', change)
        switch = self.command('switch-preview', '--session', sid)
        self.command('switch-apply', '--session', sid, '--version', switch['version'], '--revision', switch['revision'])
        blue = self.command('slot-run', *options, '--color', 'Blue')
        with ZipFile(blue['zip_files'][0]) as package:
            self.assertEqual(set(package.namelist()), {'B000000001.MAIN.jpg', 'B000000002.MAIN.jpg'})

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
        for entry, flags in (('workflow.py', ()), ('workflow_v34.py', ('--incremental',))):
            with self.subTest(entry=entry):
                failed = self.command('catalog', '--source', source, *flags, entry=entry, expect=2)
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

    def test_report_flags_cross_product_asins_only_when_colors_disagree(self):
        report = self.report_preview('cross-product-asins', [
            ('ME123-Red-S', 'B000000091'), ('ME456-Blue-S', 'B000000091'),
            ('ME123-Green-S', 'B000000092'), ('ME123-Black-S', 'B000000093'),
            ('ME456-ＢＬＡＣＫ-S', 'B000000093'),
        ])
        self.assertEqual((report['conflicts'], report['usable_mappings']), (2, 3))
        for product in ('ME123', 'ME456'):
            self.assertIn('B000000091', report['conflict_details'][product][0])
            self.assertNotIn('B000000093', str(report['conflict_details'][product]))
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red', 'Green', 'Black')
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        photos = {path.name: path.read_bytes() for path in self.root.iterdir()}
        for command, color in (('run', None), ('run', 'Red'), ('slot-run', 'Red')):
            with self.subTest(command=command, color=color):
                options = ('--color', color) if color else ()
                result = self.command(command, '--session', session, '--output-root', self.output, *options, expect=2)
                self.assertIn('同一 ASIN 在不同款号对应不同颜色：B000000091', result['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, photos)
        for command, color, expected in (('run', 'Green', 'B000000092'), ('slot-run', 'Black', 'B000000093')):
            success = self.command(command, '--session', session, '--output-root', self.output, '--color', color)
            with ZipFile(success['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), [expected + '.MAIN.jpg'])
                self.assertEqual(archive.read(archive.namelist()[0]), photos[color + '.jpg'])

        unchanged = self.base / 'unaffected' / 'ME456'
        unchanged.mkdir(parents=True)
        matching = unchanged / 'Black.jpg'
        Image.new('RGB', (7, 5), 'black').save(matching)
        other = self.command('open', '--root', unchanged)['session_id']
        accepted = self.command('run', '--session', other, '--output-root', self.output)
        with ZipFile(accepted['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000093.MAIN.jpg'])

    def test_cross_product_temporary_mapping_checks_all_supported_sku_separators(self):
        known = self.report_preview('known-products', [('ME123-Red-S', 'B000000001'), ('ME456-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', known['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'cross-separator.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        sheet = book.active
        selected = 'B000000091'
        for row in (('SKU', 'ASIN1'), ('ME123-Red-S', selected), ('ME456-Blue-S', selected)):
            sheet.append(row)
        options = ('--session', session, '--mapping', mapping, '--output-root', self.output)
        for separator in ('-', '_', ' ', '#'):
            sheet['A3'] = 'ME456' + separator + 'Blue-S'
            book.save(mapping)
            for route in ('preview', 'slot-preview'):
                with self.subTest(separator=separator, route=route):
                    refused = self.command(route, *options, expect=2)
                    self.assertIn('同一 ASIN 在不同款号对应不同颜色：' + selected, refused['error'])
        self.assertFalse(list(self.output.iterdir()))
        sheet['A3'] = 'ME456_Red-S'
        book.save(mapping)
        task = self.command('slot-run', *options)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), [selected + '.MAIN.jpg'])

    def test_report_sku_conflicts_preserve_only_structurally_valid_cross_product_claims(self):
        source = self.report_preview('explicit-sku-conflicts', [
            ('ME123-Red-S', 'B000000091'), ('ME123-Green-S', 'B000000094'),
            ('ME456-Blue-S', 'B000000091'), ('ME456-Blue-S', 'B000000092'),
        ])
        self.assertIn('不同款号对应不同颜色：B000000091', ' '.join(source['conflict_details']['ME123']))
        self.command('report-apply', '--preview-id', source['preview_id'])
        session = self.open_session('Red', 'Green')
        options = ('--session', session, '--output-root', self.output)
        for route in ('preview', 'slot-preview'):
            refused = self.command(route, *options, '--color', 'Red', expect=2)
            self.assertIn('同一 ASIN 在不同款号对应不同颜色', refused['error'])
        successful = self.command('slot-run', *options, '--color', 'Green')
        with ZipFile(successful['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000094.MAIN.jpg'])

        legacy = self.base / 'malformed-columns.csv'
        legacy.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000091,B000000091\n'
                          'ME456-Blue-S,B000000091,B000000092\nME456-Blue-S,B000000093,B000000093\n', encoding='utf8')
        self.command('catalog', '--source', legacy, entry='workflow.py')
        switch = self.command('switch-preview', '--session', session)
        self.command('switch-apply', '--session', session, '--version', switch['version'], '--revision', switch['revision'])
        successful = self.command('slot-run', *options, '--color', 'Red')
        with ZipFile(successful['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

    def test_scoped_report_does_not_treat_one_disagreeing_column_as_an_asin_claim(self):
        source = self.base / 'legacy-columns.csv'
        source.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000001,B000000001\n'
                          'ME123-Blue-S,B000000002,B000000002\nME123-Gold-S,B000000001,B000000002\n',
                          encoding='utf8')
        self.command('catalog', '--source', source, entry='workflow.py')
        sid = self.open_session('Red', 'Blue', 'Gold')
        sessions = Sessions(self.workspace)
        state = sessions.load(sid)
        sessions.update(sid, {'revision': state['revision'], 'layout': [
            {**row, 'color': 'Gold', 'position': 1} if row['origin_relative'] == 'Gold.jpg' else row
            for row in state['files']]})
        options = ('--session', sid, '--output-root', self.output)
        for route in ('preview', 'slot-preview'):
            refused = self.command(route, *options, '--color', 'Gold', expect=2)
            self.assertIn('无效数据或冲突', refused['error'])
        for color, asin in [('Red', 'B000000001'), ('Blue', 'B000000002')]:
            task = self.command('slot-run', *options, '--color', color)
            with ZipFile(task['zip_files'][0]) as package:
                self.assertEqual(package.namelist(), [asin + '.MAIN.jpg'])
                self.assertEqual(package.read(package.namelist()[0]), (self.root / (color + '.jpg')).read_bytes())
        source.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000001,B000000001\n'
                          'ME123-Gold-S,B000000001,B000000002\n', encoding='utf8')
        self.command('catalog', '--source', source, entry='workflow.py')
        change = self.command('switch-preview', '--session', sid)
        self.command('switch-apply', '--session', sid, '--version', change['version'], '--revision', change['revision'])
        selected = self.command('preview', *options, '--color', 'Red')
        self.assertEqual(selected['asin_by_color'], {'Red': ['B000000001']})

    def test_incremental_keeps_original_mapping_and_valid_conflict_evidence_until_corrected(self):
        initial = self.report_preview('original-mappings', [
            ('ME123-Red-S', 'B000000001'), ('ME456-Blue-S', 'B000000002'),
        ])
        self.command('report-apply', '--preview-id', initial['preview_id'])
        delta = self.base / 'increment.csv'
        delta.write_text('SKU,ASIN1\nME123-Red-S,B000000091\nME123-Green-S,B000000094\n'
                         'ME456-Blue-S,B000000091\nME456-Blue-S,B000000092\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        current, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual(current['products']['ME456']['colors'], {'Blue': ['B000000002']})
        self.assertEqual({row['asin'] for row in current['sku_conflict_asin_claims']},
                         {'B000000091', 'B000000092'})

        session = self.open_session('Red', 'Green')
        options = ('--session', session, '--output-root', self.output)

        def switch_to_latest():
            switch = self.command('switch-preview', '--session', session)
            self.command('switch-apply', '--session', session, '--version', switch['version'], '--revision', switch['revision'])

        def reject_red():
            for route in ('preview', 'slot-preview'):
                refused = self.command(route, *options, '--color', 'Red', expect=2)
                self.assertIn('同一 ASIN 在不同款号对应不同颜色：B000000091', refused['error'])

        reject_red()
        result = self.command('slot-run', *options, '--color', 'Green')
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000094.MAIN.jpg'])

        delta.write_text('SKU,ASIN1\nME789-Yellow-S,B000000095\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        switch_to_latest()
        reject_red()
        retained = catalog_data.current_catalog(self.workspace)[0]
        saved_claims = {(row['asin'], row['source_sha256']) for row in retained['sku_conflict_asin_claims']}
        diagnostics = {(issue['asin'], issue['source_sha256']) for issue in retained['issues']
                       if issue['seller_sku'] == 'ME456-Blue-S' and 'sku_multiple_asins' in issue['reasons']}
        self.assertEqual(diagnostics, saved_claims)
        self.assertNotIn(image_zip.sha256(delta), {digest for _, digest in diagnostics})

        delta.write_text('SKU,ASIN1\nME456-Blue-S,B000000096\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        switch_to_latest()
        current, _ = catalog_data.current_catalog(self.workspace)
        self.assertNotIn('sku_conflict_asin_claims', current)
        self.assertFalse(any(issue['seller_sku'] == 'ME456-Blue-S' for issue in current['issues']))
        self.assertEqual(current['products']['ME456']['colors'], {'Blue': ['B000000096']})
        result = self.command('slot-run', *options, '--color', 'Red')
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

    def test_incremental_same_product_duplicate_sku_cannot_claim_a_selected_colors_asin(self):
        initial = self.report_preview('same-product', [
            ('ME123-Red-S', 'B000000091'), ('ME123-Blue-S', 'B000000092'), ('ME123-Green-S', 'B000000094')])
        self.command('report-apply', '--preview-id', initial['preview_id'])
        delta = self.base / 'increment.csv'
        delta.write_text('SKU,ASIN1\nME123-Blue-S,B000000091\nME123-Blue-S,B000000093\n'
                         'ME123-Green-S,B000000094\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        sessions = Sessions(self.workspace)
        current = sessions.catalog()
        self.assertEqual({r['asin'] for r in current['sku_conflict_asin_claims']}, {'B000000091', 'B000000093'})
        sid = self.open_session('Red', 'Green')
        options = ('--session', sid, '--output-root', self.output)
        snapshot = self.workspace / 'catalogs' / current['version'] / 'catalog.json'
        original = snapshot.read_bytes()
        for route in ('run', 'slot-run'):
            self.assertIn('同一 ASIN 对应多个颜色：B000000091',
                          self.command(route, *options, '--color', 'Red', expect=2)['error'])
            clean = self.command(route, *options, '--color', 'Green')
            with ZipFile(clean['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['B000000094.MAIN.jpg'])
        pipeline = Pipeline(sessions)
        with (patch.object(catalog_data, 'catalog_asin_conflicts', return_value={}),
              patch.object(Pipeline, 'output_preview_revision', 10)):
            plan = pipeline.exports.prepare(sid, 'package', colors=['Red'], output_root=self.output)
            with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic write failure')):
                failed = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        retry = self.command('retry', '--task', failed['task_id'], expect=2)
        self.assertIn('同一 ASIN 对应多个颜色：B000000091', retry['error'])
        delta.write_text('SKU,ASIN1\nME123-Blue-S,B000000092\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        switch = self.command('switch-preview', '--session', sid)
        self.command('switch-apply', '--session', sid, '--version', switch['version'], '--revision', switch['revision'])
        clean = self.command('slot-run', *options, '--color', 'Red')
        with ZipFile(clean['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
        self.assertEqual(snapshot.read_bytes(), original)

    def test_old_duplicate_sku_claims_verify_original_implicit_asin_columns(self):
        source = self.base / 'legacy-duplicate-sku.csv'
        source.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000091,B000000091\n'
                          'ME123-Green-S,B000000094,B000000094\n'
                          'ME456-Blue-S,B000000091,\nME456-Blue-S,B000000094,B000000094\n', encoding='utf8')
        compare = catalog_data.asin_column_values
        flag = catalog_data.flag_catalog_row

        def old_flag(row, issues, reason):
            flag(row, issues, reason)
            row.pop('sku_conflict_asin_claim', None)

        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 8),
              patch.object(catalog_data, 'asin_column_values', side_effect=lambda row, columns: compare(row, columns) - {''}),
              patch.object(catalog_data, 'flag_catalog_row', side_effect=old_flag)):
            old, directory = catalog_data.update_catalog(source, self.workspace)
        before = (directory / 'catalog.json').read_bytes()
        session = self.open_session('Red', 'Green')
        options = ('--session', session, '--output-root', self.output)
        refused = self.command('slot-preview', *options, '--color', 'Green', expect=2)
        self.assertIn('同一 ASIN 在不同款号对应不同颜色：B000000094', refused['error'])
        task = self.command('slot-run', *options, '--color', 'Red')
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
        self.assertEqual((directory / 'catalog.json').read_bytes(), before)

    def test_explicit_temporary_excel_detects_a_shared_asin_for_disagreeing_products(self):
        report = self.report_preview('pinned-report', [('ME123-Red-S', 'B000000041'), ('ME123-Green-S', 'B000000042')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red', 'Green')
        mapping = self.base / 'cross-product-mapping.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN'), ('ME123-Red-S', 'B000000051'), ('ME456-Blue-S', 'B000000051'),
                    ('ME123_Green-M', 'B000000052'), ('ME456-Ｇｒｅｅｎ-M', 'B000000052')):
            book.active.append(row)
        book.save(mapping)
        options = ('--session', session, '--output-root', self.output, '--mapping', mapping, '--sku', 'ME123')
        for command in ('run', 'slot-run'):
            failed = self.command(command, *options, '--color', 'Red', expect=2)
            self.assertIn('同一 ASIN 在不同款号对应不同颜色：B000000051', failed['error'])
            accepted = self.command(command, *options, '--color', 'Green')
            with ZipFile(accepted['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['B000000052.MAIN.jpg'])

    def test_old_active_cross_product_conflicts_require_no_reimport_and_keep_historical_zip(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        self.report_preview('frozen-cross-product', [
            ('ME123-Red-S', 'B000000091'), ('ME456-Blue-S', 'B000000091'),
            ('ME123-Green-S', 'B000000092'),
        ])
        # Construct the prior importer and outputs in-process with the old rule.
        with patch.object(catalog_data, 'catalog_asin_conflicts', return_value={}):
            source = self.base / 'frozen-cross-product.tsv'
            reports = Reports(sessions)
            pending = reports.preview(source)
            reports.apply(pending['preview_id'])
            self.assertEqual(pending['conflicts'], 0)
            sid = self.open_session('Red')
            with patch.object(Pipeline, 'output_preview_revision', 6):
                images = pipeline.exports.prepare(sid, 'images', colors=['Red'], output_root=self.output)
                task = pipeline.start(images['preview_id'], background=False)
                self.assertEqual(task['status'], 'images-ready', task)
                first = pipeline.preview_output(task['task_id'])
                finished = pipeline.pack_output(first['preview_id'], background=False)
                second = pipeline.preview_output(task['task_id'])
        path = Path(finished['zip_files'][0])
        historical = path.read_bytes()
        catalog_pointer = self.workspace / 'catalog-current.json'
        before = catalog_pointer.read_bytes()
        for command, args in (('slot-run', ('--session', sid, '--output-root', self.output)),
                              ('output-preview', ('--task', task['task_id'])),
                              ('output-package', ('--preview-id', second['preview_id']))):
            refused = self.command(command, *args, expect=2)
            self.assertIn('同一 ASIN 在不同款号对应不同颜色：B000000091', refused['error'])
        self.assertEqual(catalog_pointer.read_bytes(), before)
        replay = self.command('output-package', '--preview-id', first['preview_id'])
        self.assertEqual((replay['zip_files'], path.read_bytes()), ([str(path)], historical))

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

    @unittest.skipUnless(which('node'), 'requires Node for the standalone page script')
    def test_legacy_page_exports_literal_plain_replacement_and_regex_captures(self):
        report = self.report_preview('legacy-page-renames', [('ME123-Red-M', 'B000000081')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        page = self.base / 'legacy-rename.html'
        self.command('page', '--output', page, entry='workflow.py')
        target = self.root / 'Red.red.png'
        Image.new('RGB', (5, 4), 'red').save(target)
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const [page, source] = process.argv.slice(1);
const html = fs.readFileSync(page, 'utf8');
const catalog = html.split('<script type="application/json" id="catalog-data">')[1].split('</script>')[0];
const app = html.split('<script id="order-app">')[1].split('</script>')[0];
const elements = new Map([['catalog-data',{textContent:catalog}]]);
const $ = id => {
  if (!elements.has(id)) elements.set(id,{value:'',addEventListener(){},showModal(){this.open=true;},close(){this.open=false;}});
  return elements.get(id);
};
let blob;
const downloads=[];
const context = vm.createContext({
  document:{getElementById:$,querySelectorAll:()=>[],addEventListener(){},body:{append(){}},
    createElement(){return {click(){downloads.push({file:this.download,blob});},remove(){}};}},
  window:{addEventListener(){}}, structuredClone, crypto:webcrypto, Blob, setTimeout(){},clearTimeout(){},
  URL:{createObjectURL(value){blob=value;return 'blob:local';},revokeObjectURL(){}},
  Image:class{set src(value){if(value)queueMicrotask(()=>this.onload());}},
});
vm.runInContext(app,context);
const bytes=fs.readFileSync(source);
const input=$('folder-input');
input.files=[{name:'Red.red.png',webkitRelativePath:'ME123/Red.red.png',size:bytes.length,
  lastModified:1,arrayBuffer:async()=>Uint8Array.from(bytes).buffer}];
(async()=>{
  await input.onchange({target:input});
  $('check-all').checked=true;
  $('check-all').onchange({target:$('check-all')});
  $('ignore-case').checked=true;
  for (const [mode,find,replacement,target] of [
    ['plain','red','$&-$1-$$-新','$&-$1-$$-新.$&-$1-$$-新.png'],
    ['regex','(red)','$&-$1-$$-新','Red-Red-$-新.red-red-$-新.png'],
  ]) {
    $('replace-mode').value=mode;
    $('find-text').value=find;
    $('replace-text').value=replacement;
    $('replace-preview').onclick();
    assert.equal($('preview-dialog').open,true);
    const preview=$('preview-rows').innerHTML;
    assert(preview.includes(target.replaceAll('&','&amp;')));
    await $('confirmed-export').onclick();
    const downloaded=downloads.at(-1);
    assert.match(downloaded.file,/已确认清单.*\.json$/);
    const order=JSON.parse(await downloaded.blob.text());
    assert.deepEqual(order.renames,[{source:'Red.red.png',target}]);
    assert.equal(order.operation,'rename-only');
    assert.equal(order.files[0].size,bytes.length);
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run([which('node'), '-e', script, str(page), str(target)], capture_output=True,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(which('node'), 'requires Node for the standalone page script')
    def test_legacy_page_switches_product_binding_only_for_the_new_file_selection(self):
        report = self.report_preview('legacy-page-folders', [
            ('ME101-Red-M', 'B000000081'), ('ME102-Red-M', 'B000000091'),
            ('ME103-Red-M', 'B000000082'), ('me103-Red-M', 'B000000083'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        page = self.base / 'legacy-folders.html'
        self.command('page', '--output', page, entry='workflow.py')
        for subdir, color in (('ME101 images', 'red'), ('ME102 images', 'blue'),
                              ('Unknown', 'green'), ('Other unknown', 'purple')):
            folder = self.base / subdir
            folder.mkdir()
            Image.new('RGB', (5, 4), color).save(folder / 'Red.png')
        same_name = [self.base / label / 'Red.png' for label in ('Unknown', 'Other unknown')]
        same_size = max(path.stat().st_size for path in same_name)
        for path in same_name:
            path.write_bytes(path.read_bytes().ljust(same_size, b'\0'))
        order = self.base / 'new-folder-order.json'
        script = '''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const [page, base, output] = process.argv.slice(1);
const html = fs.readFileSync(page, 'utf8');
const catalog = html.split('<script type="application/json" id="catalog-data">')[1].split('</script>')[0];
const app = html.split('<script id="order-app">')[1].split('</script>')[0];
const elements = new Map([['catalog-data', {textContent: catalog}]]);
const element = id => {
  if (!elements.has(id)) elements.set(id, {value:'', addEventListener() {}, showModal() {}, close() {}});
  return elements.get(id);
};
let confirmed = true;
const context = vm.createContext({document:{getElementById:element, querySelectorAll:()=>[], addEventListener() {}},
  window:{addEventListener() {}}, structuredClone, crypto:webcrypto,
  setTimeout() {}, clearTimeout() {}, URL:{createObjectURL:()=> 'blob:example', revokeObjectURL() {}},
  confirm:()=>confirmed,
  Image:class {set src(value) {if(value) queueMicrotask(()=>this.onload());}},
});
vm.runInContext(app, context);
const state = vm.runInContext('state', context);
const fixture = (directory, label=directory) => {
  const source = fs.readFileSync(path.join(base, directory, 'Red.png'));
  return Object.assign(new Blob([source]), {
    name:'Red.png', webkitRelativePath:label+'/Red.png', lastModified:123,
  });
};
const pick = async (...files) => {
  const input = element('folder-input');
  input.value = 'mock folder path';
  input.files = files;
  await input.onchange({target:input});
};
(async () => {
  element('sku-input').value = 'ME101';
  element('sku-button').onclick();
  await pick(fixture('Unknown'));
  assert.equal(state.product, 'ME101');
  await pick(fixture('ME101 images'));
  assert.equal(state.product, 'ME101');
  vm.runInContext('toggle("Red.png")', context);
  confirmed = false;
  await pick(fixture('ME102 images'));
  assert.equal(state.product, 'ME101');
  assert.equal(state.marks.size, 1);
  confirmed = true;
  await pick(fixture('ME102 images'));
  assert.equal(state.product, 'ME102');
  assert.equal(state.pin.product, 'ME102');
  assert.equal(state.pin.colors.Red[0], 'B000000091');
  assert.equal(state.marks.size, 0);
  const exportOrder = await vm.runInContext('toggle("Red.png"); preview(); manifest("confirmed")', context);
  fs.writeFileSync(output, JSON.stringify(exportOrder));

  await pick(fixture('Unknown', 'Me103 ambiguous'));
  assert.equal(state.product, '');
  assert.equal(state.pin, null);
  assert.equal(state.active, null);
  assert.equal(element('sku-input').value, '');
  element('sku-input').value = 'ME101';
  element('sku-button').onclick();
  await pick();
  assert.equal(state.product, 'ME101');
  assert.equal(element('folder-input').value, '');
  await pick(fixture('Unknown','Me103 ambiguous'));
  assert.equal(state.product, 'ME101');
  await pick(fixture('Other unknown','Me103 ambiguous'));
  assert.equal(state.product, '');
  assert.equal(state.pin, null);
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
        result = subprocess.run([which('node'), '-e', script, str(page), str(self.base), str(order)],
                                capture_output=True, text=True, encoding='utf8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        exported = json.loads(order.read_text(encoding='utf8'))
        self.assertEqual((exported['product'], exported['catalog_version']), ('ME102', report['version']))
        root = self.base / 'ME102 images'
        task = self.command('package', '--root', root, '--order', order, entry='workflow.py')
        with ZipFile(Path(task['zip_output']) / task['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.png'])
            self.assertEqual(archive.read('B000000091.MAIN.png'), (root / 'Red.png').read_bytes())

    @unittest.skipUnless(os.name == 'nt', 'Windows directory-link locality')
    def test_report_apply_rechecks_source_directory_before_reading_report(self):
        reports = Reports(Sessions(self.workspace))
        pending_dir = self.base / 'incoming'
        pending_dir.mkdir()
        source = pending_dir / 'report.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000001\n', encoding='utf8')
        plan = reports.preview(source)
        elsewhere = self.base / 'moved'
        pending_dir.rename(elsewhere)
        pending_dir.symlink_to(elsewhere, target_is_directory=True)
        actual_readlink, actual_open = Path.readlink, Path.open
        def reported_target(path):
            return Path(r'\\example.invalid\archive') if path == pending_dir else actual_readlink(path)
        def guard_read(path, *args, **kwargs):
            if path.name == source.name or path.drive.startswith('\\\\'):
                self.fail('attempted to open the report before rejecting its new location')
            return actual_open(path, *args, **kwargs)
        with patch.object(Path, 'readlink', reported_target), patch.object(Path, 'open', guard_read):
            with self.assertRaisesRegex(image_zip.InputError, '本地'):
                reports.apply(plan['preview_id'])
            with self.assertRaisesRegex(image_zip.InputError, '本地'):
                catalog_data._verify_legacy_asins(str(source), 'digest', None, [])
        self.assertFalse((self.workspace / 'catalog-current.json').exists())

    def test_catalog_checks_workspace_records_before_inspecting_or_creating_them(self):
        import path_identity
        import workflow
        from contextlib import ExitStack

        workspace = self.workspace.resolve()
        sessions = Sessions(workspace)
        reports = Reports(sessions)
        source = self.base / 'report.tsv'
        source.write_text('SKU\tASIN\nME123-Red-S\tB000000001\n', encoding='utf8')
        plan = reports.preview(source)
        reports.apply(plan['preview_id'])
        original_pointer = (workspace / 'catalog-current.json').read_bytes()
        blocked = set()
        real_admission, real_stat, real_mkdir = path_identity.local_input_path, Path.stat, Path.mkdir

        def admit(path, **kwargs):
            if Path(path) in blocked:
                raise image_zip.InputError('模拟工作区记录位置不在本地')
            return real_admission(path, **kwargs)

        def stat(path, *args, **kwargs):
            self.assertNotIn(path, blocked, 'record was inspected before checking its location')
            return real_stat(path, *args, **kwargs)

        def mkdir(path, *args, **kwargs):
            self.assertNotIn(path, blocked, 'record location was created before checking its location')
            return real_mkdir(path, *args, **kwargs)

        with ExitStack() as stack:
            for module in ('catalog_data', 'catalog_v31', 'session_v3', 'workflow'):
                stack.enter_context(patch(module + '.local_input_path', admit, create=True))
            stack.enter_context(patch.object(Path, 'stat', stat))
            stack.enter_context(patch.object(Path, 'mkdir', mkdir))
            snapshot = workspace / 'catalogs' / plan['version'] / 'catalog.json'
            pointer = workspace / 'catalog-current.json'
            for path in (pointer, snapshot):
                blocked = {path}
                with self.subTest(path=path.name):
                    operations = [lambda: sessions.catalog(), lambda: catalog_data.current_catalog(workspace)]
                    if path == pointer:
                        operations.append(lambda: reports.apply(plan['preview_id']))
                    else:
                        operations.append(lambda: workflow.pinned_catalog(workspace, {'catalog_version': plan['version']}))
                    for operation in operations:
                        with self.assertRaisesRegex(image_zip.InputError, '记录位置不在本地'):
                            operation()
            blocked = {reports.staging}
            with self.assertRaisesRegex(image_zip.InputError, '记录位置不在本地'):
                reports.preview(source)

        self.assertEqual((workspace / 'catalog-current.json').read_bytes(), original_pointer)
        self.assertEqual(sessions.catalog()['version'], plan['version'])

    def test_asin_validation_before_unicode_uppercase_and_legacy_recheck(self):
        source = self.base / 'report.tsv'
        malformed, genuine = 'B0000000ß', 'B0000000SS'
        source.write_text(f'SKU\tASIN\nME123-Red-S\t{malformed}\nME456-Blue-M\t b0000000ss \n', encoding='utf8')
        old_upper = lambda row, cols: {str(row[i]).strip().upper() for i in cols}
        reports = Reports(Sessions(self.workspace))
        with patch.object(catalog_data, 'CLEANER_SCHEMA', 12), patch.object(catalog_data, 'asin_column_values', old_upper):
            old = reports.preview(source)
            # The false alias blocks a cross-color mapping, so use the old reader on a single product.
            self.assertEqual(old['usable_mappings'], 0)
            source.write_text(f'SKU\tASIN\nME123-Red-S\t{malformed}\nME456-Blue-M\t b000000001 \n', encoding='utf8')
            old = reports.preview(source)
            reports.apply(old['preview_id'])
        old_catalog, snapshot = catalog_data.current_catalog(self.workspace)
        old_bytes = snapshot.read_bytes()
        self.assertEqual(old_catalog['products']['ME123']['colors']['Red'], [genuine])
        with self.assertRaisesRegex(image_zip.InputError, '旧商品报告的子 ASIN 无法核验'):
            catalog_data.mapping_for(old_catalog, 'ME123')
        with self.assertRaisesRegex(image_zip.InputError, '重新预览'):
            reports.apply(old['preview_id'])
        self.assertEqual(snapshot.read_bytes(), old_bytes)
        delta = self.base / 'delta.tsv'
        delta.write_text('SKU\tASIN\nME456-Blue-M\tB000000002\n', encoding='utf8')
        updated, _ = catalog_data.update_catalog(delta, self.workspace, incremental=True)
        with self.assertRaisesRegex(image_zip.InputError, '旧商品报告的子 ASIN 无法核验'):
            catalog_data.mapping_for(updated, 'ME123')

        fresh = reports.preview(source)
        self.assertEqual(fresh['usable_mappings'], 1)
        self.assertEqual(fresh['issue_details'][0]['asin'], malformed)
        reports.apply(fresh['preview_id'])
        self.assertEqual(catalog_data.mapping_for(catalog_data.current_catalog(self.workspace)[0], 'ME456'),
                         {'Blue': ['B000000001']})
        groups = [{'label': 'Red', 'order': ['sample.png']}]
        book = Workbook()
        book.active.append(('SKU', 'ASIN'))
        book.active.append(('ME123-Red-S', malformed))
        mapping = self.base / 'mapping.xlsx'
        book.save(mapping)
        book.close()
        with self.assertRaisesRegex(image_zip.InputError, '无效或空 ASIN'):
            image_zip.read_mapping(mapping, 'ME123')
        mapping = self.base / 'mapping.json'
        for value in (malformed, 'B00000000ſ', 'B00000000ı'):
            mapping.write_text(json.dumps({'Red': [value]}), encoding='utf8')
            with self.assertRaisesRegex(image_zip.InputError, '无效或空 ASIN'):
                image_zip.normalize_mapping(image_zip.read_mapping(mapping), groups)
        self.assertEqual(image_zip.normalize_mapping({'Red': [' b0000000ss '], 'Blue': [malformed]}, groups),
                         {'red': [genuine]})

    def test_catalog_csv_uses_literal_business_text_and_preserves_historical_exports(self):
        source = self.base / 'business-text.csv'
        source.write_text("SKU,ASIN\nME123-Red-S,B000000001\n=1+1,+2\n@reference,-3\n", encoding='utf8')
        with patch.object(catalog_data.csv_export, 'formula_like', return_value=False):
            old_data, old_dir = catalog_data.update_catalog(source, self.workspace)
        old_files = {path.name: path.read_bytes() for path in old_dir.iterdir()}

        current = self.command('catalog', '--source', source, entry='workflow.py')
        self.assertNotEqual(current['version'], old_data['version'])
        directory = Path(current['output'])
        with (directory / 'sku-asin.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([(r['seller_sku'], r['asin']) for r in rows],
                         [('ME123-Red-S', 'B000000001'), ("'=1+1", "'+2"), ("'@reference", "'-3")])
        data = json.loads((directory / 'catalog.json').read_bytes())
        self.assertEqual(data['records'], old_data['records'])
        self.assertEqual(data['issues'], old_data['issues'])
        self.assertEqual(self.command('catalog', '--source', source, entry='workflow.py')['version'], current['version'])
        self.assertEqual({path.name: path.read_bytes() for path in old_dir.iterdir()}, old_files)

        delta = self.base / 'delta.tsv'
        delta.write_text('SKU\tASIN\nME456-Blue-S\tB000000002\n', encoding='utf8')
        updated = self.command('catalog', '--incremental', '--source', delta)
        with (Path(updated['output']) / 'sku-asin.csv').open(encoding='utf-8-sig', newline='') as stream:
            skus = [row['seller_sku'] for row in csv.DictReader(stream)]
        self.assertCountEqual(skus, ['ME123-Red-S', "'=1+1", "'@reference", 'ME456-Blue-S'])

    def test_full_catalog_reactivation_reports_diff_against_the_active_version(self):
        first, second = self.base / 'original.tsv', self.base / 'updated.tsv'
        for path, rows in (
            (first, [('ME123-Red-S', 'B000000001'), ('ME123-Green-S', 'B000000002')]),
            (second, [('ME123-Red-S', 'B000000003'), ('ME123-Blue-S', 'B000000004'),
                      ('ME123-Pink-S', 'B000000005')]),
        ):
            with path.open('w', encoding='utf8', newline='') as stream:
                csv.writer(stream, delimiter='\t').writerows([('SKU', 'ASIN'), *rows])

        initial = self.command('catalog', '--source', first, entry='workflow.py')
        self.assertEqual(initial['changes'], {'added': 2, 'removed': 0, 'changed': 0})
        snapshot = Path(initial['output'])
        immutable = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in snapshot.iterdir()}
        switched = self.command('catalog', '--source', second, entry='workflow.py')
        self.assertEqual(switched['changes'], {'added': 2, 'removed': 1, 'changed': 1})

        restored = self.command('catalog', '--source', first, entry='workflow.py')
        self.assertEqual(restored['version'], initial['version'])
        self.assertEqual(restored['changes'], {'added': 1, 'removed': 2, 'changed': 1})
        self.assertEqual(catalog_data.current_catalog(self.workspace)[0]['version'], initial['version'])
        repeated = self.command('catalog', '--source', first, entry='workflow.py')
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

    def test_temporary_excel_prefers_complete_product_codes_without_losing_legacy_color_codes(self):
        active = self.report_preview('product-boundaries', [
            ('ME25-Red-S', 'B000000041'), ('ME25_01-Red-M', 'B000000042'),
            ('ME25_09-Red-S', 'B000000043'),
        ])
        self.command('report-apply', '--preview-id', active['preview_id'])
        mapping = self.base / 'mixed-legacy-product-codes.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN'), ('ME25-Red-S', 'B000000051'), ('ME25_01-Red-M', 'B000000052'),
                    ('ME25_Red-M', 'B000000053'), ('ME25-01-Red-L', 'B000000054'),
                    ('ME25_07-M', 'B000000055'), ('ME25_09-M', 'B000000056')):
            book.active.append(row)
        book.save(mapping)
        pinned = Sessions(self.workspace).catalog(active['version'])
        self.assertEqual(image_zip.read_mapping(mapping, 'ME25', known_products=pinned['products']),
                         {'Red': ['B000000051', 'B000000053', 'B000000054'], '07': ['B000000055']})

        names = {asin + '.MAIN.png' for asin in ('B000000051', 'B000000053', 'B000000054')}
        for name, entry, action in (('modern', 'workflow_v34.py', 'run'),
                                    ('modern-slot', 'workflow_v34.py', 'slot-run'),
                                    ('legacy30', 'workflow.py', 'run'),
                                    ('legacy31', 'workflow_v31.py', 'run'),
                                    ('legacy32', 'workflow_v32.py', 'run')):
            with self.subTest(entry=entry, action=action):
                root = self.base / name / 'ME25'
                root.mkdir(parents=True)
                photo = root / 'Red.png'
                Image.new('RGB', (7, 5), 'red').save(photo)
                content = photo.read_bytes()
                sid = self.command('open', '--root', root)['session_id']
                args = ('--session', sid, '--mapping', mapping, '--sku', 'ME25')
                if entry != 'workflow.py':
                    args += ('--output-root', self.output)
                result = self.command(action, *args, entry=entry)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(set(archive.namelist()), names)
                    self.assertEqual({archive.read(name) for name in names}, {content})

        foreign = self.base / 'only-independent.xlsx'
        self.temporary_excel(foreign, 'ME25_01', 'B000000052')
        root = self.base / 'only-short' / 'ME25'
        root.mkdir(parents=True)
        photo = root / 'Red.png'
        Image.new('RGB', (7, 5), 'red').save(photo)
        sid = self.command('open', '--root', root)['session_id']
        original = Sessions(self.workspace).file(sid).read_bytes()
        files = set(self.output.rglob('*.zip'))
        for command in ('run', 'slot-run'):
            refusal = self.command(command, '--session', sid, '--mapping', foreign, '--sku', 'ME25',
                                   '--output-root', self.output, expect=2)
            self.assertIn('未找到款号 ME25', refusal['error'])
        self.assertEqual(Sessions(self.workspace).file(sid).read_bytes(), original)
        self.assertEqual(list(root.iterdir()), [photo])
        self.assertEqual(set(self.output.rglob('*.zip')), files)

        exact = self.base / 'only-long' / 'ME25_01'
        exact.mkdir(parents=True)
        long_photo = exact / 'Red.png'
        Image.new('RGB', (7, 5), 'blue').save(long_photo)
        long_sid = self.command('open', '--root', exact)['session_id']
        selected = self.command('slot-run', '--session', long_sid, '--mapping', foreign, '--sku', 'ME25_01',
                                '--output-root', self.output)
        with ZipFile(selected['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000052.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), long_photo.read_bytes())

    def test_old_mixed_excel_previews_and_repackaging_recheck_product_ownership(self):
        from pipeline_v3 import Pipeline as UnversionedPipeline
        from session_v3 import Sessions as UnversionedSessions

        report = self.report_preview('base-me25', [('ME25-Red-S', 'B000000041')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        mapping = self.base / 'frozen-mixed.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN'), ('ME25-Red-S', 'B000000051'), ('ME25_01-Red-M', 'B000000052')):
            book.active.append(row)
        book.save(mapping)
        root = self.base / 'ME25'
        root.mkdir()
        photo = root / 'Red.png'
        Image.new('RGB', (7, 5), 'red').save(photo)
        content = photo.read_bytes()
        sid = self.command('open', '--root', root)['session_id']
        pipeline = Pipeline(Sessions(self.workspace))
        older = UnversionedPipeline(UnversionedSessions(self.workspace))
        wrong = {'Red': ['B000000051', 'B000000052']}
        plan = older.prepare(sid, 'package', mapping_override=wrong, mapping_path=mapping)
        before = older.sessions.file(sid).read_bytes()
        with self.assertRaisesRegex(image_zip.InputError, '旧批次的 ASIN 映射无法核验'):
            older.start(plan['preview_id'], background=False)
        self.assertEqual(older.sessions.file(sid).read_bytes(), before)
        self.assertEqual(photo.read_bytes(), content)

        with patch.object(Pipeline, 'output_preview_revision', 5):
            old_slot = pipeline.exports.prepare(sid, 'package', mapping_override=wrong, mapping_path=mapping,
                                                output_root=self.output)
            old_images = pipeline.prepare(sid, 'images', mapping_override=wrong, mapping_path=mapping,
                                          output_root=self.output)
            task = pipeline.start(old_images['preview_id'], background=False)
            self.assertEqual(task['status'], 'images-ready')
            old_receipt = pipeline.preview_output(task['task_id'])
            finished = pipeline.pack_output(old_receipt['preview_id'], background=False)
            pending = pipeline.preview_output(task['task_id'])
        original_zip = Path(finished['zip_files'][0])
        original_bytes = original_zip.read_bytes()
        self.assertIn('旧版本的输出预览尚未执行',
                      self.command('slot-run', '--preview-id', old_slot['preview_id'], expect=2)['error'])
        self.assertFalse(Path(old_slot['delivery_root']).exists())
        for command, args in (('output-preview', ('--task', task['task_id'])),
                              ('output-package', ('--preview-id', pending['preview_id']))):
            refused = self.command(command, *args, expect=2)
            self.assertIn('旧批次的 ASIN 映射无法核验', refused['error'])
        replay = self.command('output-package', '--preview-id', old_receipt['preview_id'])
        self.assertEqual((replay['zip_files'], original_zip.read_bytes()), ([str(original_zip)], original_bytes))

        correct = self.command('run', '--session', sid, '--mapping', mapping, '--sku', 'ME25', '--action', 'images',
                               '--output-root', self.output)
        review = self.command('output-preview', '--task', correct['task_id'])
        reviewed = self.command('output-package', '--preview-id', review['preview_id'])
        with ZipFile(reviewed['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000051.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), content)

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

    def test_v32_scoped_excel_mapping_ignores_an_unselected_color_without_an_asin(self):
        report = self.report_preview('v32-scoped', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        sid = self.open_session('Red', 'Blue')
        red, blue = self.root / 'Red.jpg', self.root / 'Blue.jpg'
        red_content = red.read_bytes()
        blue_before = (blue.read_bytes(), blue.stat().st_ino)
        path = self.base / 'v32-scoped.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN'), ('ME123-Red-S', None), ('ME123-Blue-S', 'B000000091')):
            book.active.append(row)
        entry = 'workflow_v32.py'
        options = ('--session', sid, '--color', 'Red', '--mapping', path, '--output-root', self.output)

        book.save(path)
        failed = self.command('preview', *options, entry=entry, expect=2)
        self.assertIn('第 2 行 ASIN 为空', failed['error'])
        book.active['B2'] = 'B000000091'
        book.save(path)
        conflict = self.command('preview', *options, entry=entry, expect=2)
        self.assertIn('所选 ASIN 同时对应范围外颜色', conflict['error'])
        self.assertTrue(red.is_file())
        self.assertEqual((blue.read_bytes(), blue.stat().st_ino), blue_before)
        self.assertFalse(list(self.output.iterdir()))

        book.active['B3'] = None
        book.save(path)
        plan = self.command('preview', *options, entry=entry)
        self.assertEqual(plan['handled_colors'], ['Red'])
        self.assertEqual(plan['output_count'], 1)
        result = self.command('run', '--preview-id', plan['preview_id'], entry=entry)
        self.assertEqual((result['status'], result['task_id']), ('packaged', plan['job_id']))
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
            self.assertEqual(archive.read('B000000091.MAIN.jpg'), red_content)
        self.assertEqual((self.root / 'Red-1.jpg').read_bytes(), red_content)
        self.assertEqual((blue.read_bytes(), blue.stat().st_ino), blue_before)

    def test_v32_confirmed_excel_mapping_uses_the_buffered_output_slots(self):
        from session_v32 import Sessions as ScopedSessions

        report = self.report_preview('v32-manifest', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        sid = self.open_session('Red', 'Blue')
        sessions = ScopedSessions(self.workspace)
        live = sessions.load(sid)
        self.assertTrue(all(row['position'] == 1 for row in live['files']))
        order_state = sessions.update(sid, {'revision': live['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Blue' else row for row in live['files']
        ]}, save=False)
        order = self.base / 'v32-approved.json'
        order.write_text(json.dumps(sessions.export(order_state, confirmed=True)), encoding='utf8')
        draft = sessions.file(sid).read_bytes()
        path = self.base / 'v32-approved.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN'), ('ME123-Red-S', 'B000000091'), ('ME123-Blue-S', None)):
            book.active.append(row)
        book.save(path)

        plan = self.command('preview', '--order', order, '--mapping', path, '--output-root', self.output,
                            entry='workflow_v32.py')
        self.assertEqual(plan['asin_by_color'], {'Red': ['B000000091']})
        self.assertEqual({row['color']: row['slot'] for row in plan['summary']}, {'Blue': None, 'Red': 'MAIN'})
        self.assertEqual(sessions.file(sid).read_bytes(), draft)

    def test_retained_order_replacement_requires_the_confirmed_product_before_run(self):
        report = self.report_preview('replacement-products', [('A42-Red-S', 'B000000041'), ('B42-Red-S', 'B000000042')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        sessions = Sessions(self.workspace)
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(entry=entry):
                root = self.base / Path(entry).stem / 'B42 photos'
                root.mkdir(parents=True)
                photo = root / 'Red.png'
                Image.new('RGB', (7, 5), 'red').save(photo)
                content = photo.read_bytes()
                original = self.command('open', '--root', root)
                approved = self.command('confirm-product', '--session', original['session_id'], '--sku', 'A42')
                order = root.parent / 'confirmed-v3.json'
                order.write_text(json.dumps(sessions.export(approved, confirmed=True)), encoding='utf8')
                sessions.file(original['session_id']).unlink()

                options = ('--order', order)
                if entry != 'workflow.py':
                    options += ('--output-root', self.output)
                absent = self.command('run', *options, entry=entry, expect=2)
                self.assertIn('--session', absent['error'])
                replacement = self.command('open', '--root', root, entry=entry if entry != 'workflow.py' else 'workflow_v34.py')
                sid = replacement['session_id']
                self.assertEqual(replacement['product'], 'B42')
                options += ('--session', sid)
                draft = sessions.file(sid)
                before = draft.read_bytes()
                unconfirmed = self.command('preview', *options, entry=entry, expect=2)
                self.assertIn('confirm-product', unconfirmed['error'])
                self.assertEqual(draft.read_bytes(), before)

                self.command('confirm-product', '--session', sid, '--sku', 'B42')
                before = draft.read_bytes()
                existing_zips = set(self.output.rglob('*.zip')) | set(self.workspace.rglob('*.zip'))
                for command in ('preview', 'run'):
                    refused = self.command(command, *options, entry=entry, expect=2)
                    self.assertIn('补用草稿的已确认款号与清单不同', refused['error'])
                self.assertEqual(draft.read_bytes(), before)
                self.assertEqual(list(root.iterdir()), [photo])
                self.assertEqual(photo.read_bytes(), content)
                self.assertEqual(set(self.output.rglob('*.zip')) | set(self.workspace.rglob('*.zip')), existing_zips)

                self.command('confirm-product', '--session', sid, '--sku', 'A42')
                before = draft.read_bytes()
                self.command('preview', *options, entry=entry)
                self.assertEqual(draft.read_bytes(), before)
                result = self.command('run', *options, entry=entry)
                self.assertEqual(result['session_id'], sid)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000041.MAIN.png'])
                    self.assertEqual(archive.read(archive.namelist()[0]), content)

    def test_retained_order_replacement_keeps_independent_case_siblings_distinct(self):
        both = self.report_preview('independent-case-products', [('ME123-Red-S', 'B000000041'), ('me123-Red-S', 'B000000042')])
        self.command('report-apply', '--preview-id', both['preview_id'])
        original = self.open_session('Red')
        confirmed = self.command('confirm-product', '--session', original, '--sku', 'ME123')
        sessions = Sessions(self.workspace)
        order = self.base / 'exact-confirmed-v3.json'
        order.write_text(json.dumps(sessions.export(confirmed, confirmed=True)), encoding='utf8')
        sessions.file(original).unlink()

        remaining = self.report_preview('one-case-product', [('me123-Red-S', 'B000000042')])
        self.command('report-apply', '--preview-id', remaining['preview_id'])
        replacement = self.command('open', '--root', self.root)['session_id']
        self.command('confirm-product', '--session', replacement, '--sku', 'me123')
        draft = sessions.file(replacement)
        photo = self.root / 'Red.jpg'
        before = draft.read_bytes(), photo.read_bytes()
        for entry in ('workflow_v31.py', 'workflow_v32.py'):
            refused = self.command('run', '--order', order, '--session', replacement,
                                   '--output-root', self.output, entry=entry, expect=2)
            self.assertIn('补用草稿的已确认款号与清单不同', refused['error'])
        self.assertEqual((draft.read_bytes(), photo.read_bytes()), before)
        self.assertFalse(list(self.output.iterdir()))

    def test_retained_run_entries_check_bound_product_before_import_rename_and_output(self):
        from session_v3 import Sessions as LegacySessions

        report = self.report_preview('retained-two-products', [
            ('ME123-Red-S', 'B000000001'), ('B2-Red-S', 'B000000002'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        mapping = self.base / 'retained-two-products.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN'), ('ME123-Red-S', 'B000000091'), ('B2-Red-S', 'B000000092')):
            book.active.append(row)
        book.save(mapping)
        sessions = LegacySessions(self.workspace)
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(entry=entry):
                root = self.base / Path(entry).stem / 'ME123'
                root.mkdir(parents=True)
                photo = root / 'Red.jpg'
                Image.new('RGB', (7, 5), 'red').save(photo)
                content = photo.read_bytes()
                state = self.command('open', '--root', root)
                sid = state['session_id']
                draft = sessions.file(sid)
                before = draft.read_bytes()
                order = root.parent / 'confirmed-v3.json'
                order.write_text(json.dumps(sessions.export(state, confirmed=True)), encoding='utf8')
                arguments = ('--mapping', mapping)
                if entry != 'workflow.py':
                    arguments += ('--output-root', self.output)
                prior_archives = set(self.workspace.rglob('*.zip')) | set(self.output.rglob('*.zip'))
                for command, source in (('preview', ('--session', sid)), ('run', ('--session', sid)),
                                        ('run', ('--order', order))):
                    result = self.command(command, *source, *arguments, '--sku', 'B2', entry=entry, expect=2)
                    self.assertIn('指定款号与当前草稿不同', result['error'])
                self.assertEqual(draft.read_bytes(), before)
                self.assertEqual(list(root.iterdir()), [photo])
                self.assertEqual(photo.read_bytes(), content)
                self.assertEqual(set(self.workspace.rglob('*.zip')) | set(self.output.rglob('*.zip')), prior_archives)
                result = self.command('run', '--order', order, *arguments, '--sku', 'ME123-Red-S', entry=entry)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
                    self.assertEqual(archive.read(archive.namelist()[0]), content)
                self.assertEqual((root / 'Red-1.jpg').read_bytes(), content)

    def test_retained_run_entries_preserve_frozen_case_split_for_temporary_excel(self):
        state = self.case_bound_draft()
        sid = state['session_id']
        mapping = self.base / 'retained-case.xlsx'
        self.temporary_excel(mapping, 'me123', 'B000000092')
        draft = Sessions(self.workspace).file(sid)
        before = draft.read_bytes()
        photo = self.root / 'Red.jpg'
        content = photo.read_bytes()
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(entry=entry):
                arguments = ('--session', sid, '--mapping', mapping)
                if entry != 'workflow.py':
                    arguments += ('--output-root', self.output)
                result = self.command('run', *arguments, entry=entry, expect=2)
                self.assertIn('未找到款号 ME123', result['error'])
                result = self.command('run', *arguments, '--sku', 'me123', entry=entry, expect=2)
                self.assertIn('指定款号与当前草稿不同', result['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [photo])
        self.assertEqual(photo.read_bytes(), content)
        self.assertFalse(list(self.workspace.rglob('*.zip')))
        self.assertFalse(list(self.output.rglob('*.zip')))

    def case_bound_draft(self):
        split = self.report_preview('two-confirmed-case-products', [
            ('ME123-Red-S', 'B000000001'), ('me123-Red-S', 'B000000002'),
        ])
        self.command('report-apply', '--preview-id', split['preview_id'])
        session = self.open_session('Red')
        middle = self.report_preview('one-case-product', [
            ('ME123-Red-S', 'B000000003'), ('B2-Red-S', 'B000000004'),
        ])
        self.command('report-apply', '--preview-id', middle['preview_id'])
        preview = self.command('switch-preview', '--session', session)
        state = self.command('switch-apply', '--session', session, '--version', preview['version'],
                             '--revision', preview['revision'])
        self.assertEqual(state['catalog_version'], middle['version'])
        self.assertEqual(state['exact_product_catalog_version'], split['version'])
        return state

    def temporary_excel(self, path, product, asin):
        book = Workbook()
        try:
            book.active.append(('SKU', 'ASIN'))
            book.active.append((f'{product}-Red-S', asin))
            book.save(path)
        finally:
            book.close()

    def test_current_explicit_sku_checks_frozen_case_before_json_or_report_output(self):
        state = self.case_bound_draft()
        session = state['session_id']
        mapping = self.base / 'other-case.json'
        mapping.write_text(json.dumps({'Red': ['B000000092']}), encoding='utf8')
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        photo = self.root / 'Red.jpg'
        first = photo.read_bytes()
        options = ('--session', session, '--output-root', self.output)
        for route in ('slot-run', 'run'):
            for sku in ('me123', 'me123-Red-S'):
                for overrides in ((), ('--mapping', mapping)):
                    with self.subTest(route=route, sku=sku, temporary=bool(overrides)):
                        result = self.command(route, *options, *overrides, '--sku', sku, expect=2)
                        self.assertIn('款号与当前草稿不同', result['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual(photo.read_bytes(), first)
        self.assertFalse(list(self.output.iterdir()))
        mapping.write_text(json.dumps({'Red': ['B000000091']}), encoding='utf8')
        for route, overrides, asin in (
            ('slot-run', ('--mapping', mapping), 'B000000091'),
            ('run', (), 'B000000003'),
        ):
            result = self.command(route, *options, *overrides, '--sku', 'ME123-Red-S')
            with ZipFile(result['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), [asin + '.MAIN.jpg'])
                self.assertEqual(archive.read(archive.namelist()[0]), first)

    def test_temporary_excel_preserves_exact_product_after_switch(self):
        state = self.case_bound_draft()
        session = state['session_id']
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        photo = (self.root / 'Red.jpg').read_bytes()
        mapping = self.base / 'temporary-other-case.xlsx'
        self.temporary_excel(mapping, 'me123', 'B000000092')
        options = ('--session', session, '--mapping', mapping, '--output-root', self.output)
        for command in ('slot-run', 'run'):
            with self.subTest(command=command):
                result = self.command(command, *options, expect=2)
                self.assertIn('未找到款号 ME123', result['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(list(self.output.iterdir()))

        self.temporary_excel(mapping, 'ME123', 'B000000091')
        for preview, run in (('slot-preview', 'slot-run'), ('preview', 'run')):
            with self.subTest(run=run):
                plan = self.command(preview, *options, '--sku', 'ME123')
                if preview == 'slot-preview':
                    pipeline = Pipeline(Sessions(self.workspace))
                    manifest = self.base / 'frozen-slots.json'
                    manifest.write_text(json.dumps(pipeline.exports.manifest(plan)), encoding='utf8')
                    task = self.command(run, '--order', manifest)
                else:
                    task = self.command(run, '--preview-id', plan['preview_id'])
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
                    self.assertEqual(archive.read(archive.namelist()[0]), photo)

    def test_older_temporary_excel_batch_rechecks_exact_product_before_retry(self):
        state = self.case_bound_draft()
        session = state['session_id']
        pipeline = Pipeline(Sessions(self.workspace))
        photo = (self.root / 'Red.jpg').read_bytes()
        for route, prepare, writer in (
            ('slot-run', pipeline.exports.prepare, 'export_v33.SlotExport._write_archives'),
            ('run', pipeline.prepare, 'archive_stage.write_batch'),
        ):
            for product, expected in (('me123', 'B000000092'), ('ME123', 'B000000091')):
                with self.subTest(route=route, product=product):
                    mapping = self.base / f'{route}-{product}-frozen.xlsx'
                    self.temporary_excel(mapping, product, expected)
                    with patch.object(Pipeline, 'output_preview_revision', 4):
                        plan = prepare(session, 'package', mapping_override={'Red': [expected]},
                                       mapping_path=mapping, output_root=self.output)
                        with patch(writer, side_effect=OSError('simulated prior failure before publishing')):
                            task = pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(task['status'], 'package-failed', task)
                    self.assertIn('simulated prior failure', task['error'])
                    self.assertFalse(Path(plan['delivery_root']).exists())
                    if product == 'me123':
                        refused = self.command('retry', '--task', task['task_id'], expect=2)
                        self.assertIn('旧批次的 ASIN 映射无法核验', refused['error'])
                        self.assertIn('未找到款号 ME123', refused['error'])
                        self.assertFalse(Path(plan['delivery_root']).exists())
                    else:
                        retried = self.command('retry', '--task', task['task_id'])
                        with ZipFile(retried['zip_files'][0]) as archive:
                            self.assertEqual(archive.namelist(), [expected + '.MAIN.jpg'])
                            self.assertEqual(archive.read(archive.namelist()[0]), photo)

    def test_reconfirming_same_product_keeps_prior_exact_product_evidence(self):
        state = self.case_bound_draft()
        session = state['session_id']
        for product in ('ME123', 'me123'):
            with self.subTest(product=product):
                confirmed = self.command('confirm-product', '--session', session, '--sku', product)
                self.assertEqual(confirmed['product'], 'ME123')
                self.assertEqual(confirmed['exact_product_catalog_version'], state['exact_product_catalog_version'])

        latest = self.report_preview('only-the-other-case', [('me123-Red-S', 'B000000002')])
        self.command('report-apply', '--preview-id', latest['preview_id'])
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        for command, args in (('switch-preview', ()), ('switch-apply',
                ('--version', latest['version'], '--revision', confirmed['revision']))):
            refused = self.command(command, '--session', session, *args, expect=2)
            self.assertIn('精确款号 ME123', refused['error'])
        self.assertEqual(draft.read_bytes(), before)
        actual = self.command('slot-run', '--session', session, '--output-root', self.output)
        with ZipFile(actual['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000003.MAIN.jpg'])

        changed = self.command('confirm-product', '--session', session, '--sku', 'B2')
        self.assertEqual(changed['product'], 'B2')
        self.assertNotIn('exact_product_catalog_version', changed)
        alias = self.report_preview('new-product-spelling', [('b2-Red-S', 'B000000005')])
        self.command('report-apply', '--preview-id', alias['preview_id'])
        preview = self.command('switch-preview', '--session', session)
        switched = self.command('switch-apply', '--session', session, '--version', preview['version'],
                                '--revision', preview['revision'])
        self.assertEqual(switched['product'], 'b2')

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

    def test_old_xlsx_snapshot_with_omitted_selected_rows_requires_reimport_before_new_output(self):
        book = Workbook()
        self.addCleanup(book.close)
        book.active['A1'] = 'Not the selected sheet'
        sheet = book.create_sheet('Chosen')
        for row in (('SKU', 'ASIN1'), ('ME123-Red-S', 'B000000091'),
                    ('ME123-Green-S', 'B000000093'), (), ('ME123-Red-M', 'B000000092')):
            sheet.append(row)
        full, stale = self.base / 'full-sheet.xlsx', self.base / 'old-sheet.xlsx'
        book.save(full)
        with ZipFile(full) as source, ZipFile(stale, 'w', ZIP_DEFLATED) as target:
            for name in source.namelist():
                text = source.read(name)
                if name == 'xl/worksheets/sheet2.xml':
                    text, count = re.subn(rb'<dimension ref="A1:B5"', b'<dimension ref="A1:B3"', text)
                    self.assertEqual(count, 1)
                target.writestr(name, text)

        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 9),
              patch.object(catalog_data, 'xlsx_workbook',
                           side_effect=lambda path: image_zip.xlsx_workbook(path, reset_dimensions=False))):
            legacy = reports.preview(stale, sheet='Chosen')
            self.assertEqual(legacy['records'], 2)
            reports.apply(legacy['preview_id'])
        historical_catalog = self.workspace / 'catalogs' / legacy['version'] / 'catalog.json'
        frozen = historical_catalog.read_bytes()
        session = self.open_session('Red', 'Green')
        pipeline = Pipeline(sessions)
        with (patch.object(Pipeline, 'output_preview_revision', 6),
              patch.object(catalog_data, '_legacy_xlsx_records_outside_dimensions', return_value=())):
            old = pipeline.exports.prepare(session, 'package', colors=['Red'], output_root=self.output)
            finished = pipeline.start(old['preview_id'], background=False)
            published = Path(finished['zip_files'][0])
            published_bytes = published.read_bytes()
            failed_plan = pipeline.exports.prepare(session, 'package', colors=['Red'], output_root=self.output)
            with patch.object(pipeline.exports, '_publish', side_effect=OSError('old interrupted export')):
                failed = pipeline.start(failed_plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')

        options = ('--session', session, '--output-root', self.output)
        for route in ('preview', 'slot-preview'):
            refused = self.command(route, *options, '--color', 'Red', expect=2)
            self.assertIn('工作表范围遗漏本次所选颜色的 ASIN：Red', refused['error'])
        refused = self.command('retry', '--task', failed['task_id'], expect=2)
        self.assertIn('工作表范围遗漏本次所选颜色的 ASIN：Red', refused['error'])
        self.assertFalse(Path(failed_plan['delivery_root']).exists())
        green = self.command('slot-run', *options, '--color', 'Green')
        with ZipFile(green['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000093.MAIN.jpg'])
        replay = self.command('slot-run', '--preview-id', old['preview_id'])
        self.assertEqual((replay['zip_files'], published.read_bytes()), ([str(published)], published_bytes))
        self.assertEqual((sessions.load(session)['catalog_version'], historical_catalog.read_bytes()),
                         (legacy['version'], frozen))

        unchanged = stale.read_bytes()
        stale.unlink()
        for route in ('run', 'slot-run'):
            refused = self.command(route, *options, '--color', 'Red', expect=2)
            self.assertIn('旧商品报告的工作表范围无法核验', refused['error'])
        stale.write_bytes(full.read_bytes())
        refused = self.command('slot-run', *options, '--color', 'Red', expect=2)
        self.assertIn('旧商品报告的工作表范围无法核验', refused['error'])

        delta = self.base / 'independent.csv'
        delta.write_text('SKU,ASIN\nME456-Blue-S,B000000096\n', encoding='utf8')
        self.command('catalog', '--source', delta, '--incremental')
        independent = self.base / 'ME456'
        independent.mkdir()
        Image.new('RGB', (7, 5), 'blue').save(independent / 'Blue-1.jpg')
        independent_id = self.command('open', '--root', independent)['session_id']
        task = self.command('slot-run', '--session', independent_id, '--output-root', self.output)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000096.MAIN.jpg'])

        replay = self.command('slot-run', '--preview-id', old['preview_id'])
        self.assertEqual((replay['zip_files'], published.read_bytes()), ([str(published)], published_bytes))
        stale.write_bytes(unchanged)
        current = self.command('report-preview', '--source', stale, '--sheet', 'Chosen')
        self.assertEqual(current['records'], 3)
        self.command('report-apply', '--preview-id', current['preview_id'])
        switch = self.command('switch-preview', '--session', session)
        self.command('switch-apply', '--session', session, '--version', switch['version'], '--revision', switch['revision'])
        stale.unlink()  # The modern snapshot already provides the complete row inventory.
        for preview, run in (('slot-preview', 'slot-run'), ('preview', 'run')):
            plan = self.command(preview, *options, '--color', 'Red')
            task = self.command(run, '--preview-id', plan['preview_id'])
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(set(archive.namelist()), {'B000000091.MAIN.jpg', 'B000000092.MAIN.jpg'})
        self.assertEqual(historical_catalog.read_bytes(), frozen)

    def test_old_xlsx_omission_blocks_only_selected_cross_product_asins_even_after_increment(self):
        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        pipeline = Pipeline(sessions)
        shared = 'B000000091'

        def legacy_workbook(name, retained):
            book = Workbook()
            try:
                for row in (('SKU', 'ASIN1'), retained, (), ('ME124-Blue-S', shared)):
                    book.active.append(row)
                original = self.base / (name + '-original.xlsx')
                book.save(original)
            finally:
                book.close()
            edited = self.base / (name + '.xlsx')
            with ZipFile(original) as source, ZipFile(edited, 'w', ZIP_DEFLATED) as target:
                for member in source.namelist():
                    text = source.read(member)
                    if member == 'xl/worksheets/sheet1.xml':
                        text, count = re.subn(rb'<dimension ref="A1:B4"', b'<dimension ref="A1:B2"', text)
                        self.assertEqual(count, 1)
                    target.writestr(member, text)
            with (patch.object(catalog_data, 'CLEANER_SCHEMA', 9),
                  patch.object(catalog_data, 'xlsx_workbook',
                               side_effect=lambda path: image_zip.xlsx_workbook(path, reset_dimensions=False))):
                old = reports.preview(edited)
                self.assertEqual(old['records'], 1)
                reports.apply(old['preview_id'])
            return edited, self.workspace / 'catalogs' / old['version'] / 'catalog.json'

        def options(session, color):
            return ('--session', session, '--color', color, '--output-root', self.output)

        _, snapshot = legacy_workbook('both-products', ('ME123-Red-S', shared))
        original = snapshot.read_bytes()
        session = self.open_session('Red')
        with (patch.object(Pipeline, 'output_preview_revision', 6),
              patch.object(catalog_data, '_legacy_xlsx_records_outside_dimensions', return_value=())):
            old = pipeline.exports.prepare(session, 'package', colors=['Red'], output_root=self.output)
            finished = pipeline.start(old['preview_id'], background=False)
        published = Path(finished['zip_files'][0])
        before = published.read_bytes()
        for route in ('run', 'slot-run'):
            refused = self.command(route, *options(session, 'Red'), expect=2)
            self.assertIn('工作表范围遗漏冲突行', refused['error'])
            self.assertIn('ME124 · Blue', refused['error'])
        replay = self.command('slot-run', '--preview-id', old['preview_id'])
        self.assertEqual((replay['zip_files'], published.read_bytes(), snapshot.read_bytes()),
                         ([str(published)], before, original))

        inherited, historical = legacy_workbook('only-other-product', ('ME124-Green-S', 'B000000095'))
        inherited_bytes, historical_bytes = inherited.read_bytes(), historical.read_bytes()
        delta = self.base / 'new-product.csv'
        delta.write_text('SKU,ASIN1\nME123-Red-S,B000000091\nME123-Green-S,B000000094\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        root = self.base / 'ME123 after increment'
        root.mkdir()
        for color in ('Red', 'Green'):
            Image.new('RGB', (7, 5), color.lower()).save(root / (color + '.jpg'))
        session = self.command('open', '--root', root)['session_id']
        for route in ('run', 'slot-run'):
            refused = self.command(route, *options(session, 'Red'), expect=2)
            self.assertIn('同一 ASIN 在不同款号对应不同颜色：' + shared, refused['error'])
        green = self.command('slot-run', *options(session, 'Green'))
        with ZipFile(green['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000094.MAIN.jpg'])

        inherited.write_bytes(inherited_bytes + b'report changed')
        self.assertEqual(self.command('slot-preview', *options(session, 'Red'))['asin_count'], 1)
        inherited.write_bytes(inherited_bytes)
        delta.write_text('SKU,ASIN1\nME124-Blue-S,B000000096\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        switch = self.command('switch-preview', '--session', session)
        self.command('switch-apply', '--session', session, '--version', switch['version'], '--revision', switch['revision'])
        for route in ('run', 'slot-run'):
            fixed = self.command(route, *options(session, 'Red'))
            with ZipFile(fixed['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), [shared + '.MAIN.jpg'])
        self.assertEqual(historical.read_bytes(), historical_bytes)

    def test_old_xlsx_omission_blocks_one_selected_asin_shared_with_another_color_of_its_product(self):
        book = Workbook()
        self.addCleanup(book.close)
        for row in (('SKU', 'ASIN1'), ('ME123-Red-S', 'B000000091'),
                    ('ME123-Green-S', 'B000000094'), (), ('ME123-Blue-S', 'B000000091')):
            book.active.append(row)
        original, stale = self.base / 'original.xlsx', self.base / 'stale.xlsx'
        book.save(original)
        with ZipFile(original) as source, ZipFile(stale, 'w', ZIP_DEFLATED) as target:
            for name in source.namelist():
                text = source.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    text, count = re.subn(rb'<dimension ref="A1:B5"', b'<dimension ref="A1:B3"', text)
                    self.assertEqual(count, 1)
                target.writestr(name, text)
        sessions = Sessions(self.workspace)
        reports = Reports(sessions)
        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 9),
              patch.object(catalog_data, 'xlsx_workbook',
                           side_effect=lambda path: image_zip.xlsx_workbook(path, reset_dimensions=False))):
            old = reports.preview(stale)
            self.assertEqual(old['records'], 2)
            reports.apply(old['preview_id'])
        snapshot = self.workspace / 'catalogs' / old['version'] / 'catalog.json'
        frozen = snapshot.read_bytes()
        session = self.open_session('Red', 'Green')
        pipeline = Pipeline(sessions)
        with (patch.object(Pipeline, 'output_preview_revision', 6),
              patch.object(catalog_data, '_legacy_xlsx_records_outside_dimensions', return_value=())):
            saved = pipeline.exports.prepare(session, 'package', colors=['Red'], output_root=self.output)
            finished = pipeline.start(saved['preview_id'], background=False)
        published = Path(finished['zip_files'][0])
        historical = published.read_bytes()
        options = ('--session', session, '--output-root', self.output)
        for route in ('run', 'slot-run'):
            refused = self.command(route, *options, '--color', 'Red', expect=2)
            self.assertIn('同一 ASIN 对应多个颜色：B000000091', refused['error'])
            passed = self.command(route, *options, '--color', 'Green')
            with ZipFile(passed['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['B000000094.MAIN.jpg'])

        current = self.command('report-preview', '--source', stale)
        self.assertEqual(current['records'], 3)
        self.command('report-apply', '--preview-id', current['preview_id'])
        switch = self.command('switch-preview', '--session', session)
        self.command('switch-apply', '--session', session, '--version', switch['version'], '--revision', switch['revision'])
        for route in ('run', 'slot-run'):
            refused = self.command(route, *options, '--color', 'Red', expect=2)
            self.assertIn('所选 ASIN 同时对应范围外颜色', refused['error'])
        replay = self.command('slot-run', '--preview-id', saved['preview_id'])
        self.assertEqual(replay['zip_files'], [str(published)])
        self.assertEqual((published.read_bytes(), snapshot.read_bytes()), (historical, frozen))

    def test_understated_xlsx_dimensions_do_not_hide_rows_from_reports_or_temporary_mappings(self):
        workbook = Workbook()
        self.addCleanup(workbook.close)
        workbook.active.title = 'Products'
        workbook.create_sheet('Notes')['A1'] = 'Ignore this sheet'
        for row in (('SKU', 'ASIN1'), ('ME123-Red-S', 'B000000091'), (), ('ME123-Red-M', 'B000000092')):
            workbook['Products'].append(row)
        original, understated = self.base / 'original.xlsx', self.base / 'understated.xlsx'
        workbook.save(original)
        with ZipFile(original) as full, ZipFile(understated, 'w', ZIP_DEFLATED) as edited:
            for name in full.namelist():
                content = full.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    content, count = re.subn(rb'<dimension ref="A1:B4"', b'<dimension ref="A1:B2"', content)
                    self.assertEqual(count, 1)
                edited.writestr(name, content)

        report = self.command('report-preview', '--source', understated, '--sheet', 'Products')
        self.assertEqual(report['records'], 2)
        self.command('report-apply', '--preview-id', report['preview_id'])
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual([row['source_row'] for row in catalog['records']], [2, 4])
        self.command('catalog', '--source', understated, entry='workflow.py')
        catalog, _ = catalog_data.current_catalog(self.workspace)
        self.assertEqual([row['source_row'] for row in catalog['records']], [2, 4])

        session = self.open_session('Red')
        arguments = ('--session', session, '--mapping', understated, '--sheet', 'Products', '--output-root', self.output)
        expected = {'B000000091.MAIN.jpg', 'B000000092.MAIN.jpg'}
        for preview, run in (('slot-preview', 'slot-run'), ('preview', 'run')):
            plan = self.command(preview, *arguments)
            task = self.command(run, '--preview-id', plan['preview_id'])
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(set(archive.namelist()), expected)

    def test_temporary_excel_without_dimensions_allows_sparse_rows_but_requires_selected_asin(self):
        report = self.report_preview('pinned-sparse-mapping', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        book = Workbook()
        self.addCleanup(book.close)
        source, mapping = self.base / 'full.xlsx', self.base / 'without-dimension.xlsx'
        for row in (('SKU', 'MSKU', 'Child ASIN'), ('ME123-Red-S', None, 'B000000091'), (),
                    ('ME456-Blue-S',)):
            book.active.append(row)

        def save_sparse():
            book.save(source)
            with ZipFile(source) as original, ZipFile(mapping, 'w', ZIP_DEFLATED) as sparse:
                for name in original.namelist():
                    content = original.read(name)
                    if name == 'xl/worksheets/sheet1.xml':
                        content, count = re.subn(rb'<dimension\b[^>]*/>', b'', content)
                        self.assertEqual(count, 1)
                    sparse.writestr(name, content)

        save_sparse()
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        options = ('--session', session, '--mapping', mapping, '--output-root', self.output)
        ordinary = self.command('preview', *options)
        self.assertEqual(ordinary['asin_by_color'], {'Red': ['B000000091']})
        slot = self.command('slot-preview', *options)
        self.assertEqual([entry['target'] for entry in slot['entries']], ['B000000091.MAIN.jpg'])
        self.assertEqual(draft.read_bytes(), before)

        book.active.append(('ME123-Red-L',))
        save_sparse()
        for route in ('preview', 'slot-preview'):
            with self.subTest(route=route):
                result = self.command(route, *options, expect=2)
                self.assertIn('第 5 行 ASIN 为空', result['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(list(self.output.iterdir()))

    def test_full_catalog_rejects_ambiguous_sku_aliases_and_rechecks_activated_legacy_rows(self):
        source = self.base / 'ambiguous-sku.csv'
        source.write_text('Seller SKU,SKU,ASIN\nME124-Red-S,ME123-Red-S,B000000091\n', encoding='utf8')

        def old_columns(headers, numbered_rows):
            # The legacy generic-ASIN parser did not recognize the spaced Seller SKU alias.
            return catalog_data.clean_rows(headers[1:], ((number, row[1:]) for number, row in numbered_rows))

        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 10),
              patch.object(catalog_data, 'clean_full_rows', side_effect=old_columns)):
            old, directory = catalog_data.update_catalog(source, self.workspace)
        self.assertEqual(old['products']['ME123']['colors'], {'Red': ['B000000091']})
        pointer = self.workspace / 'catalog-current.json'
        old_pointer = pointer.read_bytes()
        snapshot = directory / 'catalog.json'
        untouched = snapshot.read_bytes()
        wrong = self.open_session('Red')
        args = ('--output-root', self.output)
        for route in ('run', 'slot-run'):
            result = self.command(route, *args, '--session', wrong, expect=2)
            self.assertIn('原报告的 SKU 列有歧义', result['error'])
        self.assertFalse(list(self.output.iterdir()))

        preview = self.command('report-preview', '--source', source)
        self.assertTrue(preview['needs_columns'])
        self.assertIsNone(preview['sku_column'])
        self.assertEqual(preview['asin_column'], 2)
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py'):
            result = self.command('catalog', '--source', source, entry=entry, expect=2)
            self.assertIn('无法唯一识别 SKU 列', result['error'])
            self.assertEqual(pointer.read_bytes(), old_pointer)

        selected = self.command('report-preview', '--source', source, '--sku-column', 0)
        self.command('report-apply', '--preview-id', selected['preview_id'])
        right_root = self.base / 'ME124'
        right_root.mkdir()
        photo = right_root / 'Red.jpg'
        Image.new('RGB', (7, 5), 'red').save(photo)
        original = photo.read_bytes()
        correct = self.command('open', '--root', right_root)['session_id']
        for route in ('slot-run', 'run'):
            task = self.command(route, *args, '--session', correct)
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])
                self.assertEqual(archive.read('B000000091.MAIN.jpg'), original)
        self.assertEqual(snapshot.read_bytes(), untouched)

    def test_full_catalog_requires_consistent_implicit_asin_columns_but_keeps_explicit_selection(self):
        prior = self.report_preview('prior', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', prior['preview_id'])
        pointer = self.workspace / 'catalog-current.json'
        before = pointer.read_bytes()
        report = self.base / 'legacy-full.csv'
        report.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000081,\n', encoding='utf8')
        failed = self.command('catalog', '--source', report, entry='workflow.py', expect=2)
        self.assertIn('没有可用的款号颜色映射', failed['error'])
        self.assertEqual(pointer.read_bytes(), before)

        report.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000081,B000000091\n', encoding='utf8')
        selected = self.command('report-preview', '--source', report, '--asin-column', 2)
        self.command('report-apply', '--preview-id', selected['preview_id'])
        session = self.open_session('Red')
        task = self.command('slot-run', '--session', session, '--output-root', self.output)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

    def test_older_implicit_full_catalog_rechecks_column_evidence_after_incremental_import(self):
        report = self.base / 'legacy-full-before-fix.csv'
        report.write_text('SKU,ASIN,ASIN1\nME123-Red-S,B000000081,\n'
                          'ME456-Blue-S,B000000092,b000000092\n', encoding='utf8')
        compare = catalog_data.asin_column_values
        with (patch.object(catalog_data, 'CLEANER_SCHEMA', 8),
              patch.object(catalog_data, 'IMPLICIT_ASIN_COLUMNS_SCHEMA', 5),
              patch.object(catalog_data, 'asin_column_values', side_effect=lambda row, columns: compare(row, columns) - {''})):
            old, old_directory = catalog_data.update_catalog(report, self.workspace)
            # The old incremental import selected ASIN1 from the same source.
            # It could replace Blue, but Red was inherited with its old ASIN.
            joined, _ = catalog_data.update_catalog(report, self.workspace, incremental=True, sku_column=0, asin_column=2)
        self.assertEqual(joined['source']['sha256'], old['source']['sha256'])
        self.assertEqual(joined['source']['selection']['asin_column'], 2)
        self.assertEqual(catalog_data.mapping_for(joined, 'ME456'), {'Blue': ['B000000092']})
        frozen = (old_directory / 'catalog.json').read_bytes()
        self.assertEqual(old['products']['ME123']['colors'], {'Red': ['B000000081']})
        session = self.open_session('Red')
        options = ('--session', session, '--output-root', self.output)
        for route in ('preview', 'slot-preview'):
            refused = self.command(route, *options, expect=2)
            self.assertIn('旧商品报告的子 ASIN 无法核验', refused['error'])
        self.assertFalse(list(self.output.iterdir()))

        delta = self.base / 'delta.csv'
        delta.write_text('SKU,ASIN1\nME789-Green-S,B000000093\n', encoding='utf8')
        self.command('catalog', '--incremental', '--source', delta)
        self.assertEqual((old_directory / 'catalog.json').read_bytes(), frozen)
        current, _ = catalog_data.current_catalog(self.workspace)
        with self.assertRaisesRegex(image_zip.InputError, '旧商品报告的子 ASIN 无法核验'):
            catalog_data.mapping_for(current, 'ME123')
        self.assertEqual(catalog_data.mapping_for(current, 'ME456'), {'Blue': ['B000000092']})

    def test_temporary_workbook_checks_all_sku_columns_for_selected_colors_and_asins(self):
        report = self.report_preview('three-products', [
            ('ME123-Red-S', 'B000000091'), ('ME456-Blue-S', 'B000000092'), ('ME789-Blue-S', 'B000000093'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        photo = (self.root / 'Red.jpg').read_bytes()
        mapping = self.base / 'seller-columns.xlsx'
        options = ('--session', session, '--mapping', mapping, '--output-root', self.output, '--color', 'Red')
        selected = 'B000000091'

        def save(rows):
            book = Workbook()
            try:
                for row in rows:
                    book.active.append(row)
                book.save(mapping)
            finally:
                book.close()

        for headers, data, error in (
            (('SKU', 'Seller SKU', 'ASIN'), [('ME123-Red-S', 'ME456-Blue-S', 'B000000092')], '第 2 行 SKU 列不一致'),
            (('SKU', 'MSKU', 'ASIN'), [('ME123-Red-S', 'ME123-Red-S', selected),
                                       ('ME456-Blue-S', 'ME789-Blue-S', selected)], '涉及本次所选 ASIN：' + selected),
            (('Seller SKU', 'seller-sku', 'ASIN'), [('ME123-Red-S', 'ME123-Red-S', selected)], '重复表头'),
        ):
            save([headers, *data])
            for route in ('run', 'slot-run'):
                with self.subTest(headers=headers, route=route):
                    self.assertIn(error, self.command(route, *options, expect=2)['error'])
        self.assertEqual((self.root / 'Red.jpg').read_bytes(), photo)
        self.assertFalse(list(self.output.iterdir()))

        for header in ('Seller SKU', 'Sell SKU', '卖家 SKU', '商家 SKU', '卖家编码'):
            save([(header, 'ASIN'), ('ME123-Red-S', selected)])
            self.assertEqual(image_zip.read_mapping(mapping, 'ME123'), {'Red': [selected]})
        save([('SKU', 'Seller SKU', 'MSKU', 'ASIN'),
              ('ME123-Red-S', 'ME123-Red-S', 'ME123-Red-S', selected),
              (None, 'ME123-Red-M', None, 'B000000094'),
              ('ME456-Blue-S', 'ME789-Blue-S', None, 'B000000095')])
        for route in ('slot-run', 'run'):
            task = self.command(route, *options)
            with ZipFile(task['zip_files'][0]) as archive:
                names = {selected + '.MAIN.jpg', 'B000000094.MAIN.jpg'}
                self.assertEqual(set(archive.namelist()), names)
                self.assertEqual({archive.read(name) for name in names}, {photo})

    def test_older_excel_sku_conflict_is_rechecked_before_retry_and_reviewed_packaging(self):
        report = self.report_preview('sku-aliases', [('ME123-Red-S', 'B000000091'), ('ME456-Blue-S', 'B000000092')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        mapping = self.base / 'old-seller-columns.xlsx'
        book = Workbook()
        try:
            book.active.append(('SKU', 'Seller SKU', 'ASIN'))
            book.active.append(('ME123-Red-S', 'ME456-Blue-S', 'B000000092'))
            book.save(mapping)
        finally:
            book.close()
        pipeline = Pipeline(Sessions(self.workspace))
        options = dict(mapping_override={'Red': ['B000000092']}, mapping_path=mapping, output_root=self.output)
        # Only the historical producer lacked the bound-report ownership check.
        # All retry, review and replay commands below run against current rules.
        with (patch.object(Pipeline, 'output_preview_revision', 9),
              patch.object(catalog_data, 'require_temporary_asin_ownership', return_value=[])):
            images = pipeline.prepare(session, 'images', **options)
            ready = pipeline.start(images['preview_id'], background=False)
            self.assertEqual(ready['status'], 'images-ready', ready)
            published = pipeline.preview_output(ready['task_id'])
            prior = pipeline.pack_output(published['preview_id'], background=False)
            self.assertEqual(prior['status'], 'packaged', prior)
            pending = pipeline.preview_output(ready['task_id'])
            old = pipeline.exports.prepare(session, 'package', **options)
            with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic write failure')):
                failed = pipeline.start(old['preview_id'], background=False)
            self.assertEqual(failed['status'], 'package-failed', failed)
        archive = Path(prior['zip_files'][0])
        original = archive.read_bytes()
        for command, args in (('retry', ('--task', failed['task_id'])),
                              ('output-preview', ('--task', ready['task_id'])),
                              ('output-package', ('--preview-id', pending['preview_id']))):
            refusal = self.command(command, *args, expect=2)
            self.assertIn('旧批次的 ASIN 映射无法核验', refusal['error'])
            self.assertIn('SKU 列不一致', refusal['error'])
        replay = self.command('output-package', '--preview-id', published['preview_id'])
        self.assertEqual(replay['zip_files'], [str(archive)])
        self.assertEqual(list(self.output.rglob('*.zip')), [archive])
        self.assertEqual(archive.read_bytes(), original)

    def test_temporary_workbook_only_blocks_conflicting_generic_values_relevant_to_selected_colors(self):
        pinned = self.report_preview('red-and-blue', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', pinned['preview_id'])
        session = self.open_session('Red', 'Blue')
        mapping = self.base / 'scoped-temporary.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        sheet = book.active
        selected = 'B000000091'
        for row in (('SKU', 'ASIN', 'ASIN1'), ('ME123-Red-S', selected, selected),
                    ('ME123-Blue-S', 'B000000092', None), ('ME456-Yellow-S', 'B000000093', 'B000000094')):
            sheet.append(row)
        book.save(mapping)
        arguments = ('--session', session, '--mapping', mapping, '--output-root', self.output, '--color', 'Red')
        routes = (('slot-preview', 'slot-run'), ('preview', 'run'))
        for preview, run in routes:
            plan = self.command(preview, *arguments)
            task = self.command(run, '--preview-id', plan['preview_id'])
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), [selected + '.MAIN.jpg'])

        for cell in ('B3', 'C4'):
            prior = sheet[cell].value
            sheet[cell] = selected
            book.save(mapping)
            for preview, _ in routes:
                with self.subTest(cell=cell, route=preview):
                    refused = self.command(preview, *arguments, expect=2)
                    self.assertIn('涉及本次所选 ASIN：' + selected, refused['error'])
            sheet[cell] = prior

    def test_temporary_excel_requires_unambiguous_child_asins_in_both_output_routes(self):
        report = self.report_preview('pinned-asin-columns', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        session = self.open_session('Red')
        parent, child = 'B000000081', 'B000000091'
        routes = (('slot-preview', 'slot-run'), ('preview', 'run'))

        def workbook(name, headers, asins):
            path = self.base / (name + '.xlsx')
            book = Workbook()
            try:
                book.active.append(('SKU', *headers))
                book.active.append(('ME123-Red-S', *asins))
                book.save(path)
            finally:
                book.close()
            return ('--session', session, '--mapping', path, '--output-root', self.output)

        for name, headers, asins, error in (
            ('different', ('ASIN', 'ASIN1'), (parent, child), '第 2 行 ASIN 列不一致'),
            ('missing', ('ASIN1', 'ASIN'), (child, None), '第 2 行 ASIN 列不一致'),
            ('only-parent', ('Parent ASIN', '父 ASIN'), (parent, parent), '需要子 ASIN'),
        ):
            options = workbook(name, headers, asins)
            for preview, _ in routes:
                with self.subTest(name=name, route=preview):
                    self.assertIn(error, self.command(preview, *options, expect=2)['error'])
        self.assertFalse(list(self.output.iterdir()))

        for name, headers, asins in (
            ('explicit-child', ('ASIN', 'ASIN1', '子体 ASIN', 'Parent ASIN'), (parent, parent, child, parent)),
            ('agree', ('ASIN', 'ASIN1', '商品 ASIN'), (child.lower(), ' ' + child + ' ', child)),
            ('legacy-child', ('Parent ASIN', 'ASIN1'), (parent, child)),
        ):
            options = workbook(name, headers, asins)
            for preview, run in routes:
                with self.subTest(name=name, route=preview):
                    plan = self.command(preview, *options)
                    task = self.command(run, '--preview-id', plan['preview_id'])
                    with ZipFile(task['zip_files'][0]) as archive:
                        self.assertEqual(archive.namelist(), [child + '.MAIN.jpg'])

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
        current_sheet.append(())
        current_sheet.append((' ', '\t'))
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
        current_sheet['C4'] = None
        book.save(mapping)
        for preview in ('preview', 'slot-preview'):
            self.assertIn('第 4 行 ASIN 为空', self.command(preview, *options, '--sheet', 'Current', expect=2)['error'])
        current_sheet['D3'] = '子 ASIN'
        current_sheet['D4'] = 'B000000092'
        book.save(mapping)
        self.assertIn('多个子 ASIN 列', self.command('slot-preview', *options, '--sheet', 'Current', expect=2)['error'])

    def test_v30_temporary_sheet_survives_a_failed_package_and_ordinary_retry(self):
        report = self.report_preview('default', [('ME123-Red-S', 'B000000001')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        sid = self.open_session('Red')
        workbook = self.base / 'v30.xlsx'
        book = Workbook()
        for sheet, asin in ((book.active, 'B000000081'), (book.create_sheet('Selected'), 'B000000091')):
            sheet.append(('SKU', 'ASIN'))
            sheet.append(('ME123-Red-S', asin))
        book.save(workbook)
        book.close()
        args = ('--session', sid, '--mapping', workbook, '--sheet', 'Selected')
        plan = self.command('preview', *args, entry='workflow.py')
        self.assertEqual(plan['mapping_sheet'], 'Selected')
        self.assertEqual(plan['mapping']['Red'], ['B000000091'])
        code = '''import runpy, sys
from pathlib import Path
from unittest.mock import patch
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
with patch('image_zip.build', side_effect=OSError('synthetic ZIP write failure')):
    runpy.run_path(sys.argv[0], run_name='__main__')
'''
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(SCRIPTS / 'workflow.py'),
                                 'run', '--workspace', str(self.workspace), *map(str, args)],
                                capture_output=True, text=True, encoding='utf8', timeout=30)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        failed = json.loads(result.stdout)
        self.assertEqual(failed['status'], 'package-failed', failed)
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v34.py'):
            error = self.command('retry', '--task', failed['task_id'], '--mapping', workbook,
                                 '--sheet', 'Wrong', entry=entry, expect=2)
            self.assertIn('--sheet', error['error'])
        completed = self.command('retry', '--task', failed['task_id'], entry='workflow.py')
        with ZipFile(completed['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000091.MAIN.jpg'])

    def test_retained_cli_uses_the_selected_excel_sheet_for_ordinary_and_scoped_output(self):
        report = self.report_preview('retained-default', [('ME123-Red-S', 'B000000001'), ('ME123-Blue-S', 'B000000002')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        mapping = self.base / 'retained-multi-sheet.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        book.active.title = 'First'
        chosen = book.create_sheet('Chosen')
        for sheet, red, blue in ((book.active, 'B000000081', 'B000000082'),
                                 (chosen, 'B000000091', 'B000000092')):
            sheet.append(('SKU', 'ASIN'))
            sheet.append(('ME123-Red-S', red))
            sheet.append(('ME123-Blue-S', blue))
        book.save(mapping)
        json_mapping = self.base / 'retained-manual.json'
        json_mapping.write_text(json.dumps({'Red': ['B000000081'], 'Blue': ['B000000082']}), encoding='utf8')

        for entry, scope in (('workflow_v31.py', ()), ('workflow_v32.py', ('--color', 'Red'))):
            with self.subTest(entry=entry):
                root = self.base / Path(entry).stem / 'ME123'
                root.mkdir(parents=True)
                red, blue = root / 'Red 20.png', root / 'Blue 20.png'
                Image.new('RGB', (4, 3), 'red').save(red)
                Image.new('RGB', (4, 3), 'blue').save(blue)
                original = {path.name: path.read_bytes() for path in (red, blue)}
                blue_identity = blue.stat().st_ino
                sid = self.command('open', '--root', root, entry=entry)['session_id']
                options = ('--session', sid, '--output-root', self.output, *scope)
                prior_archives = set(self.output.rglob('*.zip'))

                failed = self.command('run', *options, '--mapping', mapping, '--sheet', 'Missing', entry=entry, expect=2)
                self.assertIn('工作表不存在：Missing', failed['error'])
                for invalid in ((), ('--mapping', json_mapping)):
                    bad_args = self.command('run', *options, *invalid, '--sheet', 'Chosen', entry=entry, expect=2)
                    self.assertIn('--sheet', bad_args['error'])
                self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, original)
                self.assertEqual(set(self.output.rglob('*.zip')), prior_archives)

                options += ('--mapping', mapping, '--sheet', 'Chosen')
                preview = self.command('preview', *options, entry=entry)
                self.assertEqual(preview['mapping_sheet'], 'Chosen')
                if scope:
                    code = '''import runpy, sys
from pathlib import Path
from unittest.mock import patch
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
with patch('archive_stage.ArchiveStage.build', side_effect=OSError('synthetic ZIP staging failure')):
    runpy.run_path(sys.argv[0], run_name='__main__')
'''
                    interrupted = subprocess.run(
                        [sys.executable, '-B', '-X', 'utf8', '-c', code, str(SCRIPTS / entry),
                         'run', '--workspace', str(self.workspace), '--preview-id', preview['preview_id']],
                        capture_output=True, text=True, encoding='utf8', timeout=15, check=False,
                    )
                    self.assertEqual(interrupted.returncode, 2, interrupted.stderr + interrupted.stdout)
                    failed = json.loads(interrupted.stdout)
                    self.assertEqual(failed['status'], 'package-failed', failed)
                    plan_path = self.workspace / 'tasks' / failed['task_id'] / 'plan-v3.json'
                    retained = json.loads(plan_path.read_text(encoding='utf8'))
                    self.assertEqual(retained['mapping_sheet'], 'Chosen')
                    # Exercise the older-plan recheck, which rereads the frozen worksheet.
                    retained['output_preview_revision'] = 1
                    plan_path.write_text(json.dumps(retained), encoding='utf8')
                    result = self.command('retry', '--task', failed['task_id'], entry=entry)
                    expected = {'B000000091.MAIN.png': original[red.name]}
                    self.assertEqual((blue.read_bytes(), blue.stat().st_ino), (original[blue.name], blue_identity))
                else:
                    legacy = self.command('preview', '--session', sid, '--mapping', mapping, '--sheet', 'Chosen',
                                          entry='workflow.py')
                    self.assertEqual(legacy['mapping_sheet'], 'Chosen')
                    result = self.command('run', *options, entry=entry)
                    expected = {'B000000091.MAIN.png': original[red.name], 'B000000092.MAIN.png': original[blue.name]}
                self.assertEqual(result['status'], 'packaged', result)
                plan_path = self.workspace / 'tasks' / result['task_id'] / 'plan-v3.json'
                self.assertEqual(json.loads(plan_path.read_text(encoding='utf8'))['mapping_sheet'], 'Chosen')
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual({name: archive.read(name) for name in archive.namelist()}, expected)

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

    def test_temporary_mapping_cannot_replace_the_only_known_color_with_different_punctuation(self):
        report = self.report_preview('only-blue-green', [('ME123-Blue-Green-S', 'B000000011')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        photo = self.root / 'Blue-Green-1.png'
        Image.new('RGB', (7, 5), 'blue').save(photo)
        original = photo.read_bytes()
        session = self.command('open', '--root', self.root)['session_id']
        draft = Sessions(self.workspace).file(session)
        saved = draft.read_bytes()
        manifest = self.base / 'legacy-confirmation.json'
        manifest.write_text(json.dumps({'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
            'folder_name': self.root.name, 'product': 'ME123', 'unassigned': [],
            'files': [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': image_zip.sha256(photo)}],
            'groups': [{'id': 'blue-green', 'label': 'Blue-Green', 'order': [photo.name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-12-01T00:00:00Z'}]}), encoding='utf8')
        temporary_json, workbook = self.base / 'temporary.json', self.base / 'temporary.xlsx'
        foreign_asin, intended_asin = 'B000000012', 'B000000013'

        def write_mappings(json_color, xlsx_color, asin):
            temporary_json.write_text(json.dumps({json_color: [asin]}), encoding='utf8')
            book = Workbook()
            try:
                book.active.append(('SKU', 'ASIN1'))
                book.active.append((f'ME123-{xlsx_color}-S', asin))
                book.save(workbook)
            finally:
                book.close()

        def standalone(mapping, expected):
            result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'image_zip.py'),
                'build', '--workspace', str(self.workspace), '--root', str(self.root), '--order', str(manifest), '--mapping', str(mapping),
                '--output', str(self.output)], capture_output=True, text=True, encoding='utf8', timeout=15)
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            return json.loads(result.stdout)

        write_mappings('BlueGreen', 'BlueGreen', foreign_asin)
        error = '映射颜色与排图颜色存在标点冲突'
        for mapping in (temporary_json, workbook):
            with self.subTest(mapping=mapping.suffix):
                options = ('--session', session, '--mapping', mapping)
                for route in ('preview', 'slot-preview'):
                    self.assertIn(error, self.command(route, *options, '--output-root', self.output, expect=2)['error'])
                for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
                    args = () if entry == 'workflow.py' else ('--output-root', self.output)
                    self.assertIn(error, self.command('run', *options, *args, entry=entry, expect=2)['error'])
                self.assertIn(error, standalone(mapping, 2)['error'])
        self.assertEqual(draft.read_bytes(), saved)
        self.assertEqual(photo.read_bytes(), original)
        self.assertFalse(list(self.output.iterdir()))

        write_mappings(' ＢＬＵＥ－ ｇｒｅｅｎ ', 'ｂＬＵＥ - ｇｒｅｅｎ', intended_asin)
        for mapping in (temporary_json, workbook):
            with self.subTest(mapping=mapping.suffix):
                task = standalone(mapping, 0)
                with ZipFile(Path(task['output']) / task['packages'][0]['name']) as archive:
                    self.assertEqual(archive.read(intended_asin + '.MAIN.png'), original)
                plan = self.command('slot-preview', '--session', session, '--mapping', mapping, '--output-root', self.output)
                self.assertEqual(plan['entries'][0]['target'], intended_asin + '.MAIN.png')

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

    def test_slot_color_selection_keeps_punctuation_and_allows_cosmetic_aliases(self):
        report = self.report_preview('only-hyphenated-color', [('ME123-Blue-Green-S', 'B000000011')])
        self.command('report-apply', '--preview-id', report['preview_id'])
        photo = self.root / 'Blue-Green-1.png'
        Image.new('RGB', (7, 5), 'blue').save(photo)
        session = self.command('open', '--root', self.root)['session_id']
        mapping = self.base / 'hyphenated-temporary.xlsx'
        book = Workbook()
        self.addCleanup(book.close)
        book.active.append(('SKU', 'ASIN'))
        book.active.append(('ME123-Blue-Green-L', 'B000000012'))
        book.save(mapping)
        options = ('--session', session, '--output-root', self.output)
        draft = Sessions(self.workspace).file(session)
        before = draft.read_bytes()
        for extra in ((), ('--mapping', mapping)):
            for route in ('slot-preview', 'slot-run'):
                failed = self.command(route, *options, *extra, '--color', 'BlueGreen', expect=2)
                self.assertIn('找不到唯一的有图颜色：BlueGreen', failed['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(list(self.output.iterdir()))

        for alias, extra, asin in (('blue-green', (), 'B000000011'),
                                    ('ＢＬＵＥ－ＧＲＥＥＮ ', ('--mapping', mapping), 'B000000012')):
            plan = self.command('slot-preview', *options, *extra, '--color', alias)
            self.assertEqual(plan['colors'], ['Blue-Green'])
            task = self.command('slot-run', '--preview-id', plan['preview_id'])
            with ZipFile(task['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), [asin + '.MAIN.png'])
                self.assertEqual(archive.read(archive.namelist()[0]), photo.read_bytes())

    def test_scoped_report_packages_a_valid_color_despite_an_invalid_punctuation_variant(self):
        target_asin = 'B000000091'
        report = self.report_preview('mixed-color-spellings', [
            ('ME123-BlueGreen-S', target_asin), ('ME123-Blue-Green-S', ''),
            ('ME123-Red-S', 'B000000092'),
        ])
        self.assertEqual(report['usable_mappings'], 2)
        self.command('report-apply', '--preview-id', report['preview_id'])
        target = self.root / 'BlueGreen-1.png'
        other = self.root / 'Blue-Green-1.png'
        Image.new('RGB', (7, 5), 'blue').save(target)
        Image.new('RGB', (7, 5), 'green').save(other)
        Image.new('RGB', (7, 5), 'red').save(self.root / 'Red-1.png')
        target_bytes, other_bytes = target.read_bytes(), other.read_bytes()
        opened = self.command('open', '--root', self.root)
        sid = opened['session_id']
        sessions = Sessions(self.workspace)
        state = sessions.load(sid)
        layout = [{**row, 'color': 'Blue-Green', 'position': 1}
                  if Path(row['source_path']) == other else row for row in state['files']]
        sessions.update(sid, {'revision': state['revision'], 'layout': layout})
        args = ('--session', sid, '--output-root', self.output)
        for route in ('slot-run', 'run'):
            with self.subTest(route=route):
                rejected = self.command(route, *args, '--color', 'Blue-Green', expect=2)
                self.assertIn('所选颜色的 SKU/ASIN 存在无效数据', rejected['error'])
                task = self.command(route, *args, '--color', 'Ｂｌｕｅ Ｇｒｅｅｎ')
                with ZipFile(task['zip_files'][0]) as archive:
                    name = target_asin + '.MAIN.png'
                    self.assertEqual(archive.namelist(), [name])
                    self.assertEqual(archive.read(name), target_bytes)
                self.assertEqual(other.read_bytes(), other_bytes)

    def test_scoped_report_does_not_ignore_an_asin_claim_by_a_punctuation_variant(self):
        report = self.report_preview('shared-asin-punctuation-variants', [
            ('ME123-BlueGreen-S', 'B000000091'), ('ME123-Blue-Green-S', 'B000000091'),
            ('ME123-Red-S', 'B000000092'),
        ])
        self.assertEqual(report['usable_mappings'], 1)
        self.command('report-apply', '--preview-id', report['preview_id'])
        Image.new('RGB', (7, 5), 'blue').save(self.root / 'BlueGreen-1.png')
        sid = self.command('open', '--root', self.root)['session_id']
        args = ('--session', sid, '--output-root', self.output, '--color', 'BlueGreen')
        for route in ('run', 'slot-run'):
            with self.subTest(route=route):
                rejected = self.command(route, *args, expect=2)
                self.assertIn('所选 ASIN 同时对应范围外颜色', rejected['error'])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_scoped_temporary_mapping_keeps_exact_punctuation_colors_separate(self):
        rows = [('ME123-BlueGreen-S', 'B000000091'), ('ME123-Blue-Green-S', 'B000000092')]
        report = self.report_preview('exact-punctuation-colors', rows)
        self.command('report-apply', '--preview-id', report['preview_id'])
        target, other = self.root / 'selected.png', self.root / 'outside.png'
        Image.new('RGB', (7, 5), 'blue').save(target)
        Image.new('RGB', (7, 5), 'green').save(other)
        target_bytes, other_bytes = target.read_bytes(), other.read_bytes()
        sid = self.command('open', '--root', self.root)['session_id']
        sessions = Sessions(self.workspace)
        state = sessions.load(sid)
        layout = [{**row, 'color': 'BlueGreen' if Path(row['source_path']) == target else 'Blue-Green', 'position': 1}
                  for row in state['files']]
        sessions.update(sid, {'revision': state['revision'], 'layout': layout})
        options = ('--session', sid, '--output-root', self.output, '--color', 'BlueGreen')
        workbook, manual = self.base / 'selected.xlsx', self.base / 'selected.json'

        def write_mappings(other_asin):
            book = Workbook()
            book.active.append(('Seller SKU', 'Child ASIN'))
            book.active.append(rows[0])
            book.active.append((rows[1][0], other_asin))
            book.save(workbook)
            book.close()
            manual.write_text(json.dumps({'BlueGreen': rows[0][1], 'Blue-Green': other_asin}), encoding='utf8')

        write_mappings(rows[1][1])
        expected = 'B000000091.MAIN.png'
        for route in ('slot-run', 'run'):
            for mapping in (workbook, manual):
                with self.subTest(route=route, mapping=mapping.suffix):
                    task = self.command(route, *options, '--mapping', mapping)
                    with ZipFile(task['zip_files'][0]) as package:
                        self.assertEqual(package.namelist(), [expected])
                        self.assertEqual(package.read(expected), target_bytes)
                    self.assertEqual(other.read_bytes(), other_bytes)

        deliveries = set(self.output.iterdir())
        write_mappings(rows[0][1])
        for route in ('slot-run', 'run'):
            for mapping in (workbook, manual):
                with self.subTest(route=route, mapping=mapping.suffix):
                    refused = self.command(route, *options, '--mapping', mapping, expect=2)
                    self.assertIn('范围外颜色', refused['error'])
        self.assertEqual(set(self.output.iterdir()), deliveries)
        self.assertEqual(other.read_bytes(), other_bytes)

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

    def test_temporary_json_checks_sku_and_only_the_asins_selected_for_output(self):
        report = self.report_preview('two-products', [
            ('ME123-Red-S', 'B000000011'), ('ME124-Red-S', 'B000000012'),
            ('ME123-Red-M', 'B000000014'), ('ME124-Red-M', 'B000000014'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        photo = self.root / 'Red-1.jpg'
        Image.new('RGB', (7, 5), 'red').save(photo)
        sid = self.command('open', '--root', self.root)['session_id']
        mapping = self.base / 'temporary.json'
        mapping.write_text(json.dumps({'Red': ['B000000012']}), encoding='utf8')
        options = ('--session', sid, '--mapping', mapping)
        for route in ('preview', 'slot-preview'):
            args = (*options, '--output-root', self.output)
            refused = self.command(route, *args, '--sku', 'ME124', expect=2)
            self.assertIn('临时 JSON 映射的款号与当前草稿不同', refused['error'])
            for sku in ((), ('--sku', 'ME123-Red-S')):
                refused = self.command(route, *args, *sku, expect=2)
                self.assertIn('ASIN B000000012 已归属其他款号（ME124）', refused['error'])
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            args = () if entry == 'workflow.py' else ('--output-root', self.output)
            refused = self.command('preview', *options, *args, entry=entry, expect=2)
            self.assertIn('ASIN B000000012 已归属其他款号（ME124）', refused['error'])
        self.assertFalse(list(self.output.iterdir()))
        self.assertFalse(list((self.workspace / 'previews-v3').glob('*.json')))

        mapping.write_text(json.dumps({'Red': ['B000000013', 'B000000014'], 'Blue': 'B000000012'}), encoding='utf8')
        original = (self.root / 'Red-1.jpg').read_bytes()
        for route in ('slot-run', 'run'):
            done = self.command(route, *options, '--output-root', self.output, '--sku', 'ME123-Red-S')
            with ZipFile(done['zip_files'][0]) as archive:
                self.assertEqual(set(archive.namelist()), {'B000000013.MAIN.jpg', 'B000000014.MAIN.jpg'})
                self.assertTrue(all(archive.read(name) == original for name in archive.namelist()))

    def test_bound_legacy_package_checks_selected_json_asin_ownership(self):
        report = self.report_preview('legacy-owners', [
            ('ME123-Red-S', 'B000000011'), ('ME124-Red-S', 'B000000012'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        photo = self.root / 'Red-1.jpg'
        Image.new('RGB', (7, 5), 'red').save(photo)
        order = self.base / 'confirmed-v1.json'
        order.write_text(json.dumps({
            'format': 'glassbox-image-order', 'format_version': 1, 'kind': 'confirmed',
            'folder_name': self.root.name, 'product': 'ME123', 'catalog_version': report['version'],
            'unassigned': [], 'files': [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': image_zip.sha256(photo)}],
            'groups': [{'id': 'red', 'label': 'Red', 'order': [photo.name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2026-12-01T00:00:00Z'}],
        }), encoding='utf8')
        mapping = self.base / 'legacy-map.json'
        args = ('--root', self.root, '--order', order, '--mapping', mapping)
        mapping.write_text(json.dumps({'Red': 'B000000012'}), encoding='utf8')
        for entry, route, output in (('workflow.py', 'package', ()), ('image_zip.py', 'check', ()),
                                      ('image_zip.py', 'build', ('--output', self.output))):
            refused = self.command(route, *args, *output, entry=entry, expect=2)
            self.assertIn('ASIN B000000012 已归属其他款号（ME124）', refused['error'])
        self.assertFalse(list(self.output.iterdir()))
        self.assertFalse(list((self.workspace / 'tasks').glob('*/task.json')))

        mapping.write_text(json.dumps({'Red': 'B000000019', 'Blue': 'B000000012'}), encoding='utf8')
        done = self.command('package', *args, entry='workflow.py')
        with ZipFile(Path(done['zip_output']) / done['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['B000000019.MAIN.jpg'])
            self.assertEqual(archive.read(archive.namelist()[0]), photo.read_bytes())

    def test_json_asin_ownership_is_rechecked_before_retrying_older_failed_outputs(self):
        report = self.report_preview('frozen-owners', [
            ('ME123-Red-S', 'B000000011'), ('ME124-Red-S', 'B000000012'),
        ])
        self.command('report-apply', '--preview-id', report['preview_id'])
        photo = self.root / 'Red-1.jpg'
        Image.new('RGB', (7, 5), 'red').save(photo)
        sid = self.command('open', '--root', self.root)['session_id']
        original = photo.read_bytes()
        for route, writer in (('preview', 'archive_stage.write_batch'), ('slot-preview', 'image_zip.write_archives')):
            with self.subTest(route=route):
                for asin, expected in (('B000000012', 2), ('B000000019', 0)):
                    mapping = self.base / f'{route}-{asin}.json'
                    mapping.write_text(json.dumps({'Red': asin}), encoding='utf8')
                    previous = self.command(route, '--session', sid, '--output-root', self.output,
                                            '--mapping', mapping, scripts=OLD_SCRIPTS)
                    failed = self.fail_with_old_engine(previous, writer)
                    retried = self.command('retry', '--task', failed['task_id'], expect=expected)
                    if expected:
                        self.assertIn('ASIN B000000012 已归属其他款号（ME124）', retried['error'])
                        self.assertFalse(Path(previous['delivery_root']).exists())
                    else:
                        with ZipFile(retried['zip_files'][0]) as archive:
                            self.assertEqual(archive.namelist(), ['B000000019.MAIN.jpg'])
                            self.assertEqual(archive.read(archive.namelist()[0]), original)
                    self.assertEqual(photo.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
