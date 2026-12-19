"""Synthetic desktop-to-CLI regressions for partial output and manual ASIN review."""
import json
from zipfile import ZipFile

from openpyxl import Workbook
from PIL import Image

from test_liquidation import DesktopWorkflowCase
import image_zip


class SkuReviewTests(DesktopWorkflowCase):
    def open_draft(self, *, manual=False, rows=None):
        if not manual:
            self.activate_report(rows or [
                ('AA1', 'B000000010'),
                ('AA1-Red-S', 'B000000011'),
                ('AA1-Red-S-T01', 'B000000012'),
                ('AA1-Red-L-T01', 'B000000013'),
                ('AA1-Red-L-T02', 'B000000014'),
                ('AA1-Blue-M-T02', 'B000000015'),
                ('AA1-Red-S-MFN', 'B000000011'),
                ('BB2-White-S', 'B000000099'),
            ], asin_header='asin1')
        self.original = self.root / ('Unlisted' if manual else 'AA1')
        self.original.mkdir()
        for label in ['Red-1', 'Red-2', 'Blue-1']:
            Image.new('RGB', (17, 23), label.split('-')[0]).save(self.original / (label + '.jpg'))
        self.cli('settings', '--output-root', self.output)
        session = self.cli('open', '--root', self.original)
        self.start_server()
        return self.draft(session['session_id'])

    def draft(self, session_id):
        status, state = self.request('/api/session/' + session_id, method='GET')
        self.assertEqual(status, 200, state)
        return {'session_id': session_id, 'revision': state['revision'], 'action': 'package'}

    def post(self, path, data, expect=200):
        status, result = self.request('/api/' + path, data)
        self.assertEqual(status, expect, result)
        return result

    def verify_members(self, task, expected):
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {name + '.jpg' for name in expected})
            self.assertIsNone(archive.testzip())

    def test_partial_ordinary_then_supplement_only_missing_asins(self):
        body = self.open_draft()
        info = self.post('sku-review', body)
        self.assertEqual(info['mapping'], {'Red': ['B000000012']})
        self.assertEqual(len(info['pending']), 2)
        self.assertEqual(len(next(row for row in info['pending'] if row['color'] == 'Red')['candidates']), 2)
        selected = self.post('sku-choose', {**body, 'token': info['token']})
        preview = self.post('preview', {**body, 'review_id': selected['review_id']})
        self.assertEqual(preview['handled_colors'], ['Red'])
        self.assertEqual(preview['pending_count'], 2)
        order = self.post('export', {**body, 'kind': 'confirmed', 'preview_id': preview['preview_id']})
        order_file = self.root / '审核确认单.json'
        order_file.write_text(json.dumps(order), encoding='utf-8')
        confirmed = self.cli('preview', '--order', order_file)
        self.assertEqual(confirmed['asin_by_color'], {'Red': ['B000000012']})
        self.assertEqual(confirmed['pending_count'], 2)
        job = self.cli('run', '--preview-id', preview['preview_id'])
        self.verify_members(job, ['B000000012.MAIN', 'B000000012.PT01'])
        self.assertTrue((self.original / 'Blue-1.jpg').is_file())
        status, recent = self.request('/api/recent?details=1', method='GET')
        self.assertEqual(status, 200)
        self.assertEqual(recent['drafts'][0]['pending_count'], 2)
        request = {**self.draft(body['session_id']), 'resume_task': job['task_id']}
        info = self.post('sku-review', request)
        self.assertEqual(info['delivered'], ['B000000012'])
        answers = {item['id']: {'color': item['color'], 'asin': 'B000000014' if item['color'] == 'Red' else 'B000000015'}
                   for item in info['pending']}
        fixed = self.post('sku-choose', {**request, 'token': info['token'], 'answers': answers, 'save': True})
        plan = self.post('sku-resume', {**request, 'review_id': fixed['review_id']})
        self.assertEqual(plan['pending_count'], 0)
        supplement = self.cli('slot-run', '--preview-id', plan['preview_id'])
        self.verify_members(supplement, ['B000000014.MAIN', 'B000000014.PT01', 'B000000015.MAIN'])
        self.post('sku-resume', {**request, 'review_id': fixed['review_id']}, 400)
        self.assertFalse(self.post('sku-review', self.draft(body['session_id']))['needed'])
        again = self.cli('slot-preview', '--session', body['session_id'], '--slot', 'MAIN')
        self.assertEqual(again['asin_count'], 3)

    def test_slot_only_supplement_obeys_previous_positions_and_scope(self):
        body = {**self.open_draft(), 'colors': ['Red'], 'slots': ['PT01']}
        info = self.post('sku-review', body)
        fixed = self.post('sku-choose', {**body, 'token': info['token']})
        preview = self.post('slot-preview', {**body, 'review_id': fixed['review_id']})
        self.assertEqual(preview['pending_count'], 1)
        task = self.cli('slot-run', '--preview-id', preview['preview_id'])
        self.verify_members(task, ['B000000012.PT01'])
        request = {**self.draft(body['session_id']), 'resume_task': task['task_id']}
        info = self.post('sku-review', request)
        red = next(r for r in info['pending'] if r['color'] == 'Red')
        answer = {red['id']: {'color': 'Red', 'asin': 'B000000014'}}
        applied = self.post('sku-choose', {**request, 'token': info['token'], 'answers': answer})
        plan = self.post('sku-resume', {**request, 'review_id': applied['review_id']})
        result = self.cli('slot-run', '--preview-id', plan['preview_id'])
        self.verify_members(result, ['B000000014.PT01'])

    def test_rejects_foreign_asins_wrong_size_parent_and_stale_choices(self):
        body = self.open_draft()
        info = self.post('sku-review', body)
        row = next(r for r in info['pending'] if r['color'] == 'Red')
        for invalid in ['B000000012', 'B000000099', 'B000000010', 'malformed']:
            answers = {row['id']: {'color': 'Red', 'asin': invalid}}
            self.post('sku-choose', {**body, 'token': info['token'], 'answers': answers}, 400)
        for pasted in [[{'color': 'Red', 'size': 'M', 'asin': 'B000000014'}],
                       [{'color': 'Red', 'size': 'L', 'asin': 'B000000014'},
                        {'color': 'red', 'size': 'l', 'asin': 'B000000013'}]]:
            self.post('sku-choose', {**body, 'token': info['token'], 'extra': pasted, 'save': True}, 400)
        self.assertFalse((self.workspace / 'sku-mappings').exists())
        self.post('sku-choose', {**body, 'token': 'stale'}, 400)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_mistyped_color_cannot_clear_a_pending_size_or_save_a_false_completion(self):
        body = {**self.open_draft(), 'colors': ['Red'], 'slots': ['PT01']}
        info = self.post('sku-review', body)
        row = next(r for r in info['pending'] if r['color'] == 'Red')
        invalid = {'color': 'Reed', 'asin': 'B000000088'}
        choice = {'token': info['token'], 'answers': {row['id']: invalid}, 'save': True}
        self.post('sku-choose', {**body, **choice}, 400)
        choice = self.post('sku-choose', {**body, 'token': info['token']})
        preview = self.post('slot-preview', {**body, 'review_id': choice['review_id']})
        first = self.cli('slot-run', '--preview-id', preview['preview_id'])
        request = {**self.draft(body['session_id']), 'resume_task': first['task_id']}
        view = self.post('sku-review', request)
        for changes in [{'answers': {row['id']: invalid}}, {'extra': [invalid]}]:
            self.post('sku-choose', {**request, 'token': view['token'], 'save': True, **changes}, 400)
        self.assertFalse((self.workspace / 'sku-mappings').exists())
        self.assertEqual(self.cli('status', '--task', first['task_id'])['pending_count'], 1)
        self.assertEqual(len(list(self.output.iterdir())), 1)
        applied = self.post('sku-choose', {**request, 'token': view['token'],
                                           'answers': {row['id']: {**invalid, 'color': 'red'}}})
        plan = self.post('sku-resume', {**request, 'review_id': applied['review_id']})
        self.verify_members(self.cli('slot-run', '--preview-id', plan['preview_id']), ['B000000088.PT01'])

    def test_manual_only_style_starts_empty_accepts_paste_and_reuses_only_confirmed_colors(self):
        rows = [('AA1', 'B000000010'), ('AA1-Red-S', 'B000000011'),
                ('AA1-A-Red-S', 'B000000012'), ('AA1-G-Red-S', 'B000000013'),
                ('AA1-Blue-M', 'B000000014'), ('AA1-Red-S-MFN', 'B000000011'),
                ('BB2-White-S', 'B000000099')]
        body = self.open_draft(rows=rows)
        query = {**body, 'slots': ['MAIN'], 'colors': ['Red', 'Blue']}
        info = self.post('sku-review', query)
        self.assertTrue(info['manual_only'])
        self.assertEqual(info['mapping'], {})
        self.assertEqual({r['color'] for r in info['source_rows']}, {'Red', 'A-Red', 'G-Red', 'Blue'})
        self.assertEqual({r['color'] for r in info['pending']}, {'Red', 'Blue'})
        self.post('sku-choose', {**query, 'token': info['token']}, 400)
        self.post('slot-preview', query, 400)
        self.post('preview', body, 400)
        for asin in ['B000000010', 'B000000099']:
            self.post('sku-choose', {**query, 'token': info['token'],
                                    'extra': [{'color': 'Red', 'asin': asin}]}, 400)
        confirmed = [{'color': 'Red', 'asin': asin} for asin in ['B000000011', 'B000000013']]
        chosen = self.post('sku-choose', {**query, 'token': info['token'], 'save': True, 'extra': confirmed})
        plan = self.post('slot-preview', {**query, 'review_id': chosen['review_id']})
        self.assertEqual(plan['pending_count'], 1)
        job = self.cli('slot-run', '--preview-id', plan['preview_id'])
        self.verify_members(job, ['B000000011.MAIN', 'B000000013.MAIN'])
        again = {**self.draft(body['session_id']), 'slots': ['MAIN'], 'colors': ['Red']}
        self.assertFalse(self.post('sku-review', again)['needed'])
        self.assertEqual(self.post('slot-preview', again)['asin_count'], 2)
        request = {**self.draft(body['session_id']), 'resume_task': job['task_id']}
        remaining = self.post('sku-review', request)
        self.assertEqual([r['color'] for r in remaining['pending']], ['Blue'])
        chosen = self.post('sku-choose', {**request, 'token': remaining['token'], 'save': True,
                                          'extra': [{'color': 'Blue', 'asin': 'B000000014'}]})
        plan = self.post('sku-resume', {**request, 'review_id': chosen['review_id']})
        self.verify_members(self.cli('slot-run', '--preview-id', plan['preview_id']), ['B000000014.MAIN'])
        self.assertEqual(plan['pending_count'], 0)
        self.assertFalse(self.post('sku-review', self.draft(body['session_id']))['needed'])

    def test_temporary_excel_filters_original_and_mfn_and_stops_for_t02(self):
        body = self.open_draft(rows=[('AA1-Red-L', 'B000000017'), ('AA1-Blue-S', 'B000000018')])
        book = Workbook()
        self.addCleanup(book.close)
        path = self.root / '映射.xlsx'
        for row in [('seller-sku', 'asin1'), ('AA1-Red-S', 'B000000011'), ('AA1-Red-S-T01', 'B000000012'),
                    ('AA1-Red-S-MFN', 'B000000013'), ('AA1-Red-L-T01-MFN', 'B000000014'),
                    ('AA1-Red-L-T01', 'B000000015'), ('AA1-Blue-S', 'B000000018')]:
            book.active.append(row)
        book.save(path)
        args = ('--session', body['session_id'], '--mapping', path, '--sku', 'AA1')
        plan = self.cli('preview', *args, '--color', 'Red')
        self.assertEqual(plan['asin_by_color'], {'Red': ['B000000012', 'B000000015']})
        self.verify_members(self.cli('slot-run', *args, '--color', 'Red', '--slot', 'PT01'),
                            ['B000000012.PT01', 'B000000015.PT01'])
        book.active.append(('AA1-Red-L-T02', 'B000000016'))
        book.save(path)
        for route in ('slot-preview', 'preview'):
            self.assertIn('T02', self.cli(route, *args, '--color', 'Red', expect=2)['error'])
        self.assertEqual(self.cli('slot-preview', *args, '--color', 'Blue')['asin_count'], 1)
        book.active.append(('AA1-G-Blue-S', 'B000000019'))
        book.save(path)
        with self.assertRaisesRegex(image_zip.InputError, '歧义'):
            image_zip.read_mapping(path, 'AA1')

    def test_dismiss_last_outstanding_row_without_duplicate_package(self):
        body = self.open_draft()
        info = self.post('sku-review', body)
        choice = self.post('sku-choose', {**body, 'token': info['token']})
        preview = self.post('preview', {**body, 'review_id': choice['review_id']})
        task = self.cli('run', '--preview-id', preview['preview_id'])
        request = {**self.draft(body['session_id']), 'resume_task': task['task_id']}
        view = self.post('sku-review', request)
        self.post('sku-choose', {**request, 'token': view['token']}, 400)
        decisions = {item['id']: {'skip': True} for item in view['pending']}
        result = self.post('sku-choose', {**request, 'token': view['token'], 'answers': decisions})
        self.assertTrue(result['complete'])
        self.assertEqual(len(list(self.output.iterdir())), 1)
        self.assertEqual(self.cli('status', '--task', task['task_id'])['pending_count'], 0)

    def test_one_time_mapping_for_unknown_product_without_catalog(self):
        body = {**self.open_draft(manual=True), 'manual': True, 'product': 'CUSTOM123'}
        info = self.post('sku-review', body)
        applied = self.post('sku-choose', {**body, 'token': info['token'],
                                          'extra': [{'color': 'Red', 'asin': 'B000000081'},
                                                    {'color': 'Blue', 'asin': 'B000000082'}]})
        plan = self.post('preview', {**self.draft(body['session_id']), 'review_id': applied['review_id']})
        job = self.cli('run', '--preview-id', plan['preview_id'])
        self.verify_members(job, ['B000000081.MAIN', 'B000000081.PT01', 'B000000082.MAIN'])
        self.assertFalse((self.workspace / 'sku-mappings').exists())
