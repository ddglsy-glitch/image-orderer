"""Interrupted supplements and shared-workspace ASIN changes with synthetic files."""
import json
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from test_liquidation import DesktopWorkflowCase
from image_zip import InputError, load_json
from rename_files import durable_json


class PendingDeliveryTests(DesktopWorkflowCase):
    def open_photos(self, *, pending=False):
        rows = [('AA1-Red-S', 'B000000011'), ('AA1-Red-M', 'B000000012'), ('BB2-Blue-S', 'B000000023')]
        if pending:
            rows.append(('AA1-Red-L-T02', 'B000000014'))
        self.activate_report(rows, asin_header='asin1')
        self.photos = self.root / 'AA1'
        self.photos.mkdir()
        for index in [1, 2]:
            Image.new('RGB', (12, 12 + index), 'red').save(self.photos / f'Red-{index}.jpg')
        self.cli('settings', '--output-root', self.output)
        state = self.cli('open', '--root', self.photos)
        self.sid = state['session_id']
        self.start_server()
        self.pipeline = self.server.pipeline
        self.body = {'session_id': self.sid, 'revision': state['revision'], 'action': 'package'}

    def post(self, operation, body, *, expect=200):
        status, result = self.request('/api/' + operation, body)
        self.assertEqual(status, expect, result)
        return result

    def save_mapping(self, product, **changes):
        data = {'product': product, 'manual': True}
        view = self.post('sku-review', data)
        self.post('sku-choose', {**data, 'token': view['token'], 'save': True, **changes})

    def make_partial(self):
        data = {**self.body, 'slots': ['PT01'], 'colors': ['Red']}
        view = self.post('sku-review', data)
        selection = self.post('sku-choose', {**data, 'token': view['token']})
        plan = self.post('slot-preview', {**data, 'review_id': selection['review_id']})
        partial = self.cli('slot-run', '--preview-id', plan['preview_id'])
        self.assertEqual(partial['pending_count'], 1)
        return {**self.body, 'resume_task': partial['task_id']}

    def supplement_plan(self, data):
        view = self.post('sku-review', data)
        answer = {view['pending'][0]['id']: {'color': 'Red', 'asin': 'B000000014'}}
        selected = self.post('sku-choose', {**data, 'token': view['token'], 'answers': answer})
        return self.post('sku-resume', {**data, 'review_id': selected['review_id']})

    def test_interrupted_supplement_repairs_draft_and_rejects_other_pending_preview(self):
        self.open_photos(pending=True)
        data = self.make_partial()
        first, second = self.supplement_plan(data), self.supplement_plan(data)
        with patch.object(self.pipeline.exports, '_finish', side_effect=OSError('lost final journal write')):
            recovered = self.pipeline.start(first['preview_id'], background=False)
        self.assertTrue(recovered['recovered_slot_publication'])
        self.assertEqual(recovered['status'], 'packaged')
        with ZipFile(recovered['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000014.PT01.jpg'])
        self.assertEqual(self.server.sessions.load(self.sid)['last_output_job'], recovered['task_id'])
        self.post('sku-review', data, expect=400)
        with self.assertRaisesRegex(InputError, '新的出图批次'):
            self.pipeline.start(second['preview_id'], background=False)
        self.assertEqual(len(list(self.output.glob('*/*.zip'))), 2)
        # Even if saving the draft pointer failed, use the verified journal.
        state = self.server.sessions.load(self.sid)
        state['last_output_job'] = data['resume_task']
        self.server.sessions.persist(state)
        status, session = self.request('/api/session/' + self.sid, method='GET')
        self.assertEqual(status, 200)
        self.assertEqual(session['last_output_job'], recovered['task_id'])
        self.assertNotIn('pending_sku_task', session)
        status, recent = self.request('/api/recent?details=1', method='GET')
        self.assertEqual(status, 200)
        self.assertNotIn('pending_count', recent['drafts'][0])
        self.post('sku-review', data, expect=400)

    def test_late_recovery_of_an_older_supplement_does_not_replace_latest_delivery(self):
        self.open_photos(pending=True)
        first = self.supplement_plan(self.make_partial())
        delivered = self.pipeline.start(first['preview_id'], background=False)
        newer = self.make_partial()
        journal = self.pipeline.task_path(delivered['task_id']) / 'task.json'
        durable_json(journal, {**load_json(journal), 'status': 'package-failed', 'stage': 'exporting'})
        older = self.pipeline.task(delivered['task_id'])
        self.assertTrue(older['recovered_slot_publication'])
        self.assertEqual(self.server.sessions.load(self.sid)['last_output_job'], newer['resume_task'])
        self.assertEqual(len(self.post('sku-review', newer)['pending']), 1)

    def test_first_saved_mapping_invalidates_automatic_previews_but_not_explicit_files(self):
        self.open_photos()
        plans = [self.pipeline.prepare(self.sid), self.pipeline.exports.prepare(self.sid)]
        mapping = self.root / 'one-time.json'
        mapping.write_text(json.dumps({'Red': ['B000000012']}), encoding='utf-8')
        temporary = self.cli('slot-preview', '--session', self.sid, '--sku', 'AA1', '--mapping', mapping)
        self.save_mapping('AA1', remove=['B000000012'])
        for plan in plans:
            with self.assertRaisesRegex(InputError, '重新预览'):
                self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(list(self.output.iterdir()), [])
        delivered = self.cli('slot-run', '--preview-id', temporary['preview_id'])
        with ZipFile(delivered['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000012.MAIN.jpg'])
        self.assertEqual(self.pipeline.exports.prepare(self.sid)['asin_count'], 1)

    def test_new_foreign_claim_rechecked_for_selected_temporary_asins_at_run(self):
        self.open_photos()
        temporary = self.root / 'one-time.json'
        temporary.write_text(json.dumps({'Red': ['B000000081'], 'Blue': ['B000000082']}), encoding='utf-8')
        plans = [self.cli(cmd, '--session', self.sid, '--sku', 'AA1', '--mapping', temporary)
                 for cmd in ('preview', 'slot-preview')]
        self.save_mapping('BB2', extra=[{'color': 'Blue', 'asin': 'B000000081'}])
        for plan in plans:
            with self.assertRaisesRegex(InputError, '颜色归属冲突'):
                self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_manual_parent_claim_blocks_used_color_only(self):
        self.open_photos()
        temporary = self.root / 'one-time.json'
        temporary.write_text(json.dumps({'Red': ['B000000082']}), encoding='utf-8')
        options = ('--session', self.sid, '--sku', 'AA1', '--mapping', temporary, '--color', 'Red')
        plans = [self.cli(command, *options) for command in ('preview', 'slot-preview')]
        self.save_mapping('BB2', parent_asin='B000000082')
        for plan in plans:
            with self.assertRaisesRegex(InputError, '父体'):
                self.pipeline.start(plan['preview_id'], background=False)
        temporary.write_text(json.dumps({'Red': ['B000000011'], 'Blue': ['B000000082']}), encoding='utf-8')
        allowed = self.cli('slot-preview', *options)
        task = self.cli('slot-run', '--preview-id', allowed['preview_id'])
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000011.MAIN.jpg'])
