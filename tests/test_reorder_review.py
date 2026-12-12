"""Reopening a folder must not silently turn an auxiliary photo into MAIN."""
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/scripts'))
from catalog_v31 import Reports
from local_app_v34 import LocalServer
from pipeline_v34 import Pipeline
from session_v34 import Sessions
import workflow_v34


class ReorderReviewTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'leases')))
        self.root, self.output = base / 'AA1', base / 'out'
        self.root.mkdir()
        self.output.mkdir()
        self.s = Sessions(base / 'work')
        report = base / 'report.csv'
        report.write_text('seller-sku,child-asin\nAA1-Red-S,B000000011\nAA1-Blue-S,B000000012\n', encoding='utf8')
        r = Reports(self.s)
        r.apply(r.preview(report)['preview_id'])
        for file, color in (('Blue-2.png', 'navy'), ('Red-1.png', 'red'), ('Red-4.png', 'maroon')):
            Image.new('RGB', (16, 12), color).save(self.root / file)
        self.old = self.s.open_root(self.root)
        self.sid = self.old['session_id']
        self.saved = self.s.update(self.sid, {'revision': self.old['revision'], 'layout': [
            {**f, 'position': int(Path(f['source_path']).stem[-1])} for f in self.old['files']]})
        self.old_path = self.s.file(self.sid)

    def cli(self, *extra, code=0):
        args = ['workflow_v34.py', 'open', '--workspace', str(self.s.workspace), '--root', str(self.root), *extra]
        output = StringIO()
        with patch.object(sys, 'argv', args), redirect_stdout(output):
            status = workflow_v34.main()
        self.assertEqual(status, code, output.getvalue()[:280])
        return json.loads(output.getvalue())

    def test_cli_requires_exact_comparison_before_promoting_a_photo(self):
        before = self.old_path.read_bytes()
        response = self.cli(code=2)
        review = response['reorder_review']
        self.assertEqual(review['session_id'], self.sid)
        self.assertEqual([p for p in self.s.session_paths()], [self.old_path])
        self.assertEqual(self.old_path.read_bytes(), before)
        slots = {(row['color'], row['slot']): row for row in review['changes']}
        self.assertEqual(slots['Blue', 'MAIN']['before'], [])
        self.assertEqual(slots['Blue', 'MAIN']['after'], ['Blue-2.png'])
        self.assertEqual(slots['Blue', 'MAIN']['from_slots'], ['PT01'])
        self.assertEqual(slots['Red', 'PT01']['from_slots'], ['PT03'])
        self.assertEqual(slots['Red', 'PT03']['after'], [])
        self.assertNotIn(('Red', 'MAIN'), slots)
        self.assertEqual(self.cli(code=2)['reorder_review']['review_id'], review['review_id'])
        new = self.cli('--confirm-reorder', review['review_id'])
        self.assertNotEqual(new['session_id'], self.sid)
        self.assertEqual([f['position'] for f in new['files']], [1, 1, 2])
        self.assertEqual(self.old_path.read_bytes(), before)
        # A normal second open of the same, gapless layout needs no confirmation.
        self.assertEqual([f['position'] for f in self.cli()['files']], [1, 1, 2])

    def test_resume_keeps_gaps_scope_and_zip_bytes(self):
        self.s.update(self.sid, {'revision': self.saved['revision'], 'layout': self.saved['files'],
                                 'scope': {'mode': 'colors', 'colors': ['Red']}})
        current = self.cli('--resume')
        self.assertEqual(current['session_id'], self.sid)
        self.assertEqual(current['scope']['colors'], ['Red'])
        self.assertEqual([f['position'] for f in current['files']], [2, 1, 4])
        pipeline = Pipeline(self.s)
        plan = pipeline.exports.prepare(self.sid, slots=['MAIN'], output_root=self.output)
        self.assertEqual(plan['missing'], [{'color': 'Blue', 'slots': ['MAIN']}])
        result = pipeline.start(plan['preview_id'], background=False)
        with ZipFile(result['zip_files'][0]) as z:
            self.assertEqual(z.namelist(), ['B000000011.MAIN.png'])
            self.assertEqual(z.read(z.namelist()[0]), (self.root / 'Red-1.png').read_bytes())

    def test_confirmation_expires_after_revision_or_file_change(self):
        review = self.cli(code=2)['reorder_review']
        self.s.update(self.sid, {'revision': self.saved['revision'], 'layout': self.saved['files']})
        self.cli('--confirm-reorder', review['review_id'], code=2)
        second = self.cli(code=2)['reorder_review']
        self.assertNotEqual(second['review_id'], review['review_id'])
        Image.new('RGB', (16, 12), 'aqua').save(self.root / 'Blue-2.png')
        self.cli('--confirm-reorder', second['review_id'], code=2)
        self.assertEqual(list(self.s.session_paths()), [self.old_path])

    def test_reordering_an_already_contiguous_layout_must_not_silently_expand_color_scope(self):
        layout = self.s.update(self.sid, {'revision': self.saved['revision'], 'layout': self.old['files']})
        self.s.update(self.sid, {'revision': layout['revision'], 'layout': layout['files'],
                                 'scope': {'mode': 'colors', 'colors': ['Blue']}})
        review = self.cli(code=2)['reorder_review']
        self.assertEqual(review['changes'], [])
        self.assertEqual(review['previous_colors'], ['Blue'])
        self.assertEqual(self.cli('--resume')['scope']['colors'], ['Blue'])
        new = self.cli('--confirm-reorder', review['review_id'])
        self.assertEqual(new['scope']['mode'], 'all')
        self.assertEqual(self.s.load(self.sid)['scope']['colors'], ['Blue'])

    def test_another_catalog_invalidates_the_review_even_when_order_is_the_same(self):
        first = self.cli(code=2)['reorder_review']
        report = self.root.parent / 'updated.csv'
        report.write_text('seller-sku,child-asin\nAA1-Red-S,B000000021\nAA1-Blue-S,B000000022\n', encoding='utf8')
        reports = Reports(self.s)
        reports.apply(reports.preview(report)['preview_id'])
        self.assertIn('变化', self.cli('--confirm-reorder', first['review_id'], code=2)['error'])
        second = self.cli(code=2)['reorder_review']
        self.assertTrue(second['catalog_changed'])
        self.assertEqual(first['changes'], second['changes'])
        self.assertNotEqual(first['review_id'], second['review_id'])
        self.assertEqual(list(self.s.session_paths()), [self.old_path])

    def test_same_path_edits_warn_even_if_no_unchanged_file_moves(self):
        # Keep the red files contiguous so the only position change comes
        # from the overwritten file, whose full identity no longer matches.
        self.s.update(self.sid, {'revision': self.saved['revision'], 'layout': [
            {**f, 'position': 2} if f['color'] == 'Blue' else f for f in self.old['files']]})
        photo = self.root / 'Blue-2.png'
        Image.new('RGB', (16, 12), 'aqua').save(photo)
        prior = self.old_path.read_bytes()
        review = self.cli(code=2)['reorder_review']
        self.assertEqual(review['changed_files'], [
            {'file': photo.name, 'content_changed': True, 'identity_changed': False}])
        self.assertEqual(review['changes'][0]['after'], [photo.name])
        self.cli('--resume', code=2)
        self.assertEqual(self.old_path.read_bytes(), prior)
        Image.new('RGB', (16, 12), 'green').save(photo)
        self.cli('--confirm-reorder', review['review_id'], code=2)
        self.assertEqual(list(self.s.session_paths()), [self.old_path])

    def test_a_same_bytes_replacement_requires_review_even_in_an_unchanged_slot(self):
        self.s.update(self.sid, {'revision': self.saved['revision'], 'layout': self.old['files']})
        photo = self.root / 'Blue-2.png'
        held = photo.rename(self.root.parent / 'previous.png')
        photo.write_bytes(held.read_bytes())
        review = self.cli(code=2)['reorder_review']
        self.assertEqual(review['changed_files'], [
            {'file': photo.name, 'content_changed': False, 'identity_changed': True}])
        approved = self.cli('--confirm-reorder', review['review_id'])
        self.assertNotEqual(approved['session_id'], self.sid)
        self.assertEqual(photo.read_bytes(), held.read_bytes())

    def test_missing_main_cannot_disappear_silently_when_all_remaining_positions_are_unchanged(self):
        self.s.update(self.sid, {'revision': self.saved['revision'], 'layout': self.old['files']})
        before = self.old_path.read_bytes()
        photo = self.root / 'Blue-2.png'
        held = photo.rename(self.root.parent / photo.name)
        review = self.cli(code=2)['reorder_review']
        self.assertEqual(review['missing_files'], [photo.name])
        self.assertEqual(review['changes'], [
            {'slot': 'MAIN', 'color': 'Blue', 'before': [photo.name], 'after': [], 'from_slots': []}])
        held.rename(photo)
        self.cli('--confirm-reorder', review['review_id'], code=2)
        self.assertEqual(self.old_path.read_bytes(), before)
        self.assertEqual(list(self.s.session_paths()), [self.old_path])

    def test_an_earlier_ninth_image_cannot_silently_become_an_archived_extra(self):
        root = self.root.parent / 'AA1 nine'
        root.mkdir()
        for suffix in ['', *[f'-{n}' for n in range(1, 9)]]:
            Image.new('RGB', (16, 12), 'red').save(root / ('Red' + suffix + '.png'))
        self.root = root
        initial = self.s.open_root(root)
        self.assertEqual(initial['files'][-1]['origin_relative'], 'Red.png')
        Image.new('RGB', (16, 12), 'maroon').save(root / 'Red-9.png')
        review = self.cli(code=2)['reorder_review']
        self.assertEqual(review['unplaced'], ['Red.png'])
        self.assertEqual(review['changes'][0]['slot'], 'PT08')
        self.assertEqual(review['changes'][0]['after'], ['Red-9.png'])
        self.assertEqual(self.s.load(initial['session_id'])['files'][-1]['position'], 9)

    def test_open_drop_notices_a_new_draft_saved_by_another_window(self):
        from drops_v34 import Drops
        folder = self.root.parent / 'AA1 shared'
        folder.mkdir()
        Image.new('RGB', (8, 7), 'red').save(folder / 'Red-4.png')
        drops = Drops(self.s)
        first, second = (drops.preview([str(folder)]) for _ in range(2))
        state = drops.apply(second['preview_id'])['session']
        self.s.update(state['session_id'], {'revision': state['revision'],
                                             'layout': [{**state['files'][0], 'position': 4}]})
        with self.assertRaisesRegex(ValueError, '草稿'):
            drops.apply(first['preview_id'])
        self.assertFalse(self.s.file(first['session_id']).is_file())
        replay = drops.apply(second['preview_id'])['session']
        self.assertEqual(replay['files'][0]['position'], 4)

    def test_cross_subfolder_order_and_unselected_extras_are_computed_from_actual_proposal(self):
        for name in ('a', 'b'):
            (self.root / name).mkdir()
        red = self.root / 'Red-4.png'
        red.rename(self.root / 'a' / red.name)
        (self.root / 'Red-1.png').rename(self.root / 'b' / 'Red-1.png')
        fresh = self.s.open_root(self.root)
        self.s.update(fresh['session_id'], {'revision': fresh['revision'], 'layout': [
            {**row, 'position': None if row['origin_relative'].startswith('a/') else 1}
            for row in fresh['files']]})
        diff = self.cli(code=2)['reorder_review']
        main = next(r for r in diff['changes'] if r['slot'] == 'MAIN' and r['color'] == 'Red')
        self.assertEqual(main['before'], ['b/Red-1.png'])
        self.assertEqual(main['after'], ['a/Red-4.png'])
        self.assertEqual(main['from_slots'], ['额外图'])

    def test_desktop_can_resume_or_confirm_after_review_without_creating_a_phantom_draft(self):
        server = LocalServer(self.s.workspace)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(action, data):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=12)) as conn:
                conn.request('POST', '/api/drop/' + action, body=json.dumps(data),
                             headers={'X-Glassbox-Token': server.token, 'Origin': server.origin,
                                      'Content-Type': 'application/json'})
                response = conn.getresponse()
                value = json.load(response)
                self.assertEqual(response.status, 200, value)
                return value

        for choice in ('resume', 'new'):
            plan = post('preview', {'paths': [str(self.root)]})
            request = {'preview_id': plan['preview_id'], 'choice': 'new'}
            review = post('apply', request)['reorder_review']
            self.assertEqual(len(list(self.s.session_paths())), 1)
            if choice == 'resume':
                value = post('apply', {**request, 'choice': 'resume'})
                self.assertEqual(value['session']['session_id'], self.sid)
            else:
                approved = {**request, 'review_id': review['review_id']}
                result = post('apply', approved)['session']
                self.assertNotEqual(result['session_id'], self.sid)
                self.assertEqual(post('apply', approved)['session']['session_id'], result['session_id'])
                self.assertEqual(len(list(self.s.session_paths())), 2)
