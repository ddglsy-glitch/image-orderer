"""Exercise CLI dispatch and batch ordering with synthetic local images."""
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
                original_hash = sha256(blue)
                original_identity = blue.stat().st_ino
                state = sessions.open_root(photos)
                sessions.update(state['session_id'], {'revision': state['revision'], 'layout': state['files'],
                                                       'scope': {'mode': 'colors', 'colors': ['Red']}})

                completed = self.cli(*prefix, 'run', '--session', state['session_id'], '--only-organize',
                                     script='workflow_v32.py')
                self.assertEqual(completed['status'], 'organized')
                self.assertEqual(sorted(path.name for path in photos.iterdir()), ['Blue 20.png', 'Red-1.png'])
                self.assertEqual((sha256(blue), blue.stat().st_ino), (original_hash, original_identity))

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
rename = Path.rename

def stop_after_staging_picture(path, target):
    result = rename(path, target)
    if Path(target).name.startswith('.__glassbox_v3_'):
        os._exit(73)
    return result

Path.rename = stop_after_staging_picture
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

        for args in ([], ['--session', sid]):
            with self.subTest(scope=args):
                view = self.cli('--workspace', self.workspace, 'status', *args)
                self.assertEqual([row['task_id'] for row in view['recent_tasks']], [valid['task_id']])
                self.assertEqual([row['task_id'] for row in view['recent_preparations']], [valid_prep['task_id']])
                warnings = {row['task_id']: row['error'] for row in view['status_warnings']}
                self.assertEqual(warnings.keys(), {broken.name, broken_prep.name})
                self.assertTrue(all('无法读取批次记录' in error for error in warnings.values()))
                if args:
                    links = view['session_batches']
                    self.assertEqual(links['visible_job'], valid['task_id'])
                    self.assertIn(broken.name, links['batch_status_warnings'])

    def test_prefixed_legacy_command_and_explicit_old_rename_record(self):
        destination = self.photos / 'Red approved.png'
        order = self.base / 'legacy manifest.json'
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                    'folder_name': self.photos.name, 'operation': 'rename-only',
                    'files': [{'path': self.original.name, 'size': self.original.stat().st_size,
                               'sha256': sha256(self.original)}],
                    'renames': [{'source': self.original.name, 'target': destination.name}]}
        order.write_text(json.dumps(manifest), encoding='utf8')
        checked = self.cli('--workspace', self.workspace, 'check', '--root', self.photos, '--order', order)
        self.assertEqual(checked['status'], 'passed')
        task = self.cli(f'--workspace={self.workspace}', 'rename', '--root', self.photos, '--order', order)
        self.assertEqual(task['status'], 'renamed')
        self.assertTrue(destination.is_file())
        restored = self.cli('--workspace', self.workspace, 'undo', '--record', task['rename_record'])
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
save = pipeline_v3.durable_json
def interrupt(path, data):
    if path == record and data.get('status') == 'undone':
        os._exit(73)
    save(path, data)
sys.argv = ['workflow_v34', *sys.argv[3:]]
with patch.object(pipeline_v3, 'durable_json', interrupt):
    raise SystemExit(main())
"""
                    run = subprocess.run(
                        [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), first['record'],
                         '--workspace', str(self.workspace), 'undo', '--task', first_id],
                        capture_output=True, encoding='utf-8', timeout=30,
                    )
                    self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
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
