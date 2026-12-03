"""Synthetic retries use an older batch's original selection and source fingerprints."""
from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
sys.path.insert(0, str(Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()))

from catalog_v31 import Reports
from export_v33 import SlotExport
from image_zip import InputError, load_json
from pipeline_v33 import Pipeline as BasePipeline
from pipeline_v34 import Pipeline
from rename_files import durable_json
from scope_v32 import signature
from session_v34 import Sessions


PURPLE = 'Greypurple'
ALIAS = 'GreyPurple'
PURPLE_ASIN = 'SYNTH00001'
BLUE_ASIN = 'SYNTH00002'


class PreviousSessions(Sessions):
    """Old tasks retained stored color labels when reopened."""
    version = '3.4.0'

    def _mixed_color_names(self, state):
        return {}


class PreviousPipeline(BasePipeline):
    version = '3.4.0'
    supported_versions = BasePipeline.supported_versions | {version}
    slot_export_type = SlotExport


class RetryCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-retry-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
        self.input = base / 'ME42 photos'
        self.output = base / 'out'
        self.input.mkdir()
        self.output.mkdir()
        self.workspace = base / 'workspace'
        self.previous_sessions = PreviousSessions(self.workspace)
        self.previous_pipeline = PreviousPipeline(self.previous_sessions)
        report = base / 'synthetic.tsv'
        report.write_text(
            'seller-sku\tasin1\n'
            f'ME42-{PURPLE}-M\t{PURPLE_ASIN}\n'
            f'ME42-Blue-M\t{BLUE_ASIN}\n',
            encoding='utf-8',
        )
        reports = Reports(self.previous_sessions)
        reports.apply(reports.preview(report)['preview_id'])
        for name, value in ((f'{PURPLE} (1).png', 11), (f'{PURPLE} (2).png', 22),
                            (f'{PURPLE} (3).png', 33), ('Blue (1).png', 77)):
            Image.new('RGB', (2, 2), (value, 45, 90)).save(self.input / name)

    def fail_previous_batch(self, *, slot_only=False):
        state = self.previous_sessions.open_root(self.input)
        purple = sorted((row for row in state['files'] if row['color'] == PURPLE),
                        key=lambda row: row['position'])
        purple[1]['position'] = 3
        purple[2]['position'] = None
        if slot_only:
            for row in purple:
                row['color'] = ALIAS
        else:
            purple[2]['color'] = ALIAS
        durable_json(self.previous_sessions.file(state['session_id']), state)
        sid = state['session_id']
        if slot_only:
            plan = self.previous_pipeline.exports.prepare(
                sid, 'package', colors=[ALIAS], slots=['MAIN', 'PT02'], output_root=self.output)
            plan.pop('zip_writer')
            durable_json(self.previous_pipeline.previews / (plan['preview_id'] + '.json'), plan)
            failure_target = 'image_zip.write_archives'
        else:
            plan = self.previous_pipeline.prepare(sid, 'package', output_root=self.output)
            failure_target = 'archive_stage.ArchiveStage.build'
        with patch(failure_target, side_effect=OSError('synthetic output failure')):
            task = self.previous_pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed', task.get('error'))
        self.assertEqual(task['version'], '3.4.0')
        if slot_only:
            # A spelling edit outside the selected slots triggers the lazy 3.4.1 migration.
            purple[2]['color'] = PURPLE
            durable_json(self.previous_sessions.file(sid), state)
        return state, plan, task

    def accept_retry(self, pipeline, task, expected):
        retried = pipeline.retry_package(task['task_id'], background=False)
        self.assertEqual(retried['status'], 'packaged', retried.get('error'))
        actual = {}
        for path in retried['zip_files']:
            with ZipFile(path) as archive:
                for member in archive.namelist():
                    self.assertNotIn(member, actual)
                    actual[member] = sha256(archive.read(member)).hexdigest()
        self.assertEqual(actual, expected)

    def output_expected(self, state, *, slot_only):
        names = {1: 'MAIN', 3: 'PT02'}
        return {
            f'{BLUE_ASIN if row["color"] == "Blue" else PURPLE_ASIN}.{names[row["position"]]}.png': row['sha256']
            for row in state['files'] if row['position'] in names and (not slot_only or row['color'] != 'Blue')
        }

    def current_pipeline(self):
        return Pipeline(Sessions(self.workspace))

    def changed_snapshot(self, pipeline, sid, field, value):
        state = pipeline.sessions.load(sid)
        row = next(row for row in state['files'] if row['position'] == 3)
        row[field] = value
        durable_json(pipeline.sessions.file(sid), state)

    def test_321_ordinary_retry_remains_visible_after_only_cosmetic_color_migration(self):
        import json
        import subprocess
        from http.client import HTTPConnection
        from threading import Thread
        from local_app_v34 import LocalServer
        from pipeline_v32 import Pipeline as RetainedPipeline
        from session_v32 import Sessions as RetainedSessions

        previous = RetainedSessions(self.workspace)
        state = previous.open_root(self.input)
        purple = sorted((row for row in state['files'] if row['color'] == PURPLE), key=lambda row: row['position'])
        purple[1]['position'] = 3
        purple[2].update(color=ALIAS, position=None)
        sid = state['session_id']
        state = previous.update(sid, {'revision': state['revision'], 'layout': state['files']})
        engine = RetainedPipeline(previous)
        plan = engine.prepare(sid, 'package', output_root=self.output)
        with patch('archive_stage.ArchiveStage.build', side_effect=OSError('synthetic ZIP failure')):
            task = engine.start(plan['preview_id'], background=False)
        self.assertEqual((task['status'], task['version']), ('package-failed', '3.2.1'))
        self.assertIn(ALIAS, {row['color'] for row in task['export_snapshot']['files']})
        job = engine.task_path(task['task_id'])
        saved = job / 'plan-v3.json'
        frozen = saved.read_bytes()

        def retry(expected_exit):
            scripts = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(scripts / 'workflow_v34.py'),
                 'retry', '--workspace', str(self.workspace), '--task', task['task_id']],
                capture_output=True, encoding='utf8', text=True, timeout=20,
            )
            self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
            return json.loads(result.stdout)

        with LocalServer(self.workspace, runtime_directory=self.workspace.parent / 'retry-runtime') as server:
            worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            worker.start()
            try:
                connection = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                try:
                    connection.request('GET', '/api/session/' + sid, headers={'X-Glassbox-Token': server.token})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    shown = json.loads(response.read())
                finally:
                    connection.close()
            finally:
                server.shutdown()
                worker.join(timeout=5)
        self.assertEqual(shown['retry_job'], task['task_id'])
        self.assertNotIn(ALIAS, {row['color'] for row in shown['files']})

        pipeline = self.current_pipeline()
        draft = pipeline.sessions.file(sid)
        reopened = draft.read_bytes()
        self.changed_snapshot(pipeline, sid, 'position', 4)
        self.assertIsNone(pipeline.session_batch_links(sid)['retry_job'])
        self.assertIn('重新预览', retry(2)['error'])
        self.assertFalse(list(self.output.rglob('*.zip')))
        draft.write_bytes(reopened)

        mapping = Path(plan['catalog_file'])
        original_mapping = mapping.read_bytes()
        mapping.write_bytes(original_mapping + b'\n')
        self.assertIn('映射数据发生变化', retry(2)['error'])
        self.assertFalse(list(self.output.rglob('*.zip')))
        mapping.write_bytes(original_mapping)

        complete = retry(0)
        self.assertEqual(complete['status'], 'packaged', complete.get('error'))
        actual = {}
        for path in complete['zip_files']:
            with ZipFile(path) as archive:
                actual.update({name: sha256(archive.read(name)).hexdigest() for name in archive.namelist()})
        self.assertEqual(actual, self.output_expected(state, slot_only=False))
        self.assertEqual(saved.read_bytes(), frozen)
        self.assertEqual(pipeline.sessions.load(sid)['files'], shown['files'])

    def test_whole_batch_retry_recovers_after_341_reopened_draft(self):
        original, plan, task = self.fail_previous_batch()
        original_plan = (self.previous_pipeline.task_path(task['task_id']) / 'plan-v3.json').read_bytes()
        report = self.previous_pipeline.task_path(task['task_id']) / 'input-order-v3.json'
        old_confirmation = report.read_bytes()
        reopened = self.current_pipeline().sessions.load(original['session_id'])
        self.assertNotEqual(signature(reopened, plan['scope']), task['export_signature'])
        self.assertEqual({r['color'] for r in reopened['files']}, {PURPLE, 'Blue'})
        reopened['tool_version'] = '3.4.1'
        reopened['scope'] = {'mode': 'colors', 'colors': ['Blue']}
        durable_json(self.previous_sessions.file(reopened['session_id']), reopened)
        pipeline = self.current_pipeline()
        self.accept_retry(pipeline, task, self.output_expected(original, slot_only=False))
        after = pipeline.sessions.load(reopened['session_id'])
        self.assertEqual(after['files'], reopened['files'])
        self.assertEqual(after['scope'], reopened['scope'])
        self.assertEqual((pipeline.task_path(task['task_id']) / 'plan-v3.json').read_bytes(), original_plan)
        self.assertEqual(report.read_bytes(), old_confirmation)

    def test_whole_batch_can_use_recorded_order_if_first_journal_write_failed(self):
        original, _, task = self.fail_previous_batch()
        del task['export_snapshot']
        pipeline = self.current_pipeline()
        durable_json(pipeline.task_path(task['task_id']) / 'task.json', task)
        self.accept_retry(pipeline, task, self.output_expected(original, slot_only=False))

    def test_whole_batch_interrupted_before_output_signature_can_retry(self):
        original, _, task = self.fail_previous_batch()
        del task['export_snapshot'], task['export_signature']
        task.update(status='organized', stage='organized', worker_pid=0)
        pipeline = self.current_pipeline()
        durable_json(pipeline.task_path(task['task_id']) / 'task.json', task)
        self.accept_retry(pipeline, task, self.output_expected(original, slot_only=False))

    def test_slot_retry_keeps_original_scope_slots_and_manifest_bytes(self):
        original, plan, task = self.fail_previous_batch(slot_only=True)
        pipeline = self.current_pipeline()
        job = pipeline.task_path(task['task_id'])
        manifest = job / 'input-order-v5.json'
        old_confirmation = manifest.read_bytes()
        before = pipeline.sessions.load(original['session_id'])
        self.assertNotEqual(pipeline.exports.signature(before, plan['colors'], plan['slots']), plan['signature'])
        (pipeline.previews / (plan['preview_id'] + '.json')).unlink()
        self.accept_retry(pipeline, task, self.output_expected(original, slot_only=True))
        self.assertEqual(pipeline.sessions.load(original['session_id'])['files'], before['files'])
        self.assertEqual(manifest.read_bytes(), old_confirmation)
        self.assertEqual(load_json(job / 'plan-v33.json'), plan)

    def test_whole_batch_retry_rejects_changed_position(self):
        original, _, task = self.fail_previous_batch()
        pipeline = self.current_pipeline()
        self.changed_snapshot(pipeline, original['session_id'], 'position', 4)
        with self.assertRaisesRegex(InputError, '重新预览'):
            pipeline.retry_package(task['task_id'], background=False)
        self.assertFalse(list(self.output.rglob('*.zip')))

    def test_slot_retry_rejects_old_color_with_new_punctuation(self):
        original, _, task = self.fail_previous_batch(slot_only=True)
        pipeline = self.current_pipeline()
        self.changed_snapshot(pipeline, original['session_id'], 'color', 'Grey-purple')
        with self.assertRaises(InputError):
            pipeline.retry_package(task['task_id'], background=False)
        self.assertFalse(list(self.output.rglob('*.zip')))

    def test_whole_batch_retry_rejects_changed_mapping_bytes(self):
        _, plan, task = self.fail_previous_batch()
        catalog = Path(plan['catalog_file'])
        catalog.write_bytes(catalog.read_bytes() + b'\n')
        pipeline = self.current_pipeline()
        failed = pipeline.retry_package(task['task_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        self.assertIn('映射数据发生变化', failed['error'])
        self.assertFalse(list(self.output.rglob('*.zip')))

    def test_slot_retry_rejects_changed_source_bytes(self):
        original, _, task = self.fail_previous_batch(slot_only=True)
        row = next(row for row in original['files'] if row['position'] == 3)
        Image.new('RGB', (2, 2), (235, 45, 90)).save(row['source_path'])
        pipeline = self.current_pipeline()
        with self.assertRaises(InputError):
            pipeline.retry_package(task['task_id'], background=False)
        self.assertFalse(list(self.output.rglob('*.zip')))


if __name__ == '__main__':
    unittest.main()
