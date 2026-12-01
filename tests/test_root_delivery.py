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

    def test_retained_services_serve_the_displayed_zip_after_another_review(self):
        from local_app_v32 import LocalServer as ServerV32
        from local_app_v33 import LocalServer as ServerV33

        for server_type in (ServerV32, ServerV33):
            with self.subTest(version=server_type.__module__), self.service(server_type) as server:
                root = self.base / server_type.__module__ / 'S100'
                root.mkdir(parents=True)
                (root / 'Red-1.png').write_bytes(self.bytes)
                sid = server.sessions.open_root(root)['session_id']
                pipeline = server.pipeline
                if server_type is ServerV32:
                    plan = pipeline.prepare(sid, 'images', output_root=self.output)
                else:
                    plan = pipeline.exports.prepare(sid, 'images', colors=['Red'], slots=['MAIN'], output_root=self.output)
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

                old_path = pipeline.task_path(job) / 'S100_ASIN_01.zip'
                old_path.write_bytes(first_bytes)
                old_task = {'task_id': job, 'zip_files': [str(old_path)],
                            'packages': [{**first['packages'][0], 'name': 'images-001.zip'}]}
                with patch.object(pipeline, 'task', return_value=old_task):
                    self.assertEqual(self.request(server, download), first_bytes)


if __name__ == '__main__':
    unittest.main()
