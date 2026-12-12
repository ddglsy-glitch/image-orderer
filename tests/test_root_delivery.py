"""Process-level and HTTP regressions using disposable images and reports."""

from contextlib import contextmanager
from pathlib import Path
import io
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

from PIL import Image

MAINTAINED = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', MAINTAINED))
sys.path.insert(0, str(SCRIPTS))
from catalog_v31 import Reports
from local_app_v34 import LocalServer
from pipeline_v34 import Pipeline
from session_v34 import Sessions


WORKER = r'''
import os, sys, time
from pathlib import Path

sys.path.insert(0, sys.argv.pop(1))
from pipeline_v34 import Pipeline
import pipeline_v3

def wait_at_barrier():
    Path(os.environ['IMAGE_ORDERER_TEST_READY']).touch()
    resume = Path(os.environ['IMAGE_ORDERER_TEST_RESUME'])
    deadline = time.monotonic() + 12
    while not resume.exists() and time.monotonic() < deadline:
        time.sleep(.02)
    if not resume.exists():
        raise RuntimeError('synthetic barrier timed out')

if os.environ['IMAGE_ORDERER_TEST_BOUNDARY'] == 'before_claim':
    execute = Pipeline._execute_transaction
    def paused(self, plan, **kwargs):
        wait_at_barrier()
        return execute(self, plan, **kwargs)
    Pipeline._execute_transaction = paused
else:
    transition = pipeline_v3.transition
    def paused(record, path, direction, **kwargs):
        if direction == 'new':
            wait_at_barrier()
        return transition(record, path, direction, **kwargs)
    pipeline_v3.transition = paused

from workflow_v34 import main
raise SystemExit(main())
'''


class RootAndDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-guard-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.root = self.base / 'S100-synthetic'
        self.root.mkdir()
        self.output = self.base / 'output'
        self.output.mkdir()
        self.report = self.base / 'report.tsv'
        self.report.write_text('seller-sku\tasin1\nS100-Red-S\tSYNTH00001\n', encoding='utf8')
        self.original = self.root / 'Red-10.png'
        Image.new('RGB', (9, 7), 'red').save(self.original)
        self.bytes = self.original.read_bytes()
        self.sessions, self.pipeline, self.state = self.open(self.base / 'workspace')

    def open(self, workspace):
        sessions = Sessions(workspace)
        reports = Reports(sessions)
        reports.apply(reports.preview(self.report)['preview_id'])
        return sessions, Pipeline(sessions), sessions.open_root(self.root)

    def test_review_detects_identical_bytes_in_a_different_generated_file(self):
        from pipeline_v31 import Pipeline as RetainedPipeline
        from rename_files import durable_json
        from session_v3 import identity

        sid = self.state['session_id']
        for route in ('ordinary', 'retained', 'slots'):
            with self.subTest(route=route):
                pipeline = RetainedPipeline(self.sessions) if route == 'retained' else self.pipeline
                engine = pipeline.exports if route == 'slots' else pipeline
                plan = engine.prepare(sid, 'images', output_root=self.output)
                done = pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(done['status'], 'images-ready', done)
                photo, = Path(done['images_dir']).iterdir()
                initial = done['generated_inventory'][photo.name]
                self.assertEqual(initial['file_id'], identity(photo))
                self.assertEqual(pipeline.preview_output(done['task_id'])['changes']['changed'], [])
                parked = photo.rename(self.base / (route + '-original.png'))
                shutil.copyfile(parked, photo)
                self.assertNotEqual(initial['file_id'], identity(photo))
                review = pipeline.preview_output(done['task_id'])
                self.assertEqual(review['changes'], {'added': [], 'removed': [], 'changed': [photo.name]})
                self.assertEqual(review['files'][photo.name]['file_id'], identity(photo))
                packed = pipeline.pack_output(review['preview_id'], background=False)
                self.assertEqual(packed['status'], 'packaged', packed)
                with ZipFile(packed['zip_files'][0]) as archive:
                    self.assertEqual(archive.read(photo.name), photo.read_bytes())
                journal = self.pipeline.task_path(done['task_id']) / 'task.json'
                saved = json.loads(journal.read_bytes())
                saved['generated_inventory'][photo.name].pop('file_id')
                durable_json(journal, saved)
                self.assertEqual(pipeline.preview_output(done['task_id'])['changes']['changed'], [])
                Image.new('RGB', (2, 4), 'green').save(photo)
                self.assertEqual(pipeline.preview_output(done['task_id'])['changes']['changed'], [photo.name])

    @contextmanager
    def worker(self, plan, boundary):
        ready, resume = self.base / 'ready', self.base / 'resume'
        env = {**os.environ, 'IMAGE_ORDERER_TEST_READY': str(ready),
               'IMAGE_ORDERER_TEST_RESUME': str(resume), 'IMAGE_ORDERER_TEST_BOUNDARY': boundary}
        process = subprocess.Popen(
            [sys.executable, '-B', '-X', 'utf8', '-c', WORKER, str(SCRIPTS), 'run',
             '--workspace', str(self.sessions.workspace), '--preview-id', plan['preview_id']],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf8')
        result = {}
        try:
            deadline = time.monotonic() + 8
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(ready.exists(), 'worker did not reach the synthetic barrier')
            yield result
        finally:
            resume.touch()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            if stdout:
                result.update(json.loads(stdout))
            self.assertIn(process.returncode, (0, 2), stderr)

    @staticmethod
    def layout(state):
        return {'revision': state['revision'], 'layout': [{**state['files'][0], 'position': 2}]}

    def test_active_organize_rejects_second_preview_and_draft_write_across_processes(self):
        sid = self.state['session_id']
        first = self.pipeline.prepare(sid, 'organize')
        second = self.pipeline.prepare(sid, 'organize')
        other_sessions, other_pipeline, other_state = self.open(self.base / 'another-workspace')
        other_id = other_state['session_id']
        other_plan = other_pipeline.prepare(other_id, 'organize')
        with self.worker(first, 'during_organize') as organized:
            self.assertEqual(self.pipeline.start(first['preview_id'], background=False)['status'], 'running')
            self.assertEqual(self.sessions.load(sid)['revision'], self.state['revision'])
            for sessions, state in ((self.sessions, self.state), (other_sessions, other_state)):
                with self.assertRaisesRegex(ValueError, '另一个进程处理'):
                    sessions.update(state['session_id'], self.layout(state))
            for pipeline, preview in ((self.pipeline, second), (other_pipeline, other_plan)):
                failed = pipeline.start(preview['preview_id'], background=False)
                self.assertEqual(failed['status'], 'organize-failed')
                self.assertIn('另一个进程处理', failed['error'])
                self.assertFalse((pipeline.task_path(failed['task_id']) / 'organize-record.json').exists())
            self.assertEqual(self.original.read_bytes(), self.bytes)
        self.assertEqual(organized['status'], 'organized')
        self.assertEqual(self.sessions.load(sid)['history'], [first['job_id']])
        self.assertEqual((self.root / 'Red-1.png').read_bytes(), self.bytes)
        self.pipeline.undo(first['job_id'])
        self.assertEqual(self.original.read_bytes(), self.bytes)

    def test_worker_rechecks_revision_if_draft_was_saved_after_admission(self):
        sid = self.state['session_id']
        plan = self.pipeline.prepare(sid, 'organize')
        with self.worker(plan, 'before_claim') as failed:
            saved = self.sessions.update(sid, self.layout(self.state))
        self.assertEqual(failed['status'], 'organize-failed')
        self.assertIn('布局已变更', failed['error'])
        state = self.sessions.load(sid)
        self.assertEqual(state['revision'], saved['revision'])
        self.assertEqual(state['files'][0]['position'], 2)
        self.assertFalse(state['history'])
        self.assertEqual(self.original.read_bytes(), self.bytes)

    def test_root_leases_cover_both_directions_of_subfolder_overlap(self):
        subfolder = self.root / 'subfolder'
        sibling = self.base / 'unrelated'
        for folder in (subfolder, sibling):
            folder.mkdir()
        check = '''
import sys
sys.path.insert(0, sys.argv[1])
from root_journal import transaction
with transaction(sys.argv[2], required=False) as owned:
    print(int(owned))
'''

        def claims(root):
            return subprocess.check_output([sys.executable, '-B', '-c', check, str(SCRIPTS), str(root)],
                                           text=True, timeout=5).strip()

        for held, blocked in ((self.root, subfolder), (subfolder, self.root)):
            with self.sessions.lock_root(held):
                self.assertEqual(claims(blocked), '0')
                self.assertEqual(claims(sibling), '1')
            self.assertEqual(claims(blocked), '1')

    def test_suffix_preview_does_not_write_into_a_newly_registered_draft(self):
        from preparation_v33 import Preparation
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('suffix', root=self.root)
        later = Sessions(self.sessions.workspace).open_root(self.root)
        with self.assertRaisesRegex(ValueError, '相关排图任务已变化'):
            prep.start(plan['preview_id'], background=False)
        self.assertEqual(self.sessions.load(later['session_id'])['files'][0]['source_path'], str(self.original))
        self.assertEqual(self.original.read_bytes(), self.bytes)

    def test_suffix_undo_reports_drafts_opened_after_the_rename(self):
        from preparation_v33 import Preparation

        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('suffix', root=self.root)
        renamed = prep.start(plan['preview_id'], background=False)
        self.assertEqual(renamed['affected_session_ids'], [self.state['session_id']])
        later = self.sessions.open_root(self.root)
        self.assertEqual(later['files'][0]['source_path'], str(self.root / 'Red-10-.png'))

        restored = prep.undo(renamed['task_id'])
        self.assertEqual(restored['status'], 'undone')
        self.assertCountEqual(restored['affected_session_ids'], [self.state['session_id'], later['session_id']])
        state = self.sessions.load(later['session_id'])
        self.assertEqual(state['revision'], later['revision'] + 1)
        self.assertEqual(state['files'][0]['source_path'], str(self.original))
        self.assertEqual(self.original.read_bytes(), self.bytes)

    def test_competing_report_activation_rechecks_the_baseline_after_waiting(self):
        from task_journal import transaction

        reports = Reports(self.sessions)
        previews = []
        for index in (2, 3):
            report = self.base / f'report-{index}.tsv'
            report.write_text(f'seller-sku\tasin1\nS100-Red-S\tSYNTH0000{index}\n', encoding='utf8')
            previews.append(reports.preview(report))
        entered = self.base / 'activation-entered'
        worker = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
Path(sys.argv.pop(1)).touch()
from workflow_v34 import main
raise SystemExit(main())
'''
        with transaction(self.sessions.workspace / 'catalog-current.json'):
            process = subprocess.Popen([sys.executable, '-B', '-X', 'utf8', '-c', worker,
                str(SCRIPTS), str(entered), 'report-apply', '--workspace', str(self.sessions.workspace),
                '--preview-id', previews[1]['preview_id']], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                encoding='utf8')
            try:
                deadline = time.monotonic() + 5
                while not entered.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(entered.exists())
                with self.assertRaises(subprocess.TimeoutExpired):
                    process.wait(.4)
                reports.apply(previews[0]['preview_id'])
            except Exception:
                process.kill()
                process.communicate()
                raise
        try:
            stdout, stderr = process.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        self.assertEqual(process.returncode, 2, stderr)
        self.assertIn('已有其他报告更新', json.loads(stdout)['error'])
        self.assertEqual(self.sessions.catalog()['version'], previews[0]['version'])

    def test_confirmed_merge_sources_keep_distinct_exact_products(self):
        from preparation_v33 import Preparation

        report = self.base / 'case-sensitive.tsv'
        report.write_text('seller-sku\tasin1\nA1-Red-S\tSYNTH00001\na1-Red-S\tSYNTH00002\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        sources = []
        for product, name, color in (('A1', 'ascending', 'red'), ('a1', 'descending', 'blue')):
            folder = self.base / name
            folder.mkdir()
            Image.new('RGB', (9, 7), color).save(folder / 'Red-1.png')
            state = self.sessions.open_root(folder)
            self.sessions.confirm_product(state['session_id'], product, state['revision'])
            sources.append(str(folder))
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('merge', sources=sources, output_root=self.output)
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'a1'])
        self.assertFalse(plan['merge_product'])
        ready = prep.start(plan['preview_id'], background=False)
        self.assertEqual(ready['status'], 'merge-ready')
        state = self.sessions.load(ready['session_id'])
        self.assertFalse(state['product'])
        with self.assertRaisesRegex(ValueError, '款号'):
            self.pipeline.prepare(state['session_id'], 'package', output_root=self.output)

    def test_nested_manual_source_cannot_be_replaced_by_automatic_parent_product(self):
        from preparation_v33 import Preparation

        report = self.base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nS100-Red-S\tSYNTH00001\nS200-Red-S\tSYNTH00002\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        nested, other = self.root / 'nested', self.base / 'S100-other'
        for folder in (nested, other):
            folder.mkdir()
            Image.new('RGB', (9, 7), 'green').save(folder / 'Red-2.png')
        state = self.sessions.open_root(nested)
        self.sessions.confirm_product(state['session_id'], 'S200', state['revision'])
        prep = Preparation(self.sessions, self.pipeline)
        sources = [str(self.root), str(other)]
        plan = prep.prepare('merge', sources=sources, output_root=self.output)
        self.assertEqual(plan['merge_product_candidates'], ['S100', 'S200'])
        self.assertFalse(plan['merge_product'])
        root = self.sessions.open_root(self.root)
        self.sessions.confirm_product(root['session_id'], 'S100', root['revision'])
        plan = prep.prepare('merge', sources=sources, output_root=self.output)
        self.assertEqual(plan['merge_product'], 'S100')

    def test_legacy_manifest_rename_waits_for_the_same_source_lease(self):
        from image_zip import sha256

        filename = self.original.name
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind':'confirmed',
                    'operation':'order-and-rename', 'folder_name':self.root.name, 'unmarked_policy':'keep',
                    'untouched':[], 'files':[{'path':filename, 'size':len(self.bytes), 'sha256':sha256(self.original)}],
                    'groups':[{'id':'Red', 'label':'Red', 'order':[filename], 'slots':{filename:'MAIN'},
                               'excluded':[], 'confirmed':True, 'confirmed_at':'2026-11-24T01:02:03Z'}],
                    'renames':[{'source':filename, 'target':'Red-1.png'}]}
        order = self.base / 'confirmed-legacy.json'
        order.write_text(json.dumps(manifest), encoding='utf8')
        command = [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'rename',
                   '--workspace', str(self.sessions.workspace), '--root', str(self.root), '--order', str(order)]
        with self.sessions.lock_root(self.root):
            refused = subprocess.run(command, capture_output=True, encoding='utf8', timeout=8)
            self.assertEqual(refused.returncode, 2)
            self.assertIn('另一个进程处理', json.loads(refused.stdout)['error'])
            self.assertEqual(self.original.read_bytes(), self.bytes)
        completed = subprocess.run(command, capture_output=True, encoding='utf8', timeout=8)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual((self.root / 'Red-1.png').read_bytes(), self.bytes)

    def test_slot_export_claims_the_archive_directory_of_its_chosen_image(self):
        extra = self.root / 'Red-20.png'
        Image.new('RGB', (9, 7), 'green').save(extra)
        expected = extra.read_bytes()
        state = self.sessions.open_root(self.root)
        sid = state['session_id']
        rows = [{**row, 'position': 1 if Path(row['source_path']) == self.original else None} for row in state['files']]
        self.sessions.update(sid, {'revision':state['revision'], 'layout':rows})
        organize = self.pipeline.prepare(sid, 'organize')
        self.assertEqual(self.pipeline.start(organize['preview_id'], background=False)['status'], 'organized')
        state = self.sessions.load(sid)
        extra_row = next(row for row in state['files'] if row['position'] is None)
        archive = Path(extra_row['source_path']).parent
        self.assertEqual(Path(extra_row['source_path']).read_bytes(), expected)
        rows = [{**row, 'position': 2} if row['id'] == extra_row['id'] else row for row in state['files']]
        self.sessions.update(sid, {'revision':state['revision'], 'layout':rows})
        preview = self.pipeline.exports.prepare(sid, 'package', slots=['PT01'], output_root=self.output)
        command = [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'slot-run',
                   '--workspace', str(self.sessions.workspace), '--preview-id', preview['preview_id']]
        with self.sessions.lock_root(archive):
            first = subprocess.run(command, capture_output=True, encoding='utf8', timeout=8)
            self.assertEqual(first.returncode, 2)
            failed = json.loads(first.stdout)
            self.assertIn('另一个进程处理', failed['error'])
            self.assertFalse(list(self.output.iterdir()))
        final = self.pipeline.retry_package(failed['task_id'], background=False)
        with ZipFile(final['zip_files'][0]) as zipped:
            self.assertEqual(zipped.namelist(), ['SYNTH00001.PT01.png'])
            self.assertEqual(zipped.read('SYNTH00001.PT01.png'), expected)

    def test_legacy_save_and_report_switch_hold_the_root_across_revision_check_and_write(self):
        from session_v3 import Sessions as OriginalSessions
        from session_v31 import Sessions as RetainedSessions

        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'draft-save-locks')))
        changed_report = self.base / 'updated.tsv'
        changed_report.write_text('SKU\tASIN\nS100-Red-S\tSYNTH00002\n', encoding='utf8')
        reports = Reports(self.sessions)
        report = reports.preview(changed_report)
        reports.apply(report['preview_id'])
        sid = self.state['session_id']
        draft_path = self.sessions.file(sid)
        worker = '''
from importlib import import_module
from pathlib import Path
import json
import sys
import time
sys.path.insert(0, sys.argv[1])
module, mode, workspace, sid, revision, version, ready, resume = sys.argv[2:]

def barrier():
    Path(ready).touch()
    deadline = time.monotonic() + 12
    while not Path(resume).exists() and time.monotonic() < deadline:
        time.sleep(.02)
    if not Path(resume).exists():
        raise RuntimeError('synthetic save barrier timed out')

class PausedSessions(import_module(module).Sessions):
    def persist(self, state):
        if mode == 'save':
            barrier()
        return super().persist(state)

    def switch_preview(self, session_id, version=None):
        result = super().switch_preview(session_id, version)
        barrier()
        return result

sessions = PausedSessions(workspace)
if mode == 'switch':
    saved = sessions.switch_catalog(sid, version, int(revision))
else:
    state = sessions.load(sid)
    layout = [{**state['files'][0], 'position': 2}]
    saved = sessions.update(sid, {'revision': int(revision), 'layout': layout})
print(json.dumps(saved, ensure_ascii=False))
'''
        for module, mode in (('session_v3', 'save'), ('session_v31', 'save'), ('session_v31', 'switch')):
            with self.subTest(module=module, mode=mode):
                state = self.sessions.load(sid)
                before = draft_path.read_bytes()
                payload = {'revision': state['revision'], 'layout': [{**state['files'][0], 'position': 3}]}
                ready = self.base / f'{module}-{mode}-ready'
                resume = self.base / f'{module}-{mode}-resume'
                args = [str(SCRIPTS), module, mode, str(self.sessions.workspace), sid, str(state['revision']),
                        report['version'], str(ready), str(resume)]
                with subprocess.Popen([sys.executable, '-B', '-X', 'utf8', '-c', worker, *args],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf8') as process:
                    try:
                        deadline = time.monotonic() + 8
                        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                            time.sleep(.02)
                        self.assertTrue(ready.exists(), 'legacy worker did not reach the save barrier')
                        with self.assertRaisesRegex(ValueError, '另一个进程处理'):
                            self.sessions.update(sid, payload)
                        self.assertEqual(draft_path.read_bytes(), before)
                    finally:
                        resume.touch()
                    stdout, stderr = process.communicate(timeout=12)
                    self.assertEqual(process.returncode, 0, stdout + stderr)
                committed = json.loads(draft_path.read_text(encoding='utf8'))
                self.assertEqual(committed['revision'], state['revision'] + 1)
                self.assertEqual(committed['files'][0]['position'], 2 if mode == 'save' else state['files'][0]['position'])
                if mode == 'switch':
                    self.assertEqual(committed['catalog_version'], report['version'])
                with self.assertRaisesRegex(ValueError, '页面数据已过期'):
                    self.sessions.update(sid, payload)

        before = draft_path.read_bytes()
        current = self.sessions.load(sid)
        for engine in (OriginalSessions, RetainedSessions):
            preview = engine(self.sessions.workspace).update(sid, {
                'revision': current['revision'], 'layout': [{**current['files'][0], 'position': 4}],
            }, save=False)
            self.assertEqual(preview['files'][0]['position'], 4)
            self.assertEqual(preview['revision'], current['revision'])
            self.assertEqual(draft_path.read_bytes(), before)

    def test_legacy_preview_migration_cannot_overwrite_a_concurrent_save(self):
        from rename_files import durable_json
        from session_v33 import LEGACY_ERROR

        sid = self.state['session_id']
        self.state['files'][0].update(supported=False, preview_error=LEGACY_ERROR)
        durable_json(self.sessions.file(sid), self.state)
        started = self.base / 'legacy-sha-started'
        resume = self.base / 'legacy-sha-resume'
        worker = '''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import session_v33
from session_v34 import Sessions
real_inspect = session_v33.inspect_image
def pause(path):
    Path(sys.argv[4]).touch()
    deadline = time.monotonic() + 10
    while not Path(sys.argv[5]).exists() and time.monotonic() < deadline:
        time.sleep(.02)
    return real_inspect(path)
session_v33.inspect_image = pause
Sessions(sys.argv[2]).load(sys.argv[3])
'''
        worker_args = [str(SCRIPTS), str(self.sessions.workspace), sid, str(started), str(resume)]
        with subprocess.Popen([sys.executable, '-B', '-c', worker, *worker_args], stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 8
                while not started.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(started.exists())
                unchanged = self.sessions.load(sid)
                self.assertEqual(unchanged['files'][0]['preview_error'], LEGACY_ERROR)
                with self.assertRaisesRegex(ValueError, '另一个进程处理'):
                    self.sessions.update(sid, self.layout(unchanged))
            finally:
                resume.touch()
            _, stderr = process.communicate(timeout=12)
            self.assertEqual(process.returncode, 0, stderr)
        migrated = self.sessions.load(sid)
        self.assertTrue(migrated['files'][0]['supported'])
        saved = self.sessions.update(sid, self.layout(migrated))
        self.assertEqual(self.sessions.load(sid)['revision'], saved['revision'])
        self.assertEqual(self.sessions.load(sid)['files'][0]['position'], 2)

    def test_changed_legacy_extra_keeps_draft_export_and_other_slots_available(self):
        from rename_files import durable_json
        from session_v33 import LEGACY_ERROR

        missing = self.root / 'Red-11.png'
        replaced = self.root / 'Red-12.png'
        intact = self.root / 'Red-13.png'
        for path in (missing, replaced, intact):
            Image.new('RGB', (9, 7), 'blue').save(path)
        state = self.sessions.open_root(self.root)
        sid = state['session_id']
        for row in state['files']:
            if row['source_path'] != str(self.original):
                row.update(position=None, supported=False, preview_error=LEGACY_ERROR)
        durable_json(self.sessions.file(sid), state)
        backup = missing.rename(self.base / 'parked.png')
        original_replaced = replaced.rename(self.base / 'replaced.png')
        Image.new('RGB', (9, 7), 'green').save(replaced)

        def by_path(layout):
            return {row['source_path']: row for row in layout['files']}

        with self.service() as server:
            loaded = json.loads(self.request(server, '/api/session/' + sid))
            rows = by_path(loaded)
            self.assertEqual(rows[str(self.original)]['position'], 1)
            for path in (missing, replaced):
                self.assertFalse(rows[str(path)]['supported'])
                self.assertIn('缺失或已改动', rows[str(path)]['preview_error'])
            self.assertTrue(rows[str(intact)]['supported'])
            self.assertIsNone(rows[str(intact)]['position'])
            exported = json.loads(self.request(server, '/api/export', {'session_id': sid, 'kind': 'draft'}))
            for path, prior in by_path(state).items():
                saved = by_path(exported)[path]
                self.assertEqual((saved['id'], saved['file_id'], saved['sha256'], saved['position']),
                                 (prior['id'], prior['file_id'], prior['sha256'], prior['position']))

        command = [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'slot-run',
                   '--workspace', str(self.sessions.workspace), '--session', sid, '--slot', 'MAIN',
                   '--output-root', str(self.output)]
        result = subprocess.run(command, capture_output=True, encoding='utf8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with ZipFile(json.loads(result.stdout)['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), self.bytes)

        backup.rename(missing)
        original_replaced.replace(replaced)
        with self.service() as server:
            restored = json.loads(self.request(server, '/api/session/' + sid))
            rows = by_path(restored)
            for path in (missing, replaced):
                self.assertTrue(rows[str(path)]['supported'])
                self.assertIsNone(rows[str(path)]['preview_error'])
                self.assertIsNone(rows[str(path)]['position'])

    def test_cli_refuses_to_create_an_unrestorable_draft_from_equivalent_paths(self):
        source = self.base / 'S100 path variants'
        source.mkdir()
        names = ('Red Straße.png', 'Red Strasse.png')
        for index, name in enumerate(names):
            Image.new('RGB', (9, 7), (index * 100, 20, 50)).save(source / name)
        images = {path.name: path.read_bytes() for path in source.iterdir()}
        self.assertEqual(set(images), set(names))
        command = [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py')]
        shared = ['--workspace', str(self.sessions.workspace)]
        drafts = set(self.sessions.session_paths())
        rejected = subprocess.run([*command, 'open', *shared, '--root', str(source)],
                                  capture_output=True, encoding='utf8', timeout=12)
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        error = json.loads(rejected.stdout)['error']
        self.assertIn('无法区分', error)
        for name in names:
            self.assertIn(name, error)
        self.assertEqual(set(self.sessions.session_paths()), drafts)
        self.assertEqual({path.name: path.read_bytes() for path in source.iterdir()}, images)

        # A draft created before the early guard is still readable. Give the
        # same path diagnosis for its export, before producing a broken manifest.
        from rename_files import durable_json
        from session_v3 import scan_photo

        second = source / names[1]
        parked = second.rename(self.base / 'parked-variant.png')
        state = self.sessions.open_root(source)
        parked.rename(second)
        sid = state['session_id']
        prior_manifest = self.sessions.export(state)
        second_row = scan_photo(second, source, ['Red'])
        state['files'].append(second_row)
        prior_manifest['files'].append(second_row)
        durable_json(self.sessions.file(sid), state)
        manifest = self.base / 'ambiguous.json'
        rejected = subprocess.run([*command, 'export', *shared, '--session', sid, '--output', str(manifest)],
                                  capture_output=True, encoding='utf8', timeout=12)
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        error = json.loads(rejected.stdout)['error']
        self.assertIn('无法区分', error)
        for name in names:
            self.assertIn(name, error)
        self.assertFalse(manifest.exists())
        self.assertEqual(len(self.sessions.load(sid)['files']), 2)
        before = self.sessions.file(sid).read_bytes()
        with self.service() as server:
            with self.assertRaises(HTTPError) as rejected:
                self.request(server, '/api/import', {'session_id': sid, 'revision': state['revision'],
                                                     'order': prior_manifest})
            error = json.loads(rejected.exception.read())['error']
            self.assertIn('无法区分', error)
            for name in names:
                self.assertIn(name, error)
        self.assertEqual(self.sessions.file(sid).read_bytes(), before)

    @contextmanager
    def service(self, server_type=LocalServer):
        server = server_type(self.sessions.workspace)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_reviewed_recovery_does_not_recertify_a_modified_zip(self):
        from rename_files import durable_json
        from image_zip import sha256

        plan = self.pipeline.prepare(self.state['session_id'], 'images', output_root=self.output)
        images = self.pipeline.start(plan['preview_id'], background=False)
        job_id = images['task_id']
        preview = self.pipeline.preview_output(job_id)
        packaged = self.pipeline.pack_output(preview['preview_id'], background=False)
        delivered = Path(packaged['zip_files'][0])
        receipt = self.pipeline.task_path(job_id) / ('pack-' + preview['preview_id'] + '.json')
        before = receipt.read_bytes()
        with ZipFile(delivered, 'a') as archive:
            names = archive.namelist()
            archive.comment = b'changed after publication'
        digest = sha256(delivered)
        with ZipFile(delivered) as archive:
            self.assertEqual(archive.namelist(), names)
            self.assertEqual(archive.read(names[0]), self.bytes)
        # Restore the last durable running state from before completion. The
        # delivery folder and approval receipt were already written then.
        journal = self.pipeline.task_path(job_id) / 'task.json'
        interrupted = dict(images, status='running', stage='reviewed-packaging', worker_pid=0,
                           pack_preview_id=preview['preview_id'], pack_receipt_version=packaged['pack_receipt_version'])
        durable_json(journal, interrupted)
        failed = self.pipeline.task(job_id)
        self.assertEqual(failed['status'], 'review-pack-failed')
        self.assertIn('摘要与原交付回执不同', failed['error'])
        self.assertEqual(receipt.read_bytes(), before)
        for empty in (False, True):
            with self.subTest(empty_receipt=empty):
                receipt.unlink(missing_ok=True)
                if empty:
                    receipt.write_text('{}', encoding='utf8')
                durable_json(journal, interrupted)
                failed = self.pipeline.task(job_id)
                self.assertEqual(failed['status'], 'review-pack-failed')
                self.assertIn('找不到本次 ZIP 的原交付回执', failed['error'])
                self.assertEqual(receipt.exists(), empty)
        newer = self.pipeline.preview_output(job_id)
        delivered_again = self.pipeline.pack_output(newer['preview_id'], background=False)
        self.assertEqual(delivered_again['status'], 'packaged')
        self.assertNotEqual(delivered_again['zip_output'], str(delivered.parent))
        self.assertEqual(sha256(delivered), digest)

    @staticmethod
    def request(server, uri, body=None):
        request = Request(server.origin + uri, data=None if body is None else json.dumps(body).encode(),
                          headers={'X-Glassbox-Token':server.token, 'Origin':server.origin,
                                   'Content-Type':'application/json'})
        with urlopen(request, timeout=8) as response:
            return response.read()

    def test_reviewed_zip_link_and_directory_stay_bound_to_the_delivered_version(self):
        plan = self.pipeline.prepare(self.state['session_id'], 'images', output_root=self.output)
        images = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(images['status'], 'images-ready')
        job_id = images['task_id']
        reviewed = self.pipeline.preview_output(job_id)
        first = self.pipeline.pack_output(reviewed['preview_id'], background=False)
        uri = '/api/download/' + job_id + '/0'
        old_version = Path(first['zip_output']).name
        old_url = uri + '?' + urlencode({'version':old_version})
        with self.service() as server:
            old_bytes = self.request(server, old_url)
            copy = Path(images['images_dir']) / 'SYNTH00001.PT01.png'
            shutil.copyfile(Path(images['images_dir']) / 'SYNTH00001.MAIN.png', copy)
            reviewed = self.pipeline.preview_output(job_id)
            second = self.pipeline.pack_output(reviewed['preview_id'], background=False)
            self.assertNotEqual(first['zip_output'], second['zip_output'])
            self.assertEqual(self.request(server, old_url), old_bytes)
            with ZipFile(io.BytesIO(old_bytes)) as zipped:
                self.assertEqual(zipped.namelist(), ['SYNTH00001.MAIN.png'])
            new_url = uri + '?' + urlencode({'version':Path(second['zip_output']).name})
            with ZipFile(io.BytesIO(self.request(server, new_url))) as zipped:
                self.assertEqual(zipped.namelist(), ['SYNTH00001.MAIN.png', 'SYNTH00001.PT01.png'])
            with patch('local_app_v32.os.startfile', create=True):
                opened = json.loads(self.request(server, '/api/open-output',
                                                 {'job_id':job_id,'version':old_version}))
            self.assertEqual(opened['path'], first['zip_output'])
            receipt = self.pipeline.task_path(job_id) / ('pack-' + first['pack_preview_id'] + '.json')
            recorded = receipt.read_bytes()
            legacy = json.loads(recorded)
            self.assertIn('sha256', legacy.pop('packages')[0])
            receipt.write_text(json.dumps(legacy), encoding='utf8')
            self.assertEqual(self.request(server, old_url), old_bytes)
            damaged = bytearray(old_bytes)
            damaged[0] ^= 1
            Path(first['zip_files'][0]).write_bytes(damaged)
            for legacy_receipt in (True, False):
                if not legacy_receipt:
                    receipt.write_bytes(recorded)
                with self.assertRaises(HTTPError) as error:
                    self.request(server, old_url)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
            with self.assertRaises(HTTPError) as error:
                self.request(server, uri + '?version=ZIP-000000000000')
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

    @unittest.skipUnless(shutil.which('node'), 'requires Node for the retained desktop scripts')
    def test_retained_desktop_follows_an_organized_batch_until_zip_success_or_failure(self):
        from local_app_v3 import LocalServer as ServerV3
        from local_app_v31 import LocalServer as ServerV31

        script = '''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {writeFileSync} = require('node:fs');
const [origin, token, asset, session, job, mode, release] = process.argv.slice(1);
(async () => {
  const source = await (await fetch(origin + '/assets/' + asset, {headers:{'X-Glassbox-Token':token, Connection:'close'}})).text();
  const section = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
  const S = {}, notices = [], requests = [], stages = [];
  const result = {
    set innerHTML(markup) {
      this.markup = markup;
      stages.push({status:S.job.status, stage:S.job.stage, markup});
      if (S.job.status === 'organized' && S.job.action === 'package') writeFileSync(release, 'checked');
    },
    get innerHTML() {return this.markup;},
  };
  const view = vm.createContext({
    S, $:id => result, esc:String, BOOT:{token}, render(){}, busy(){}, async flush(){}, async syncCatalog(){},
    async recent(){}, notice:message=>notices.push(message), setSession:state=>S.session=state,
    setTimeout:(fn, ms)=>setTimeout(fn, Math.min(ms, 25)),
    fetch(path, options) {
      requests.push(path);
      return fetch(origin + path, {...options, headers:{...options.headers, Connection:'close'}});
    },
  });
  const resultStart = asset === 'app-v31.js' ? 'function outputVersion(' : 'function zipDownloadWarning(';
  vm.runInContext([
    section('async function apiJson(', 'function titleOf('),
    section('async function loadSession(', 'async function openFolder('),
    section(resultStart, 'async function preview('),
    section('async function pollJob(', 'async function execute('),
  ].join('\\n'), view);
  const verifyPanel = () => {
    assert.equal(S.job.task_id, job);
    assert.equal(S.job.status, 'package-failed');
    assert.equal(result.hidden, false);
    assert.equal(result.className, 'result error');
    assert.match(result.innerHTML, /synthetic ZIP write failed/);
    assert.match(result.innerHTML, /data-job-action="retry"/);
    assert.match(result.innerHTML, /data-job-action="undo"/);
  };
  // Direct polling follows execution in an open draft. The success case reopens it via loadSession.
  if (mode !== 'success') view.setSession(await view.api('/api/session/' + session));
  if (mode === 'organize') {
    await view.pollJob(job);
    assert.equal(S.job.status, 'organized');
    assert.equal(S.working, false);
    assert.doesNotMatch(result.innerHTML, /progress-bar/);
    assert.match(result.innerHTML, /data-job-action="undo"/);
    assert.equal(requests.filter(path => path === '/api/task/' + job).length, 1);
  } else {
    if (mode === 'failure') {
      await view.pollJob(job);
      verifyPanel();
      assert.match(notices.at(-1), /synthetic ZIP write failed/);
      S.job = null;
      await view.loadSession(session);
      verifyPanel();
    } else {
      await view.loadSession(session);
      assert.equal(S.job.status, 'packaged');
      assert.equal(S.working, false);
      assert(result.innerHTML.includes('href="/api/download/'));
    }
    const intermediate = stages.find(value => value.status === 'organized');
    assert(intermediate);
    assert.match(intermediate.markup, /progress-bar/);
    assert.doesNotMatch(intermediate.markup, /data-job-action="(?:undo|open)"/);
  }
  await assert.rejects(view.api('/api/save',{session_id:session,revision:-1,layout:[]}), /页面数据已过期/);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        for server_type, asset in ((ServerV3, 'app-v3.js'), (ServerV31, 'app-v31.js')):
            with self.service(server_type) as server:
                for mode in ('failure', 'success', 'organize'):
                    with self.subTest(version=server_type.__module__, mode=mode):
                        root = self.base / server_type.__module__ / mode / 'S100'
                        root.mkdir(parents=True)
                        (root / 'Red-1.png').write_bytes(self.bytes)
                        draft = server.sessions.open_root(root)
                        sid = draft['session_id']
                        pipeline = server.pipeline
                        action = 'organize' if mode == 'organize' else 'package'
                        options = {'output_root': self.output} if server_type is ServerV31 else {}
                        plan = pipeline.prepare(sid, action, **options)
                        release = root.parent / 'saw-organized'
                        package = pipeline._package

                        def pause_after_organizing(*args):
                            deadline = time.monotonic() + 8
                            while not release.exists() and time.monotonic() < deadline:
                                time.sleep(.01)
                            if not release.exists():
                                raise RuntimeError('browser did not observe the pre-ZIP stage')
                            return package(*args)

                        def run_browser():
                            if mode == 'organize':
                                # Start the browser poll with an already terminal organize-only task.
                                task = pipeline.start(plan['preview_id'], background=False)
                                self.assertEqual(task['status'], 'organized', task)
                            else:
                                task = json.loads(self.request(server, '/api/run', {'preview_id': plan['preview_id']}))
                            return subprocess.run([shutil.which('node'), '-e', script, server.origin, server.token, asset,
                                                   sid, task['task_id'], mode, str(release)], capture_output=True,
                                                  encoding='utf8', timeout=15)

                        with patch.object(pipeline, '_package', side_effect=pause_after_organizing):
                            if mode == 'failure':
                                with (patch('image_zip.build', side_effect=OSError('synthetic ZIP write failed')),
                                      patch('archive_stage.ArchiveStage.build', side_effect=OSError('synthetic ZIP write failed'))):
                                    result = run_browser()
                            else:
                                result = run_browser()
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v31_layout_keeps_exact_color_slots_and_refuses_ambiguous_zip_mapping(self):
        from local_app_v31 import LocalServer as ServerV31

        with self.service(ServerV31) as server:
            report = self.base / 'legacy-colors.tsv'
            report.write_text('seller-sku\tasin1\nS100-Blue-Green-S\tSYNTH00002\n'
                              'S100-Blue Green-S\tSYNTH00003\nS200-Black-S\tSYNTH00004\n', encoding='utf8')
            server.reports.apply(server.reports.preview(report)['preview_id'])
            server.sessions.set_output(self.output)
            root = self.base / 'legacy-colors' / 'S100'
            root.mkdir(parents=True)
            for name in ['Photo-1.png', 'Photo-2.png']:
                (root / name).write_bytes(self.bytes)
            draft = server.sessions.open_root(root)
            sid = draft['session_id']

            def save(state, rows):
                return json.loads(self.request(server, '/api/save', {'session_id': sid, 'revision': state['revision'],
                                                                    'layout': rows}))

            rows = [{**row, 'color': color, 'position': 1}
                    for row, color in zip(draft['files'], ['Blue-Green', 'Blue Green'])]
            saved = save(draft, rows)
            self.assertEqual([(row['color'], row['position']) for row in saved['files']],
                             [('Blue-Green', 1), ('Blue Green', 1)])
            with self.assertRaises(HTTPError) as duplicate:
                save(saved, [rows[0], {**rows[1], 'color': rows[0]['color']}])
            with duplicate.exception as refused:
                self.assertIn('同色同位置', json.loads(refused.read())['error'])
            with self.assertRaises(HTTPError) as conflict:
                self.request(server, '/api/preview', {'session_id': sid, 'revision': saved['revision'],
                                                      'action': 'package'})
            with conflict.exception as refused:
                self.assertRegex(json.loads(refused.read())['error'], '颜色.*冲突')
            self.assertEqual({path.name for path in root.iterdir()}, {'Photo-1.png', 'Photo-2.png'})

            plan = server.pipeline.prepare(sid, 'organize')
            organized = server.pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(organized['status'], 'organized', organized)
            self.assertEqual({path.name for path in root.iterdir()}, {'Blue-Green-1.png', 'Blue Green-1.png'})
            updated = server.sessions.load(sid)
            selected = save(updated, [row if row['color'] == 'Blue-Green' else {**row, 'position': None}
                                      for row in updated['files']])
            unambiguous = self.base / 'unambiguous-colors.tsv'
            unambiguous.write_text('seller-sku\tasin1\nS100-Blue-Green-S\tSYNTH00002\n', encoding='utf8')
            version = server.reports.apply(server.reports.preview(unambiguous)['preview_id'])['version']
            server.sessions.switch_catalog(sid, version, selected['revision'])
            plan = server.pipeline.prepare(selected['session_id'], 'package')
            result = server.pipeline.start(plan['preview_id'], background=False)
            self.assertEqual(result['status'], 'packaged', result)
            with ZipFile(result['zip_files'][0]) as archive:
                self.assertEqual(archive.namelist(), ['SYNTH00002.MAIN.png'])
                self.assertEqual(archive.read(archive.namelist()[0]), self.bytes)

    def test_desktop_restores_legacy_overflow_without_changing_confirmed_operations(self):
        from local_app_v3 import LocalServer as ServerV3
        from local_app_v31 import LocalServer as ServerV31
        from local_app_v32 import LocalServer as ServerV32
        from image_zip import sha256

        red = [f'Red-{index:02d}.png' for index in range(1, 13)]
        blue = ['Blue-01.png', 'Blue-02.png']
        records = [{'path': name, 'size': len(self.bytes), 'sha256': sha256(self.original)} for name in red + blue]
        implicit = red[:9] + [red[11], red[9], red[10]]
        explicit = [red[10], red[11], *red[:7], red[9], red[8], red[7]]
        explicit_slots = dict(zip(red, ['MAIN', 'PT01', 'PT03', 'PT04', 'PT05', 'PT06',
                                             'PT07', 'PT08', 'PT09', 'PT11', 'PT20', 'PT99']))
        common = {'format': 'glassbox-image-order', 'kind': 'confirmed', 'folder_name': 'S100', 'files': records}
        group_base = {'confirmed': True, 'confirmed_at': '2026-11-24T01:02:03Z', 'excluded': []}
        for server_type in (ServerV3, ServerV31, ServerV32, LocalServer):
            with self.subTest(server=server_type.__module__), self.service(server_type) as server:
                root = self.base / server_type.__module__ / 'S100'
                root.mkdir(parents=True)
                for name in red + blue:
                    (root / name).write_bytes(self.bytes)
                state = server.sessions.open_root(root)
                sid, pinned = state['session_id'], state['catalog_version']
                for version, order in ((1, implicit), (2, explicit)):
                    red_group = {**group_base, 'id': 'red', 'label': 'Red', 'order': order}
                    blue_group = {**group_base, 'id': 'blue', 'label': 'Blue', 'order': [blue[0]], 'excluded': [blue[1]]}
                    manifest = {**common, 'format_version': version, 'groups': [red_group, blue_group]}
                    if version == 1:
                        manifest['unassigned'] = []
                        expected = {name: index for index, name in enumerate(order[:9], 1)}
                    else:
                        red_group['slots'] = explicit_slots
                        blue_group['slots'] = {blue[0]: 'PT03'}
                        manifest.update(unmarked_policy='keep', untouched=[])
                        expected = {name: int(slot[2:])+1 if slot != 'MAIN' else 1
                                    for name, slot in explicit_slots.items() if slot == 'MAIN' or int(slot[2:]) <= 8}
                    before = server.sessions.file(sid).read_bytes()
                    with self.assertRaisesRegex(ValueError, 'PT09.*先恢复'):
                        server.sessions.import_order(sid, manifest, save=False)
                    self.assertEqual(server.sessions.file(sid).read_bytes(), before)

                    result = json.loads(self.request(server, '/api/import', {'session_id': sid,
                        'revision': state['revision'], 'order': manifest}))
                    state = json.loads(self.request(server, '/api/session/' + sid))
                    overflow = [name for name in order if name not in expected]
                    self.assertIn(f'{len(overflow)} 张图片超出九格', result['restore_warning'])
                    self.assertNotIn('restore_warning', state)
                    self.assertEqual(state['catalog_version'], pinned)
                    self.assertEqual([row['origin_relative'] for row in state['files'] if row['color'] == 'Red' and row['position'] is None], overflow)
                    self.assertEqual({row['origin_relative']: row['position'] for row in state['files']
                                      if row['color'] == 'Red' and row['position'] is not None}, expected)
                    self.assertEqual([(row['origin_relative'], row['position']) for row in state['files'] if row['color'] == 'Blue'],
                                     [(blue[0], 1 if version == 1 else 4), (blue[1], None)])
                    self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()},
                                     {name: self.bytes for name in red + blue})

                if server_type is LocalServer:
                    order_file, mapping = self.base / 'legacy-overflow.json', self.base / 'legacy-mapping.json'
                    order_file.write_text(json.dumps(manifest), encoding='utf8')
                    mapping.write_text(json.dumps({'Red':['SYNTH00001'], 'Blue':['SYNTH00002']}), encoding='utf8')
                    packaged = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow.py'), 'package',
                                               '--workspace', str(server.sessions.workspace), '--root', str(root),
                                               '--order', str(order_file), '--mapping', str(mapping)],
                                              capture_output=True, encoding='utf8', timeout=12)
                    self.assertEqual(packaged.returncode, 0, packaged.stdout + packaged.stderr)
                    task = json.loads(packaged.stdout)
                    with ZipFile(Path(task['zip_output']) / task['packages'][0]['name']) as archive:
                        self.assertEqual(set(archive.namelist()), {f'SYNTH00001.{slot}.png' for slot in explicit_slots.values()}
                                         | {'SYNTH00002.PT03.png'})

                manifest['groups'][0]['slots'] = {**explicit_slots, red[0]: 'PT100'}
                with self.assertRaises(HTTPError) as invalid:
                    self.request(server, '/api/import', {'session_id': sid, 'revision':state['revision'], 'order':manifest})
                with invalid.exception as refused:
                    self.assertIn('旧清单槽位无效', json.loads(refused.read())['error'])

    def test_modern_desktop_persists_a_legacy_color_repair_one_slot_at_a_time(self):
        from local_app_v31 import LocalServer as LegacyServer
        from pipeline_v32 import Pipeline as RetainedPipeline
        from session_v32 import Sessions as RetainedSessions

        report = self.base / 'legacy-light-blue.tsv'
        report.write_text('seller-sku\tasin1\nS100-Light Blue-S\tSYNTH00001\nS100-Blue-S\tSYNTH00002\n', encoding='utf8')
        root = self.base / 'legacy-layout' / 'S100'
        root.mkdir(parents=True)
        for name in ['Photo-1.png', 'Photo-2.png', 'Photo-3.png', 'Photo-4.png', 'Photo-5.png']:
            (root / name).write_bytes(self.bytes)
        placements = [('Light Blue', 1), ('LightBlue', 1), ('Light Blue', 2), ('LightBlue', 2), ('Blue', 1)]
        with self.service(LegacyServer) as legacy:
            legacy.reports.apply(legacy.reports.preview(report)['preview_id'])
            draft = legacy.sessions.open_root(root)
            sid = draft['session_id']
            old = [{**row, 'color': color, 'position': position}
                   for row, (color, position) in zip(draft['files'], placements)]
            self.request(legacy, '/api/save', {'session_id':sid,'revision':draft['revision'],'layout':old})

        with self.service() as modern:
            session = '/api/session/' + sid

            def layout(*positions):
                return [{**row, 'position': position} for row, position in zip(old, positions)]

            def save(state, rows, **options):
                return json.loads(self.request(modern, '/api/save', {'session_id':sid,'revision':state['revision'],
                                                                   'layout':rows,**options}))

            def refused(request):
                with self.assertRaises(HTTPError) as rejected:
                    request()
                with rejected.exception as failure:
                    self.assertIn('同色同位置', json.loads(failure.read())['error'])

            loaded = json.loads(self.request(modern, session))
            self.assertIn('2 处重复槽位', loaded['color_layout_warning'])
            original_draft = modern.sessions.file(sid).read_bytes()
            refused(lambda: save(loaded, layout(1, 3, 2, 2, 1), scope={'mode':'colors','colors':['Light Blue']}))
            refused(lambda: save(loaded, layout(1, 2, 2, 4, 1)))  # Replace an unresolved member.
            refused(lambda: save(loaded, layout(1, 2, 3, 3, 1)))  # Move a whole duplicate group.
            self.assertEqual(modern.sessions.file(sid).read_bytes(), original_draft)

            scope = {'mode':'colors','colors':['Blue']}
            retained = RetainedPipeline(RetainedSessions(modern.sessions.workspace))
            frozen = retained.prepare(sid, 'organize', scope=scope)
            refused(lambda: self.request(modern, '/api/run', {'preview_id':frozen['preview_id']}))
            first = save(loaded, layout(1, 3, 2, 2, 1))
            self.assertIn('1 处重复槽位', first['color_layout_warning'])
            self.assertNotIn('color_layout_warning', json.loads(modern.sessions.file(sid).read_bytes()))
            reloaded = json.loads(self.request(modern, session))
            self.assertEqual(reloaded['files'], first['files'])
            self.assertEqual([(row['color'], row['position']) for row in reloaded['files']],
                             [('Light Blue',1),('LightBlue',3),('Light Blue',2),('LightBlue',2),('Blue',1)])
            refused(lambda: save(reloaded, layout(1, 1, 2, 4, 1)))  # A removed group cannot be restored.
            refused(lambda: self.request(modern, '/api/preview', {'session_id':sid,'revision':reloaded['revision'],
                                                                'action':'organize','scope':scope}))
            slot_plan = json.loads(self.request(modern, '/api/slot-preview', {'session_id':sid,
                'revision':reloaded['revision'],'action':'package','colors':['Blue'],'slots':['MAIN'],
                'output_root':str(self.output)}))
            self.assertEqual([row['target'] for row in slot_plan['entries']], ['SYNTH00002.MAIN.png'])

            second = save(reloaded, layout(1, 3, 2, 4, 1))
            self.assertNotIn('color_layout_warning', second)
            self.assertEqual([(row['color'], row['position']) for row in second['files']],
                             [('Light Blue',1),('Light Blue',3),('Light Blue',2),('Light Blue',4),('Blue',1)])
            plan = json.loads(self.request(modern, '/api/preview', {'session_id':sid,'revision':second['revision'],
                                                                  'action':'organize'}))
            self.assertEqual(len(plan['summary']), 5)
            self.assertEqual({path.name:path.read_bytes() for path in root.iterdir()},
                             {f'Photo-{index}.png':self.bytes for index in range(1,6)})

    def test_v1_manifest_ignores_only_extensions_the_offline_page_could_not_list(self):
        from image_zip import sha256

        ignored = [self.root / 'Red edit.psd', self.root / 'Red source.jfif']
        ignored[0].write_bytes(b'synthetic Photoshop working copy')
        Image.new('RGB', (9, 7), 'green').save(ignored[1], format='JPEG')
        state = self.sessions.open_root(self.root)
        sid = state['session_id']
        files = [{'path': self.original.name, 'size': len(self.bytes), 'sha256': sha256(self.original)}]
        manifest = {'format': 'glassbox-image-order', 'format_version': 1, 'tool_version': '1.0.0',
                    'kind': 'confirmed', 'folder_name': self.root.name, 'product': 'S100', 'files': files,
                    'unassigned': [], 'groups': [{'id': 'red', 'label': 'Red', 'order': [self.original.name],
                        'excluded': [], 'confirmed': True, 'confirmed_at': '2026-11-24T01:02:03Z'}]}
        baseline = {path: path.read_bytes() for path in (self.original, *ignored)}
        with self.service() as server:
            restored = json.loads(self.request(server, '/api/import', {'session_id': sid,
                                'revision': state['revision'], 'order': manifest}))
        after = {Path(row['source_path']): row for row in restored['files']}
        self.assertEqual(after[self.original]['position'], 1)
        before = {Path(row['source_path']): row for row in state['files']}
        self.assertEqual([after[path] for path in ignored], [before[path] for path in ignored])

        order, mapping = self.base / 'v1-order.json', self.base / 'v1-mapping.json'
        order.write_text(json.dumps(manifest), encoding='utf8')
        mapping.write_text(json.dumps({'Red': ['SYNTH00001']}), encoding='utf8')
        command = [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow.py'), 'package',
                   '--workspace', str(self.sessions.workspace), '--root', str(self.root),
                   '--order', str(order), '--mapping', str(mapping)]
        result = subprocess.run(command, capture_output=True, encoding='utf8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        published = json.loads(result.stdout)
        with ZipFile(Path(published['zip_output']) / published['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), self.bytes)
        self.assertEqual({path: path.read_bytes() for path in baseline}, baseline)

        known = self.root / 'new.gif'
        Image.new('RGB', (9, 7), 'blue').save(known)
        refused = subprocess.run(command, capture_output=True, encoding='utf8', timeout=15)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn(known.name, json.loads(refused.stdout)['error'])
        current = self.sessions.open_root(self.root)
        with self.service() as server:
            with self.assertRaises(HTTPError) as rejected:
                self.request(server, '/api/import', {'session_id': current['session_id'],
                                                      'revision': current['revision'], 'order': manifest})
            with rejected.exception as response:
                self.assertIn('旧清单图片数量不一致', json.loads(response.read())['error'])

    def test_retained_save_resolves_the_original_sku_and_refuses_ambiguous_case(self):
        from local_app_v3 import LocalServer as ServerV3
        from local_app_v31 import LocalServer as ServerV31

        report = self.base / 'ambiguous-case.tsv'
        report.write_text('seller-sku\tasin1\nME123-Red-S\tSYNTH00001\nme123-Red-S\tSYNTH00002\n'
                          'ME124-Red-S\tSYNTH00003\n', encoding='utf8')
        for server_type in (ServerV3, ServerV31):
            with self.subTest(version=server_type.__module__), self.service(server_type) as server:
                catalog = Reports(server.sessions)
                catalog.apply(catalog.preview(report)['preview_id'])
                root = self.base / server_type.__module__ / 'ME123'
                root.mkdir(parents=True)
                (root / 'Red-1.png').write_bytes(self.bytes)
                state = server.sessions.open_root(root)
                sid = state['session_id']
                draft = server.sessions.file(sid)
                before = draft.read_bytes()
                payload = {'session_id': sid, 'revision': state['revision'], 'layout': state['files']}
                with self.assertRaises(HTTPError) as ambiguous:
                    self.request(server, '/api/save', {**payload, 'product': 'Me123'})
                with ambiguous.exception as refused:
                    self.assertEqual(refused.code, 400)
                    self.assertIn('找不到唯一款号/SKU', json.loads(refused.read())['error'])
                self.assertEqual(draft.read_bytes(), before)

                exact = json.loads(self.request(server, '/api/save', {**payload, 'product': 'me123'}))
                self.assertEqual(exact['product'], 'me123')
                unique = json.loads(self.request(server, '/api/save', {**payload, 'revision': exact['revision'],
                                          'product': 'mE124-red-s'}))
                self.assertEqual(unique['product'], 'ME124')
                self.assertEqual(server.sessions.load(sid)['product'], 'ME124')
                options = {'output_root': self.output} if server_type is ServerV31 else {}
                plan = server.pipeline.prepare(sid, 'package', **options)
                task = server.pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(task['status'], 'packaged', task)
                with ZipFile(task['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['SYNTH00003.MAIN.png'])
                    self.assertEqual(archive.read('SYNTH00003.MAIN.png'), self.bytes)

    def test_retained_services_serve_the_displayed_zip_after_another_review(self):
        from local_app_v31 import LocalServer as ServerV31
        from local_app_v32 import LocalServer as ServerV32
        from local_app_v33 import LocalServer as ServerV33

        for server_type in (ServerV31, ServerV32, ServerV33):
            with self.subTest(version=server_type.__module__), self.service(server_type) as server:
                root = self.base / server_type.__module__ / 'S100'
                root.mkdir(parents=True)
                (root / 'Red-1.png').write_bytes(self.bytes)
                sid = server.sessions.open_root(root)['session_id']
                pipeline = server.pipeline
                if server_type is ServerV33:
                    plan = pipeline.exports.prepare(sid, 'images', colors=['Red'], slots=['MAIN'], output_root=self.output)
                else:
                    plan = pipeline.prepare(sid, 'images', output_root=self.output)
                images = pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(images['status'], 'images-ready', images)
                job = images['task_id']

                review = pipeline.preview_output(job)
                first = pipeline.pack_output(review['preview_id'], background=False)
                self.assertEqual(first['status'], 'packaged', first)
                download = f'/api/download/{job}/0'
                first_url = download + '?' + urlencode({'version': Path(first['zip_output']).name})
                first_bytes = self.request(server, first_url)
                self.assertEqual(first_bytes, Path(first['zip_files'][0]).read_bytes())

                files = Path(images['images_dir'])
                shutil.copyfile(files / 'SYNTH00001.MAIN.png', files / 'SYNTH00001.PT01.png')
                review = json.loads(self.request(server, '/api/output/preview', {'job_id': job}))
                second = pipeline.pack_output(review['preview_id'], background=False)
                self.assertEqual(second['status'], 'packaged', second)
                self.assertNotEqual(first['zip_output'], second['zip_output'])
                second_url = download + '?' + urlencode({'version': Path(second['zip_output']).name})
                second_bytes = self.request(server, second_url)
                self.assertEqual(second_bytes, Path(second['zip_files'][0]).read_bytes())
                self.assertNotEqual(first_bytes, second_bytes)
                self.assertEqual(self.request(server, first_url), first_bytes)
                self.assertEqual(self.request(server, download), second_bytes)
                with ZipFile(io.BytesIO(first_bytes)) as zipped:
                    self.assertEqual(zipped.namelist(), ['SYNTH00001.MAIN.png'])
                with ZipFile(io.BytesIO(second_bytes)) as zipped:
                    self.assertEqual(zipped.namelist(), ['SYNTH00001.MAIN.png', 'SYNTH00001.PT01.png'])

                if server_type is ServerV31:
                    receipt = pipeline.task_path(job) / ('pack-' + first['pack_preview_id'] + '.json')
                    saved = json.loads(receipt.read_bytes())
                    saved.pop('packages')
                    receipt.write_text(json.dumps(saved), encoding='utf8')
                    self.assertEqual(self.request(server, first_url), first_bytes)
                    for folder in (first['zip_output'], second['zip_output'], None):
                        data = {'job_id': job}
                        if folder:
                            data['version'] = Path(folder).name
                        expected_folder = folder or second['zip_output']
                        with patch('local_app_v31.os.startfile', create=True) as open_folder:
                            opened = json.loads(self.request(server, '/api/open-output', data))
                        self.assertEqual(opened['path'], expected_folder)
                        if os.name == 'nt':
                            open_folder.assert_called_once_with(expected_folder)
                    with self.assertRaises(HTTPError) as missing:
                        self.request(server, download + '?version=ZIP-000000000000')
                    self.assertEqual(missing.exception.code, 400)
                    missing.exception.close()

                old_path = pipeline.task_path(job) / 'S100_ASIN_01.zip'
                old_path.write_bytes(first_bytes)
                old_task = {'task_id': job, 'zip_files': [str(old_path)],
                            'packages': [{**first['packages'][0], 'name': 'images-001.zip'}]}
                with patch.object(pipeline, 'task', return_value=old_task):
                    self.assertEqual(self.request(server, download), first_bytes)
                if server_type is ServerV31:
                    old_task.pop('packages')
                    with patch.object(pipeline, 'task', return_value=old_task):
                        self.assertEqual(self.request(server, download + '?' + urlencode({'version': old_path.parent.name})),
                                         first_bytes)


if __name__ == '__main__':
    unittest.main()
