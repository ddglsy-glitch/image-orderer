"""Check that a bad report or temporary mapping cannot authorize wrong ASINs."""
from contextlib import redirect_stdout
import csv
from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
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
                                          entry='workflow.py', expect=2)
                    self.assertIn('仅用于 catalog', legacy['error'])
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
