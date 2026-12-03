"""Synthetic regression for one logical color across layout, recovery and packaging."""
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import slot
from session_v34 import Sessions
from workflow_v33 import context


PURPLE = 'Greypurple'
VARIANT = 'GreyPurple'
ASINS = ('SYNTH00001', 'SYNTH00002')
BLUE_ASIN = 'SYNTH00003'


def snapshot_rows(state):
    return [(row['id'], row['position'], row['source_path'], row['file_id'], row['sha256']) for row in state['files']]


def zip_contents(job):
    contents = {}
    for path in job['zip_files']:
        with ZipFile(path) as archive:
            for name in archive.namelist():
                if name in contents:
                    raise AssertionError('重复 ZIP 成员：' + name)
                contents[name] = sha256(archive.read(name)).hexdigest()
    return contents


class ColorTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='图序 合成颜色 ')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.root = self.base / 'ME42 purple'
        self.root.mkdir()
        self.output = self.base / 'out'
        self.output.mkdir()
        self.sessions = Sessions(self.base / 'state')
        self.pipeline = Pipeline(self.sessions)
        report = self.base / 'synthetic.tsv'
        report.write_text(
            'seller-sku\tasin1\n'
            f'ME42-{PURPLE}-S\t{ASINS[0]}\n'
            f'ME42-{PURPLE}-M\t{ASINS[1]}\n'
            f'ME42-Blue-S\t{BLUE_ASIN}\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])

    def photo(self, path, sample):
        Image.new('RGB', (2, 2), (sample, 45, 90)).save(path)
        return path

    def purple(self, number, *, folder=None, name=None):
        folder = self.root if folder is None else folder
        return self.photo(folder / (name or f'{PURPLE} ({number}).png'), number)

    def full(self, *, blue=False):
        for i in range(1, 8):
            self.purple(i)
        if blue:
            self.photo(self.root / 'Blue-1.png', 20)
        return self.sessions.open_root(self.root)

    def mix_legacy(self, state, **row_updates):
        state['tool_version'] = '3.4.0'
        row = next(row for row in state['files'] if row['color'] == PURPLE and row['position'] == 7)
        row.update({'color': VARIANT, **row_updates})
        state['active_color'] = VARIANT
        durable_json(self.sessions.file(state['session_id']), state)
        return state

    def full_zip_from_state(self, state, *, scope=None):
        plan = self.pipeline.prepare(state['session_id'], 'package', output_root=self.output, scope=scope)
        return self.pipeline.start(plan['preview_id'], background=False)

    def assert_purple_zip(self, state, job, slots):
        expected = {
            f"{asin}.{slot(row['position'])}.png": row['sha256']
            for row in state['files'] if row['color'] == PURPLE and row['position'] in slots for asin in ASINS
        }
        self.assertEqual(job['status'], 'packaged', job.get('error'))
        self.assertEqual(zip_contents(job), expected)

    def test_reopen_legacy_draft_keeps_all_seven_slots_and_file_identities(self):
        state = self.mix_legacy(self.full(), color='Ｇrey Purple')
        sid = state['session_id']
        state['scope'] = {'mode': 'colors', 'colors': [VARIANT]}
        state['extra_colors'] = [VARIANT, PURPLE]
        durable_json(self.sessions.file(sid), state)
        before = snapshot_rows(state)
        result = self.sessions.load(sid)
        self.assertEqual({r['color'] for r in result['files']}, {PURPLE})
        self.assertEqual(result['scope'], {'mode': 'colors', 'colors': [PURPLE]})
        self.assertEqual(result['active_color'], PURPLE)
        self.assertEqual(result['extra_colors'], [PURPLE])
        self.assertEqual(result['revision'], state['revision'] + 1)
        self.assertEqual(snapshot_rows(result), before)
        self.assertEqual(self.sessions.load(sid), result)
        self.sessions.verify(result)

    def test_legacy_desktop_aliases_in_one_slot_survive_reopen_and_can_be_repositioned(self):
        from local_app_v31 import LocalServer as LegacyServer
        from local_app_v34 import LocalServer

        @contextmanager
        def desktop(server_class):
            server = server_class(self.sessions.workspace)
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

        def request(server, route, payload=None, *, status=200):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=8)) as connection:
                connection.request('GET' if payload is None else 'POST', route,
                                   body=None if payload is None else json.dumps(payload),
                                   headers={'X-Glassbox-Token': server.token, 'Origin': server.origin,
                                            'Content-Type': 'application/json'})
                response = connection.getresponse()
                result = json.load(response)
                self.assertEqual(response.status, status, result)
                return result

        labels = ('Light Blue', 'LightBlue')
        for index, label in enumerate(labels, 1):
            self.photo(self.root / (label + '-1.png'), index)
        opened = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v31.py'),
             'open', '--workspace', str(self.sessions.workspace), '--root', str(self.root)],
            capture_output=True, text=True, encoding='utf-8', timeout=20,
        )
        self.assertEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        initial = json.loads(opened.stdout)
        sid = initial['session_id']
        path = self.sessions.file(sid)
        layout = [{'id': row['id'], 'color': Path(row['source_path']).stem[:-2], 'position': 1}
                  for row in initial['files']]
        with desktop(LegacyServer) as server:
            saved = request(server, '/api/save', {'session_id': sid, 'revision': initial['revision'], 'layout': layout})
        self.assertEqual(saved['tool_version'], '3.1.0')
        self.assertEqual({(row['color'], row['position']) for row in saved['files']}, {(label, 1) for label in labels})
        original_bytes = path.read_bytes()

        with desktop(LocalServer) as server:
            current = request(server, '/api/session/' + sid)
            self.assertEqual(current['files'], saved['files'])
            self.assertEqual(current['revision'], saved['revision'])
            self.assertEqual(path.read_bytes(), original_bytes)
            warning = current['color_layout_warning']
            for word in (*labels, 'MAIN', '全量排图'):
                self.assertIn(word, warning)

            self.sessions.persist(self.sessions.load(sid))
            persisted = json.loads(path.read_bytes())
            self.assertEqual(persisted['files'], saved['files'])
            self.assertNotIn('color_layout_warning', persisted)

            payload = {'session_id': sid, 'revision': current['revision'], 'layout': layout}
            rejected = request(server, '/api/save', payload, status=400)
            self.assertIn('同色同位置', rejected['error'])
            self.assertEqual(json.loads(path.read_bytes()), persisted)
            layout[1]['position'] = 2
            repaired = request(server, '/api/save', payload)
            self.assertNotIn('color_layout_warning', repaired)
            self.assertNotIn('color_layout_warning', request(server, '/api/session/' + sid))
        self.assertEqual({row['position'] for row in repaired['files']}, {1, 2})
        self.assertEqual(len({row['color'] for row in repaired['files']}), 1)
        self.assertEqual([row['id'] for row in repaired['files']], [row['id'] for row in saved['files']])
        self.assertEqual([row['sha256'] for row in repaired['files']], [row['sha256'] for row in saved['files']])
        self.assertEqual(len(self.pipeline.prepare(sid, 'organize')['summary']), 2)

    def test_merged_source_folders_with_two_spelling_variants_are_slotted_once(self):
        extra = self.base / 'ME42 supplement'
        extra.mkdir()
        for i in range(1, 7):
            self.purple(i)
        other = self.purple(7, folder=extra)
        original = self.sessions.open_root(self.root)
        complement = self.sessions.open_root(extra)
        complement['files'][0]['color'] = VARIANT
        durable_json(self.sessions.file(complement['session_id']), complement)
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('merge', sources=[str(self.root), str(extra)], output_root=str(self.output))
        self.assertEqual({r['color'] for r in plan['rows']}, {VARIANT, PURPLE})
        job = prep.start(plan['preview_id'], background=False)
        self.assertEqual(job['status'], 'merge-ready', job.get('error'))
        state = self.sessions.open_root(plan['destination'])
        self.assertEqual([(r['color'], r['position']) for r in state['files']], [(PURPLE, n) for n in range(1, 8)])
        self.assertTrue(other.exists())
        self.assertEqual(snapshot_rows(self.sessions.load(original['session_id'])), snapshot_rows(original))

    def test_supplement_keeps_established_spelling_and_existing_positions(self):
        existing = self.full()
        for row in existing['files']:
            row['color'] = VARIANT
        durable_json(self.sessions.file(existing['session_id']), existing)
        added = self.purple(8)
        drops = Drops(self.sessions)
        plan = drops.preview([str(added)], existing['session_id'])
        state = drops.apply(plan['preview_id'])['session']
        self.assertEqual({row['color'] for row in state['files']}, {VARIANT})
        self.assertEqual(snapshot_rows(state)[:7], snapshot_rows(existing))
        self.assertIsNone(state['files'][-1]['position'])

    def test_direct_multisource_selected_file_copies_share_one_slot_sequence(self):
        extra = self.base / 'ME42 extra'
        extra.mkdir()
        first = self.purple(1)
        second = self.purple(2, folder=extra)
        self.sessions.remember_colors([
            dict(destination=str(first), sha256=sha256(first.read_bytes()).hexdigest(), color=PURPLE),
            dict(destination=str(second), sha256=sha256(second.read_bytes()).hexdigest(), color=VARIANT),
        ], 'synthetic')
        drops = Drops(self.sessions)
        state = drops.apply(drops.preview([str(first), str(second)])['preview_id'])['session']
        self.assertEqual([(row['color'], row['position']) for row in state['files']], [(PURPLE, 1), (PURPLE, 2)])
        self.assertTrue(first.exists() and second.exists())

    def test_selected_and_full_zip_have_expected_asins_slots_and_content(self):
        state = self.mix_legacy(self.full(blue=True))
        sid = state['session_id']
        plan = self.pipeline.exports.prepare(
            sid, 'package', colors=[VARIANT], slots=['MAIN', 'PT06'], output_root=self.output)
        migrated = self.sessions.load(sid)
        self.assert_purple_zip(migrated, self.pipeline.start(plan['preview_id'], background=False), {1, 7})
        self.assertEqual(snapshot_rows(self.sessions.load(sid)), snapshot_rows(migrated))
        selected = {'mode': 'colors', 'colors': [VARIANT]}
        job = self.full_zip_from_state(migrated, scope=selected)
        self.assert_purple_zip(migrated, job, range(1, 8))
        self.assertTrue((self.root / 'Blue-1.png').exists())

    def test_duplicate_slot_still_blocks_both_export_modes_before_rename(self):
        state = self.mix_legacy(self.full(), position=1)
        sid = state['session_id']
        before = snapshot_rows(state)
        with self.assertRaisesRegex(InputError, '同色同位置'):
            self.pipeline.prepare(sid, 'package', output_root=self.output)
        with self.assertRaisesRegex(InputError, '找不到唯一的有图颜色'):
            self.pipeline.exports.prepare(sid, 'package', output_root=self.output)
        after = self.sessions.load(sid)
        self.assertIn('全量排图', after['color_layout_warning'])
        self.assertEqual(after['files'], state['files'])
        self.assertEqual(snapshot_rows(after), before)
        self.sessions.verify(after)

        # A previous version could already have flattened the stored labels.
        for row in after['files']:
            row['color'] = PURPLE
        self.sessions.persist(after)
        self.assertIn('全量排图', self.sessions.load(sid)['color_layout_warning'])
        with self.assertRaisesRegex(InputError, '重复目标槽位'):
            self.pipeline.exports.prepare(sid, 'package', output_root=self.output)

    def test_punctuation_conflict_and_cross_color_asin_still_block(self):
        state = self.mix_legacy(self.full(blue=True), color='Grey-purple')
        sid = state['session_id']
        with self.assertRaisesRegex(InputError, '颜色.*冲突'):
            self.pipeline.prepare(sid, 'package', output_root=self.output)
        with self.assertRaisesRegex(InputError, '颜色.*冲突'):
            self.pipeline.exports.prepare(sid, 'package', colors=['Grey-purple'], slots=['PT06'], output_root=self.output)
        loaded = self.sessions.load(sid)
        self.assertEqual(loaded['files'], state['files'])
        state = loaded
        state['files'][-1]['color'] = VARIANT
        durable_json(self.sessions.file(sid), state)
        mapping = {PURPLE: [ASINS[0]], 'Blue': [ASINS[0]]}
        mapping_file = self.base / 'synthetic mapping.json'
        mapping_file.write_text(json.dumps(mapping), encoding='utf-8')
        with self.assertRaisesRegex(InputError, '同一 ASIN'):
            self.pipeline.prepare(sid, 'package', output_root=self.output,
                                  mapping_override=mapping, mapping_path=mapping_file)
        self.sessions.verify(self.sessions.load(sid))

    def test_confirmations_use_original_integrity_guards(self):
        state = self.full(blue=True)
        sid = state['session_id']
        old_organize = self.pipeline.prepare(sid, 'package', output_root=self.output)
        old_slot = self.pipeline.exports.prepare(sid, 'package', colors=['Blue'], output_root=self.output)
        old_manifest = self.pipeline.exports.manifest(old_slot)
        self.mix_legacy(state)
        with self.assertRaisesRegex(InputError, '重新预览'):
            self.pipeline.start(old_organize['preview_id'], background=False)
        # The unrelated Blue slot confirmation has the same selection signature.
        again = self.pipeline.exports.from_manifest(old_manifest)
        self.assertEqual(again['signature'], old_slot['signature'])

    def test_pending_recovery_defers_color_migration(self):
        state = self.mix_legacy(self.full())
        home = self.pipeline.tasks / ('v3-' + '1' * 24)
        home.mkdir()
        record = home / 'task.json'
        durable_json(record, {'session_id': state['session_id'], 'status': 'organize-failed',
                              'recovery_status': 'needs-recovery'})
        sid = state['session_id']
        self.assertEqual(self.sessions.load(sid), state)
        layout = [{'id': row['id'], 'color': PURPLE, 'position': row['position']} for row in state['files']]
        with self.assertRaisesRegex(InputError, '先完成旧批次或恢复'):
            self.sessions.update(sid, {'revision': state['revision'], 'layout': layout})
        self.sessions.persist(state)
        self.assertEqual({row['color'] for row in self.sessions.load(sid)['files']}, {PURPLE, VARIANT})
        durable_json(record, {'session_id': sid, 'status': 'undone', 'recovery_status': 'undone'})
        self.assertEqual({row['color'] for row in self.sessions.load(sid)['files']}, {PURPLE})

    def test_unbound_receipt_can_block_edits_without_authorizing_batch_recovery(self):
        state = self.mix_legacy(self.full())
        sid = state['session_id']
        draft = self.sessions.file(sid)
        before = draft.read_bytes()
        batch = self.pipeline.tasks / ('v3-' + '2' * 24)
        batch.mkdir()
        journal = batch / 'task.json'
        for fields in ({'status': 'running'}, {'status': 'undone', 'task_id': 'v3-' + '3' * 24}, {}):
            with self.subTest(fields=fields):
                durable_json(journal, {'session_id': sid, **fields})
                original = journal.read_bytes()
                self.assertEqual(self.sessions.load(sid), state)
                self.assertEqual(draft.read_bytes(), before)
                with self.assertRaisesRegex(InputError, '本批'):
                    self.pipeline.task(batch.name)
                self.assertEqual(journal.read_bytes(), original)

        # The plan still identifies this draft if the task receipt names another draft.
        other = 'c' * 32
        durable_json(journal, {'session_id': other, 'status': 'running'})
        plan = batch / 'plan-v3.json'
        durable_json(plan, {'job_id': batch.name, 'session_id': sid})
        self.assertEqual(self.sessions.load(sid), state)
        self.assertEqual(draft.read_bytes(), before)
        durable_json(journal, {'session_id': sid, 'status': 'undone'})
        durable_json(plan, {'job_id': batch.name, 'session_id': other})
        self.assertEqual(self.sessions.load(sid), state)
        self.assertEqual(draft.read_bytes(), before)

        # A partial receipt and matching plan for another draft do not block this draft.
        durable_json(journal, {'session_id': other, 'status': 'running'})
        self.assertEqual({row['color'] for row in self.sessions.load(sid)['files']}, {PURPLE})

    def test_preference_only_correction_preserves_confirmed_layout(self):
        state = self.full()
        sid = state['session_id']
        for row in state['files']:
            row['color'] = VARIANT
        state['active_color'] = VARIANT
        self.sessions.persist(state)
        plan = self.pipeline.prepare(sid, 'organize')
        state['tool_version'] = '3.4.0'
        state['extra_colors'] = [PURPLE, VARIANT]
        state['active_color'] = PURPLE
        durable_json(self.sessions.file(sid), state)
        recovered = self.sessions.load(sid)
        self.assertEqual(recovered['revision'], state['revision'])
        self.assertEqual(recovered['content_revision'], state['content_revision'])
        self.assertEqual(recovered['active_color'], VARIANT)
        self.assertEqual(recovered['extra_colors'], [VARIANT])
        self.assertEqual({row['color'] for row in recovered['files']}, {VARIANT})
        result = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'organized', result.get('error'))

    def test_341_can_undo_a_340_batch_after_legacy_name_recovery(self):
        state = self.full()
        class PreviousVersion(Pipeline):
            version = '3.4.0'
        pipeline = PreviousVersion(self.sessions)
        plan = pipeline.prepare(state['session_id'], 'organize')
        job = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(job['status'], 'organized', job.get('error'))
        changed = self.sessions.load(state['session_id'])
        self.mix_legacy(changed)
        recovered = self.pipeline.undo(job['task_id'])
        self.assertEqual(snapshot_rows(recovered), snapshot_rows(state))

    def test_unaffected_340_selected_file_confirmation_remains_readable(self):
        item = self.purple(1)
        state = self.sessions.open_root(
            self.root, paths=[item], session_id='sel-' + uuid.uuid4().hex)
        signed = self.sessions.export(state, confirmed=True)
        signed['tool_version'] = '3.4.0'
        path = self.base / 'v6.json'
        durable_json(path, signed)
        reread, *_ = context(self.sessions, SimpleNamespace(order=path, only_organize=False, action=None))
        self.assertEqual(reread['session_id'], state['session_id'])
        self.assertEqual(snapshot_rows(reread), snapshot_rows(state))


if __name__ == '__main__':
    unittest.main()
