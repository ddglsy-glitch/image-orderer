"""Exercise the public CLI in process with a disposable, local two-color catalog."""
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/scripts'))
import workflow
import workflow_v34
from catalog_v31 import Reports
from session_v34 import Sessions


class CommandContractTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.base))
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'state')))
        self.workspace = self.base / 'work'
        self.root, self.out = self.base / 'AA1', self.base / 'output'
        self.root.mkdir()
        self.out.mkdir()
        self.sessions = Sessions(self.workspace)
        report = self.base / 'report.csv'
        report.write_text('seller-sku,child-asin\nAA1-Red-S,B000000011\nAA1-Blue-S,B000000012\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        for name in ('Blue', 'Red'):
            Image.new('RGB', (13, 11), name.lower()).save(self.root / (name + '.png'))
        self.draft = self.sessions.open_root(self.root)
        self.sid = self.draft['session_id']

    def cli(self, *args, expect=0):
        output = StringIO()
        with patch.object(sys, 'argv', ['workflow_v34.py', '--workspace', str(self.workspace), *map(str, args)]), \
                redirect_stdout(output):
            status = workflow_v34.main()
        self.assertEqual(status, expect, output.getvalue()[:800])
        return json.loads(output.getvalue())

    def test_empty_paths_never_fall_back_to_a_larger_operation(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        for args in [
                ('run', '--session', self.sid, '--only-organize', '--order='),
                ('slot-preview', '--session', self.sid, '--output-root', self.out, '--mapping='),
                ('preview', '--session', self.sid, '--action', 'organize', '--root', '  '),
                ('merge-preview', '--folder', self.root, '--folder='),
                ('status', '--workspace='),
                ('settings', '--output-root=')]:
            with self.subTest(flag=args[-1]):
                self.assertIn('空', self.cli(*args, expect=2)['error'])
                self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
                self.assertFalse(list((self.workspace / 'tasks').glob('*/task.json')))

    def test_status_by_id_finds_an_old_batch_without_listing_other_jobs(self):
        first = self.cli('slot-run', '--session', self.sid, '--output-root', self.out)
        # More recent records push this real job beyond the recent-tasks limit.
        for _ in range(21):
            workflow.new_task(self.workspace, self.root)
        task_id = first['task_id']
        self.assertNotIn(task_id, [t['task_id'] for t in self.cli('status')['recent_tasks']])
        with patch.object(workflow, 'recent_task_records', side_effect=AssertionError('unfiltered query')):
            for extra in ([], ['--session', self.sid]):
                result = self.cli('status', '--task', task_id, *extra)
                self.assertEqual(result['task_id'], task_id)
                self.assertEqual(result['status'], 'packaged')
                self.assertEqual(result['zip_files'], first['zip_files'])
                self.assertNotIn('recent_tasks', result)
        other = self.sessions.open_root(self.root)
        self.assertIn('草稿', self.cli('status', '--session', other['session_id'], '--task', task_id, expect=2)['error'])

    def test_status_rejects_unmatched_filters_and_wrong_receipts(self):
        for task in ('missing', 'v3-' + 'a' * 24, 'prep-' + 'b' * 24, '20261212-231010-aabbccdd', ''):
            with self.subTest(task=task):
                result = self.cli('status', '--task', task, expect=2)
                self.assertNotIn('recent_tasks', result)
        self.assertIn('--root', self.cli('status', '--root', self.root, expect=2)['error'])
        directory, old = workflow.new_task(self.workspace, self.root)
        self.assertEqual(self.cli('status', '--task', directory.name)['task_id'], old['task_id'])
        (directory / 'task.json').write_text(json.dumps({**old, 'task_id': 'other'}), encoding='utf8')
        self.assertIn('不符', self.cli('status', '--task', directory.name, expect=2)['error'])

    def test_status_handles_organize_and_preparation_without_confusing_their_ids(self):
        shared = self.sessions.open_root(self.root)['session_id']
        prep = self.cli('suffix-preview', '--root', self.root, '--session', self.sid)
        prepared = self.cli('suffix-run', '--preview-id', prep['preview_id'])
        self.assertEqual(self.cli('status', '--task', prepared['task_id'])['status'], 'renamed')
        for sid in (self.sid, shared):
            task = self.cli('status', '--task', prepared['task_id'], '--session', sid)
            self.assertIn(sid, task['affected_session_ids'])
        self.assertIn('草稿', self.cli('status', '--task', prepared['task_id'], '--session', 'a' * 32,
                                    expect=2)['error'])
        self.cli('prep-undo', '--task', prepared['task_id'])
        self.assertEqual(self.cli('status', '--task', prepared['task_id'], '--session', self.sid)['status'], 'undone')
        organized = self.cli('run', '--session', self.sid, '--only-organize')
        self.assertEqual(self.cli('status', '--task', organized['task_id'])['status'], 'organized')
        self.cli('undo', '--task', organized['task_id'])
        self.assertEqual(self.cli('status', '--task', organized['task_id'])['naming_undo_status'], 'undone')

    def test_missing_assignment_fields_never_turn_a_confirmed_photo_into_an_extra(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        for version in (3, 4, 6):
            if version == 6:
                from drops_v34 import Drops
                drops = Drops(self.sessions)
                plan = drops.preview([str(p) for p in self.root.iterdir()])
                draft = drops.apply(plan['preview_id'])['session']
            else:
                draft = self.sessions.open_root(self.root)
                if version == 4:
                    draft = self.sessions.update(draft['session_id'], {
                        'revision': draft['revision'], 'layout': draft['files'],
                        'scope': {'mode': 'colors', 'colors': ['Red', 'Blue']}})
            for missing in ('position', 'color'):
                with self.subTest(version=version, field=missing):
                    order = self.sessions.export(draft, confirmed=True)
                    self.assertEqual(order['format_version'], version)
                    del order['files'][0][missing]
                    path = self.base / 'order.json'
                    path.write_text(json.dumps(order), encoding='utf8')
                    self.cli('preview', '--order', path, '--output-root', self.out, expect=2)
                    self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
        self.assertFalse(list(self.out.iterdir()))

    def test_two_real_zip_parts_preserve_each_color_and_slot_across_the_thousand_file_boundary(self):
        # 54 distinct original photos, 120 ASINs, 1080 destination names.
        root = self.base / 'AA2'
        root.mkdir()
        report = self.base / 'variants.csv'
        rows = ['seller-sku,child-asin']
        slots = ['MAIN', *(f'PT{i:02d}' for i in range(1, 9))]
        flags = [value for slot in slots for value in ('--slot', slot)]
        expected, originals = {}, {}
        for group, color in enumerate(('Red', 'Blue', 'Green', 'Black', 'White', 'Yellow')):
            for position, slot in enumerate(slots, 1):
                path = root / f'{color}-{position}.png'
                Image.new('RGB', (8, 8), (group * 30, position * 20, 84)).save(path)
                originals[path.name] = path.read_bytes()
                for size in range(10, 30):
                    asin = f'B{group:07d}{size}'
                    expected[f'{asin}.{slot}.png'] = originals[path.name]
                    if slot == 'MAIN':
                        rows.append(f'AA2-{color}-{size},{asin}')
        report.write_text('\n'.join(rows) + '\n', encoding='utf-8')
        preview = self.cli('report-preview', '--source', report)
        self.cli('report-apply', '--preview-id', preview['preview_id'])
        sid = self.cli('open', '--root', root)['session_id']
        preview = self.cli('slot-preview', '--session', sid, '--output-root', self.out, *flags)
        task = self.cli('slot-run', '--preview-id', preview['preview_id'])
        counts = []
        for path in task['zip_files']:
            with ZipFile(path) as archive:
                counts.append(len(archive.infolist()))
                for member in archive.infolist():
                    self.assertEqual(archive.read(member), expected.pop(member.filename), member.filename)
        self.assertEqual(counts, [1000, 80])
        self.assertFalse(expected)
        self.assertEqual(originals, {p.name: p.read_bytes() for p in root.iterdir()})

    def test_explicit_null_is_valid_but_partial_draft_cannot_clear_a_slot(self):
        path = self.sessions.file(self.sid)
        before = path.read_bytes()
        for key in ('color', 'position'):
            rows = [dict(row) for row in self.draft['files']]
            del rows[0][key]
            with self.assertRaisesRegex(ValueError, '布局不完整'):
                self.sessions.update(self.sid, {'layout': rows, 'revision': self.draft['revision']})
            self.assertEqual(path.read_bytes(), before)
        rows = [dict(row) for row in self.draft['files']]
        rows[0].update(color=None, position=None)
        state = self.sessions.update(self.sid, {'layout': rows, 'revision': self.draft['revision']})
        order = self.sessions.export(state, confirmed=True)
        path = self.base / 'valid.json'
        path.write_text(json.dumps(order), encoding='utf8')
        preview = self.cli('preview', '--order', path, '--output-root', self.out)
        self.assertEqual(sum(row['extra'] for row in preview['summary']), 1)

    def test_product_evidence_is_read_once_per_check_and_never_reused_for_another_check(self):
        import session_v33
        from pipeline_v34 import Pipeline
        from session_v3 import read_draft_record

        other = self.sessions.open_root(self.root)
        path = self.sessions.file(other['session_id'])
        with patch.object(session_v33, 'read_draft_record', wraps=read_draft_record) as reader:
            pipeline = Pipeline(self.sessions)
            for prepare in (pipeline.prepare, pipeline.exports.prepare):
                reader.reset_mock()
                prepare(self.sid, output_root=self.out)
                self.assertEqual(sum(call.args[0] == path for call in reader.call_args_list), 1)
        path.write_text('broken', encoding='utf8')
        with self.assertRaisesRegex(ValueError, '暂时无法读取草稿'):
            pipeline.exports.prepare(self.sid, output_root=self.out)

    def test_34_last_session_is_used_only_until_the_first_35_navigation(self):
        from local_app_v34 import Handler, LocalServer
        server = LocalServer(self.workspace)
        self.addCleanup(server.server_close)
        handler = Handler.__new__(Handler)
        handler.server = server
        history = self.workspace / 'desktop-resume'
        history.mkdir(exist_ok=True)
        old = history / '3.4.json'
        old.write_text(json.dumps({'session_id': self.sid}), encoding='utf8')
        self.assertEqual(handler.desktop_resume(), {'lastSession': self.sid})
        handler.desktop_resume({'session_id': self.sid, 'end': True})
        self.assertEqual(handler.desktop_resume(), {'lastSession': None})
        self.assertEqual(json.loads(old.read_bytes()), {'session_id': self.sid})
        handler.desktop_resume({'session_id': self.sid})
        self.assertEqual(handler.desktop_resume(), {'lastSession': self.sid})
