"""Synthetic desktop-to-CLI regressions for partial output and manual ASIN review."""
import json
from zipfile import ZipFile

from PIL import Image

from test_liquidation import DesktopWorkflowCase


class SkuReviewTests(DesktopWorkflowCase):
    def open_draft(self, *, manual=False):
        if not manual:
            self.activate_report([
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
