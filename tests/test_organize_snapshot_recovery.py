"""CLI snapshot guards and restart recovery at a zero-rename draft commit."""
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

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from image_zip import InputError, load_json
from pipeline_v3 import Pipeline as LegacyV30
from pipeline_v31 import Pipeline as LegacyV31
from pipeline_v34 import Pipeline
from rename_files import durable_json
from session_v34 import Sessions


STOP_AT_DRAFT = r"""
import importlib
import os
import sys
from unittest.mock import patch

scripts, workspace, module, token, boundary = sys.argv[1:]
sys.path.insert(0, scripts)
from image_zip import load_json
import pipeline_v3
from session_v34 import Sessions

sessions = Sessions(workspace)
pipeline = importlib.import_module(module).Pipeline(sessions)
job_id = pipeline.preview(token)['job_id']
record = pipeline.task_path(job_id) / 'organize-record.json'
save, persist = pipeline_v3.durable_json, sessions.persist

def before_or_after_commit(state):
    if state.get('last_job') != job_id:
        return persist(state)
    assert load_json(record)['status'] == ('prepared' if boundary == 'old' else 'moving')
    if boundary != 'before':
        persist(state)
    os._exit(73)

def write_old(path, value):
    if boundary == 'old' and path == record and value['status'] == 'moving':
        assert value['entries'] == []
        return
    return save(path, value)

with (patch.object(sessions, 'persist', side_effect=before_or_after_commit),
      patch.object(pipeline_v3, 'durable_json', side_effect=write_old)):
    pipeline.start(token, background=False)
raise AssertionError('worker did not reach the draft commit')
"""


STOP_BEFORE_LEGACY_SIGNATURE = r"""
import os
import sys
from unittest.mock import patch

scripts, workspace, token = sys.argv[1:]
sys.path.insert(0, scripts)
import pipeline_v31
from session_v31 import Sessions

save = pipeline_v31.durable_json
def stop_before_signature(path, value):
    if path.name == 'task.json' and value.get('stage') == 'packaging' and value.get('export_signature'):
        os._exit(73)
    return save(path, value)

with patch.object(pipeline_v31, 'durable_json', stop_before_signature):
    pipeline_v31.Pipeline(Sessions(workspace)).start(token, background=False)
raise AssertionError('output worker did not reach the first packaging receipt')
"""

STOP_BEFORE_SCOPED_SIGNATURE = r"""
import os
import sys
from unittest.mock import patch

scripts, workspace, token = sys.argv[1:]
sys.path.insert(0, scripts)
import pipeline_v32
from pipeline_v34 import Pipeline
from session_v34 import Sessions

save = pipeline_v32.durable_json
def stop_before_signature(path, value):
    if path.name == 'task.json' and value.get('stage') == 'packaging' and value.get('export_signature'):
        os._exit(73)
    return save(path, value)

with patch.object(pipeline_v32, 'durable_json', stop_before_signature):
    Pipeline(Sessions(workspace)).start(token, background=False)
raise AssertionError('output worker did not reach the first scoped packaging receipt')
"""

STOP_AT_LEGACY_RENAME = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token, original = sys.argv[1:]
sys.path.insert(0, scripts)
import pipeline_v3
from session_v3 import Sessions

move_picture = pipeline_v3.move_picture_verified
def stop_after_staging(path, target, entry):
    result = move_picture(path, target, entry)
    if path == Path(original) and Path(target).suffix == '.tmp':
        os._exit(73)
    return result

with patch.object(pipeline_v3, 'move_picture_verified', stop_after_staging):
    pipeline_v3.Pipeline(Sessions(workspace)).start(token, background=False)
raise AssertionError('legacy worker did not stage the original')
"""

STOP_WHILE_NAMING_LEGACY_ZIPS = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token = sys.argv[1:]
sys.path.insert(0, scripts)
from pipeline_v3 import Pipeline
from session_v34 import Sessions

rename = Path.rename
def stop_before_second_final_name(path, target):
    if path.name == 'images-002.zip' and Path(target).name.endswith('_ASIN_02.zip'):
        os._exit(73)
    return rename(path, target)

with patch.object(Path, 'rename', stop_before_second_final_name):
    Pipeline(Sessions(workspace)).start(token, background=False)
raise AssertionError('output worker did not reach the second package name')
"""

STOP_BEFORE_REPLACING_LEGACY_REPORT = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token = sys.argv[1:]
sys.path.insert(0, scripts)
from pipeline_v3 import Pipeline
from session_v34 import Sessions

replace = Path.replace
def stop_before_new_report(path, target):
    if path.name == 'package-report-pending.json' and Path(target).name == 'report.json':
        os._exit(73)
    return replace(path, target)

with patch.object(Path, 'replace', stop_before_new_report):
    Pipeline(Sessions(workspace)).start(token, background=False)
raise AssertionError('output worker did not reach the renamed package receipt')
"""


class OrganizeSnapshotRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='image-orderer-organize-snapshot-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.photos, self.output, self.workspace = [self.base / name for name in ('ME42 photos', 'output', 'workspace')]
        self.photos.mkdir()
        self.output.mkdir()
        self.photo = self.photos / 'Red-1.png'
        Image.new('RGB', (8, 6), 'red').save(self.photo)
        self.content = self.photo.read_bytes()
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf8')
        self.sessions = Sessions(self.workspace)
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        self.sid = self.sessions.open_root(self.photos)['session_id']
        self.pipeline = Pipeline(self.sessions)

    def command(self, script, *args, expect=0):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *map(str, args),
             '--workspace', str(self.workspace)],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_folder_resume_prefers_the_older_draft_that_owns_interrupted_originals(self):
        from drops_v34 import Drops
        other = self.sessions.open_root(self.photos)
        drops = Drops(self.sessions, pending_job=self.pipeline.pending_job)
        latest = drops.preview([str(self.photos)])
        self.assertEqual(latest['recent']['session_id'], other['session_id'])
        old = self.sessions.load(self.sid)
        plan = self.pipeline.prepare(self.sid, 'organize', operation='rename-only',
                                     targets=[{'id': old['files'][0]['id'], 'name': 'corrected.png'}])
        worker = """
import os, sys
sys.path.insert(0, sys.argv[1])
import pipeline_v3
from workflow_v34 import main
move = pipeline_v3.move_picture_verified
def stop_after_staging(source, target, entry):
    move(source, target, entry)
    os._exit(73)
pipeline_v3.move_picture_verified = stop_after_staging
sys.argv = ['workflow', 'run', '--workspace', sys.argv[2], '--preview-id', sys.argv[3]]
main()
"""
        run = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), str(self.workspace),
                              plan['preview_id']], capture_output=True, timeout=25)
        self.assertEqual(run.returncode, 73, run.stderr)
        other_draft = self.sessions.file(other['session_id'])
        saved = other_draft.read_bytes()
        self.assertFalse(self.photo.exists())
        with self.assertRaisesRegex(InputError, '重新拖入'):
            drops.apply(latest['preview_id'], 'resume')
        preview = drops.preview([str(self.photos)])
        self.assertEqual(preview['recent']['session_id'], self.sid)
        resumed = drops.apply(preview['preview_id'], 'resume')
        self.assertEqual((resumed['session']['session_id'], resumed['added_count']), (self.sid, 0))
        self.assertEqual(other_draft.read_bytes(), saved)
        self.command('workflow_v34.py', 'undo', '--task', plan['job_id'])
        self.assertEqual(self.photo.read_bytes(), self.content)

    def test_ordinary_previews_preserve_a_later_slot_delivery_and_still_check_layout(self):
        from pipeline_v32 import Pipeline as V32
        for engine in (LegacyV30, LegacyV31, V32, Pipeline):
            with self.subTest(engine=engine.__module__):
                pipeline = engine(self.sessions)
                plan = pipeline.prepare(self.sid, 'organize')
                slot = self.command('workflow_v34.py', 'slot-run', '--session', self.sid, '--action', 'images',
                                    '--output-root', self.output)
                done = pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(done['status'], 'organized', done)
                state = self.sessions.load(self.sid)
                self.assertEqual(state['last_output_job'], slot['task_id'])
                self.assertEqual(state['last_job'], done['task_id'])
                self.assertEqual((Path(slot['images_dir']) / 'SYNTH00001.MAIN.png').read_bytes(), self.content)
        stale = self.command('workflow_v34.py', 'preview', '--session', self.sid, '--only-organize')
        self.sessions.update(self.sid, {'revision': state['revision'], 'layout': state['files'], 'drag_behavior': 'swap'})
        failed = self.command('workflow_v34.py', 'run', '--preview-id', stale['preview_id'], expect=2)
        self.assertIn('重新预览', failed['error'])
        self.assertEqual(self.sessions.load(self.sid)['last_output_job'], slot['task_id'])

    def stop_at_draft(self, runner, plan, boundary):
        child = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_AT_DRAFT, str(SCRIPTS), str(self.workspace),
             type(runner).__module__, plan['preview_id'], boundary],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)

    def test_pre_rename_snapshot_is_not_an_executable_confirmation(self):
        state = self.sessions.load(self.sid)
        plan = self.pipeline.prepare(self.sid, 'organize', operation='rename-only',
                                     targets=[{'id': state['files'][0]['id'], 'name': 'Red-approved.png'}])
        crash_before_moves = '''
import os, sys
sys.path.insert(0, sys.argv[1])
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from unittest.mock import patch
with patch.object(Pipeline, '_execute', side_effect=lambda *args: os._exit(73)):
    Pipeline(Sessions(sys.argv[2])).start(sys.argv[3], background=False)
'''
        worker = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', crash_before_moves,
                                 str(SCRIPTS), str(self.workspace), plan['preview_id']],
                                capture_output=True, encoding='utf8', timeout=30)
        self.assertEqual(worker.returncode, 73, worker.stdout + worker.stderr)
        job = self.pipeline.task_path(plan['job_id'])
        self.assertEqual(self.pipeline.task(plan['job_id'])['status'], 'organize-failed')
        self.assertFalse((job / 'organize-record.json').exists())
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        original = {path.name: path.read_bytes() for path in self.photos.iterdir()}
        saved = job / 'input-order-v3.json'
        snapshot = load_json(saved)
        copied = self.base / 'copied-before.json'
        durable_json(copied, snapshot)
        for order in (saved, copied):
            denied = self.command('workflow_v34.py', 'run', '--order', order, '--output-root', self.output, expect=2)
            self.assertIn('记录快照，不能执行', denied['error'])
        self.assertEqual(snapshot.pop('batch_snapshot'), plan['job_id'])

        # A historical copy has neither the marker nor any execution intent.
        self.assertNotIn('operation', snapshot)
        durable_json(saved, snapshot)
        durable_json(copied, snapshot)
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
            with self.subTest(entry=entry):
                denied = self.command(entry, 'run', '--order', copied, expect=2)
                self.assertIn('记录快照，不能执行', denied['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual({path.name: path.read_bytes() for path in self.photos.iterdir()}, original)
        self.assertFalse(list(self.output.iterdir()))

    def test_post_rename_snapshot_is_not_an_executable_confirmation(self):
        state = self.sessions.load(self.sid)
        first = self.pipeline.prepare(self.sid, 'organize', operation='rename-only',
                                      targets=[{'id': state['files'][0]['id'], 'name': 'Red-approved.png'}])
        completed = self.pipeline.start(first['preview_id'], background=False)
        self.assertEqual(completed['status'], 'organized')
        archive = Path(completed['order'])
        snapshot = load_json(archive)
        self.assertEqual(snapshot['batch_snapshot'], completed['task_id'])
        renamed = self.photos / 'Red-approved.png'
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        old_copy = self.base / 'old-confirmed.json'
        legacy = dict(snapshot)
        legacy.pop('batch_snapshot')
        self.assertNotIn('operation', legacy)
        self.assertNotIn('action', legacy)

        current_copy = self.base / 'current-record-copy.json'
        durable_json(current_copy, snapshot)
        for script in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v34.py'):
            with self.subTest(script=script):
                refused = self.command(script, 'run', '--order', current_copy, expect=2)
                self.assertIn('记录快照，不能执行', refused['error'])

        durable_json(archive, legacy)
        durable_json(old_copy, legacy)
        for path in (archive, old_copy):
            with self.subTest(path=path):
                refused = self.command('workflow_v34.py', 'run', '--order', path, '--output-root', self.output, expect=2)
                self.assertIn('记录快照，不能执行', refused['error'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual(renamed.read_bytes(), self.content)
        self.assertFalse(list(self.output.iterdir()))

        official = self.base / 'approved-rename.json'
        state = self.sessions.load(self.sid)
        approved = dict(self.sessions.export(state, confirmed=True), operation='rename-only', action='organize',
                        rename_targets=[{'id': state['files'][0]['id'], 'name': 'Red-second.png'}])
        durable_json(official, approved)
        result = self.command('workflow_v34.py', 'run', '--order', official)
        self.assertEqual(result['status'], 'organized')
        self.assertEqual(result['zip_files'], [])
        self.assertEqual((self.photos / 'Red-second.png').read_bytes(), self.content)

    def test_v32_confirmed_layout_updates_only_the_effective_color_scope(self):
        from session_v32 import Sessions as ScopedSessions

        report = self.base / 'two-colors.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\nME42-Blue-M\tSYNTH00002\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        sessions = ScopedSessions(self.workspace)
        command = 'workflow_v32.py'
        red_scope = {'mode': 'colors', 'colors': ['Red']}
        for version, override in ((3, ('--color', 'Red')), (4, ())):
            with self.subTest(version=version):
                root = self.base / f'v{version}' / 'ME42'
                root.mkdir(parents=True)
                red, blue = root / 'Red 20.png', root / 'Blue 20.png'
                Image.new('RGB', (8, 6), 'red').save(red)
                Image.new('RGB', (8, 6), 'blue').save(blue)
                sid = self.sessions.open_root(root)['session_id']
                draft = self.sessions.confirm_product(sid, 'ME42')
                approved = sessions.update(sid, {'revision': draft['revision'], 'layout': [
                    {**row, 'position': 3} if row['color'] == 'Red' else row for row in draft['files']
                ]}, save=False)
                approved['session_id'] = 'f' * 32  # The original confirmation's draft is gone.
                if version == 4:
                    approved['scope'] = red_scope
                order = sessions.export(approved, confirmed=True)
                self.assertEqual(order['format_version'], version)
                manifest = root.parent / 'approved.json'
                durable_json(manifest, order)

                live = sessions.update(sid, {'revision': draft['revision'], 'layout': [
                    {**row, 'position': 3} if row['color'] == 'Blue' else row for row in draft['files']
                ]})
                saved = sessions.file(sid).read_bytes()
                blue_before = next(row.copy() for row in live['files'] if row['color'] == 'Blue')
                source_blue = blue.read_bytes(), blue.stat().st_ino
                args = ('--order', manifest, '--session', sid, '--only-organize')
                if version == 4:
                    for invalid in (('--all-colors',), ('--color', 'Blue')):
                        denied = self.command(command, 'run', *args, *invalid, expect=2)
                        self.assertIn('原处理颜色', denied['error'])
                else:
                    cross_color = {**order, 'files': [
                        {**row, 'color': 'Red'} if row['color'] == 'Blue' else row for row in order['files']
                    ]}
                    crossing = root.parent / 'cross-color.json'
                    durable_json(crossing, cross_color)
                    denied = self.command(command, 'preview', '--order', crossing, '--session', sid,
                                          '--only-organize', *override, expect=2)
                    self.assertIn('未选颜色只读', denied['error'])
                self.assertEqual(sessions.file(sid).read_bytes(), saved)
                self.assertTrue(red.is_file())
                self.assertEqual((blue.read_bytes(), blue.stat().st_ino), source_blue)

                completed = self.command(command, 'run', *args, *override)
                self.assertEqual((completed['status'], completed['handled_colors']), ('organized', ['Red']))
                self.assertTrue((root / 'Red-3.png').is_file())
                latest = sessions.load(sid)
                self.assertEqual(next(row for row in latest['files'] if row['color'] == 'Blue'), blue_before)
                self.assertEqual((blue.read_bytes(), blue.stat().st_ino), source_blue)

                sessions.update(sid, {'revision': latest['revision'], 'layout': latest['files'], 'scope': red_scope})
                all_colors = self.command(command, 'run', '--session', sid, '--all-colors', '--only-organize')
                self.assertEqual(set(all_colors['handled_colors']), {'Red', 'Blue'})
                renamed_blue = root / 'Blue-3.png'
                self.assertEqual((renamed_blue.read_bytes(), renamed_blue.stat().st_ino), source_blue)

    def test_retained_retry_cannot_expand_modern_scope_before_the_first_signature(self):
        blue = self.photos / 'Blue-1.png'
        Image.new('RGB', (8, 6), 'blue').save(blue)
        report = self.base / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\nME42-Blue-M\tSYNTH00002\n', encoding='utf-8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        mapping = self.base / 'both-colors.json'
        durable_json(mapping, {'Red': ['SYNTH00001'], 'Blue': ['SYNTH00002']})
        draft = self.sessions.open_root(self.photos)
        plan = self.command('workflow_v34.py', 'preview', '--session', draft['session_id'], '--color', 'Red',
                            '--output-root', self.output, '--mapping', mapping)
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_BEFORE_SCOPED_SIGNATURE, str(SCRIPTS),
             str(self.workspace), plan['preview_id']],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, 73, process.stdout + process.stderr)
        job_id = plan['job_id']
        job = self.pipeline.task_path(job_id)
        journal = job / 'task.json'
        self.assertEqual(load_json(job / 'organize-record.json')['status'], 'applied')
        self.assertNotIn('export_signature', load_json(journal))
        before = journal.read_bytes()
        legacy_tasks = self.command('workflow.py', 'status')['recent_tasks']
        self.assertEqual(next(row for row in legacy_tasks if row['task_id'] == job_id), json.loads(before))
        self.assertEqual(journal.read_bytes(), before)
        for script in ('workflow.py', 'workflow_v31.py'):
            with self.subTest(old_script=script):
                denied = self.command(script, 'retry', '--task', job_id, expect=2)
                self.assertIn('当前图序CLI', denied['error'])
                self.assertEqual(journal.read_bytes(), before)
                self.assertFalse(any(job.rglob('*.zip')))

        self.assertEqual(self.pipeline.task(job_id)['status'], 'package-failed')
        recovered = self.command('workflow_v34.py', 'retry', '--task', job_id)
        self.assertEqual(recovered['status'], 'packaged', recovered)
        with ZipFile(recovered['zip_files'][0]) as result:
            self.assertEqual(result.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(result.read('SYNTH00001.MAIN.png'), self.content)

    def test_v30_cli_status_exposes_a_real_interrupted_rename_for_undo(self):
        original = self.photo.rename(self.photos / 'Red (1).png')
        state = self.sessions.open_root(self.photos)
        legacy = LegacyV30(self.sessions)
        plan = legacy.prepare(state['session_id'], 'organize')
        child = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_AT_LEGACY_RENAME, str(SCRIPTS), str(self.workspace),
             plan['preview_id'], str(original)],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        job_id = plan['job_id']
        job = legacy.task_path(job_id)
        journal = job / 'task.json'
        record = load_json(job / 'organize-record.json')
        self.assertEqual((load_json(journal)['status'], record['status']), ('running', 'moving'))
        staged = Path(record['entries'][0]['temporary'])
        self.assertFalse(original.exists())
        self.assertEqual(staged.read_bytes(), self.content)

        matches = self.command('workflow.py', 'status')['recent_tasks']
        interrupted = next(task for task in matches if task['task_id'] == job_id)
        self.assertEqual((interrupted['status'], interrupted['recovery_status']), ('organize-failed', 'needs-recovery'))
        self.assertEqual(load_json(journal), interrupted)
        self.assertEqual(self.command('workflow.py', 'undo', '--task', job_id)['status'], 'undone')
        self.assertEqual(original.read_bytes(), self.content)
        self.assertFalse(staged.exists())

    def test_v30_retry_after_a_display_change_still_uses_the_frozen_layout(self):
        legacy = LegacyV30(self.sessions)
        plan = legacy.prepare(self.sid, 'package')
        with patch('image_zip.build', side_effect=OSError('synthetic output interruption')):
            failed = legacy.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed')
        job_id = failed['task_id']
        state = self.sessions.load(self.sid)
        identity = self.photo.stat().st_ino
        moved_slot = self.sessions.update(self.sid, {'revision':state['revision'],
                                           'layout':[{**row, 'position':2} for row in state['files']]})
        self.assertIsNone(self.pipeline.session_batch_links(self.sid)['retry_job'])
        refused = self.command('workflow_v34.py', 'retry', '--task', job_id, expect=2)
        self.assertIn('图片位置、命名或映射已变化', refused['error'])

        displayed = self.sessions.update(self.sid, {'revision':moved_slot['revision'], 'layout':state['files'], 'display':'slots'})
        self.assertGreater(displayed['revision'], failed['revision_after'])
        self.assertEqual(self.pipeline.session_batch_links(self.sid)['retry_job'], job_id)
        finished = self.command('workflow_v34.py', 'retry', '--task', job_id)
        self.assertEqual(finished['status'], 'packaged', finished)
        self.assertEqual(finished['revision_after'], failed['revision_after'])
        with ZipFile(finished['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(archive.read('SYNTH00001.MAIN.png'), self.content)
        self.assertEqual(self.photo.stat().st_ino, identity)
        self.assertEqual(self.sessions.load(self.sid), displayed)

    def test_v30_completed_zip_with_mixed_names_is_discovered_without_original_inputs(self):
        legacy = LegacyV30(self.sessions)
        mapping = {'Red': [f'B{index:09d}' for index in range(1, 1002)]}
        mapping_path = self.base / 'frozen-map.json'
        durable_json(mapping_path, mapping)
        plan = legacy.prepare(self.sid, 'package', mapping_override=mapping, mapping_path=mapping_path)
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_WHILE_NAMING_LEGACY_ZIPS, str(SCRIPTS),
             str(self.workspace), plan['preview_id']],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, 73, process.stdout + process.stderr)
        job = legacy.task_path(plan['job_id'])
        folder, = (job / 'packages').glob('image-zip-*')
        first, second = folder / 'ME42_ASIN_01.zip', folder / 'images-002.zip'
        receipt = load_json(folder / 'report.json')
        self.assertEqual(receipt['status'], 'passed')
        self.assertEqual([item['name'] for item in receipt['packages']], ['images-001.zip', 'images-002.zip'])
        self.assertTrue(first.is_file() and second.is_file())
        self.photo.rename(self.base / 'moved-original.png')
        mapping_path.unlink()

        # Ambiguous physical names cannot be guessed even if the copied bytes match.
        extra = folder / 'ME42_ASIN_02.zip'
        extra.write_bytes(second.read_bytes())
        self.assertEqual(self.pipeline.task(plan['job_id'])['status'], 'package-failed')
        extra.unlink()
        with ZipFile(second) as archive:
            self.assertEqual(archive.namelist(), ['B000001001.MAIN.png'])
            self.assertEqual(archive.read('B000001001.MAIN.png'), self.content)
        result = self.command('workflow_v34.py', 'retry', '--task', plan['job_id'])
        self.assertEqual(result['status'], 'packaged', result)
        self.assertEqual(result['zip_files'], [str(first), str(second)])
        self.assertTrue(result['ordinary_output_recovered'])
        self.assertEqual(self.pipeline.task(plan['job_id']), result)
        self.assertEqual(load_json(folder / 'report.json'), receipt)

    def test_v30_keeps_the_passed_receipt_until_atomically_replacing_it(self):
        legacy = LegacyV30(self.sessions)
        plan = legacy.prepare(self.sid, 'package')
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', STOP_BEFORE_REPLACING_LEGACY_REPORT, str(SCRIPTS),
             str(self.workspace), plan['preview_id']],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, 73, process.stdout + process.stderr)
        job = legacy.task_path(plan['job_id'])
        folder, = (job / 'packages').glob('image-zip-*')
        archive = folder / 'ME42_ASIN_01.zip'
        self.assertTrue(archive.is_file())
        report = folder / 'report.json'
        original = report.read_bytes()
        self.assertEqual(load_json(report)['packages'][0]['name'], 'images-001.zip')
        self.assertEqual(load_json(job / 'package-report-pending.json')['packages'][0]['name'], archive.name)
        self.photo.rename(self.base / 'temporarily moved original.png')
        result = self.command('workflow_v34.py', 'retry', '--task', plan['job_id'])
        self.assertEqual((result['status'], result['zip_files']), ('packaged', [str(archive)]))
        self.assertEqual(report.read_bytes(), original)

    def test_open_sorts_decimal_names_and_allows_a_non_decimal_digit_directory(self):
        square = self.photos / '²'
        square.mkdir()
        for path, color in ((self.photos / 'Red-2.png', 'blue'), (self.photos / 'Red-10.png', 'black'),
                            (square / 'Red-1.png', 'pink')):
            Image.new('RGB', (5, 3), color).save(path)
        opened = self.sessions.open_root(self.photos)
        self.assertEqual([row['origin_relative'] for row in opened['files']],
                         ['Red-1.png', 'Red-2.png', 'Red-10.png', '²/Red-1.png'])

    def test_v31_retry_rebuilds_a_committed_signature_after_display_changes(self):
        legacy = LegacyV31(self.sessions)
        for script in ('workflow_v34.py', 'workflow_v31.py'):
            with self.subTest(script=script):
                plan = legacy.prepare(self.sid, 'package', output_root=self.output)
                child = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', '-c', STOP_BEFORE_LEGACY_SIGNATURE, str(SCRIPTS),
                     str(self.workspace), plan['preview_id']],
                    capture_output=True, text=True, encoding='utf8', check=False, timeout=30,
                )
                self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
                job_id = plan['job_id']
                job = legacy.task_path(job_id)
                interrupted = load_json(job / 'task.json')
                self.assertEqual(interrupted['status'], 'organized')
                self.assertNotIn('export_signature', interrupted)
                state = self.sessions.load(self.sid)
                changed = self.sessions.update(self.sid, {'revision': state['revision'],
                                                'layout': [{**row, 'position': 2} for row in state['files']]})
                self.assertIsNone(self.pipeline.session_batch_links(self.sid)['retry_job'])
                with self.assertRaisesRegex(InputError, '请重新预览'):
                    legacy.retry_package(job_id, background=False)
                displayed = self.sessions.update(self.sid, {'revision': changed['revision'], 'layout': state['files'],
                                                  'display': 'slots', 'drag_behavior': 'swap'})
                self.assertGreater(displayed['revision'], interrupted['revision_after'])
                archive = job / 'order-after-organize-v3.json'
                original_archive = archive.read_bytes()
                durable_json(archive, dict(load_json(archive), revision=displayed['revision']))
                self.assertIsNone(self.pipeline.session_batch_links(self.sid)['retry_job'])
                with self.assertRaisesRegex(InputError, '清单不匹配'):
                    legacy.retry_package(job_id, background=False)
                archive.write_bytes(original_archive)

                self.assertEqual(self.pipeline.session_batch_links(self.sid)['retry_job'], job_id)
                original_identity = self.photo.stat().st_ino
                finished = self.command(script, 'retry', '--task', job_id)
                self.assertEqual(finished['status'], 'packaged')
                self.assertTrue(finished['export_signature'])
                self.assertEqual(finished['revision_after'], interrupted['revision_after'])
                self.assertEqual(self.photo.stat().st_ino, original_identity)
                self.assertEqual(self.photo.read_bytes(), self.content)
                latest = self.sessions.load(self.sid)
                self.assertEqual((latest['display'], latest['drag_behavior']), ('slots', 'swap'))
                self.assertEqual(latest['history'], displayed['history'])
                self.assertEqual(latest['revision'], displayed['revision'])

    def test_zero_rename_already_committed_can_retry_without_duplicate_revision(self):
        for runner in (LegacyV30(self.sessions), LegacyV31(self.sessions), self.pipeline):
            for boundary in ('after', 'old'):
                with self.subTest(runner=type(runner).__module__, boundary=boundary):
                    before = self.sessions.load(self.sid)['revision']
                    kwargs = {} if type(runner) is LegacyV30 else {'output_root': self.output}
                    plan = runner.prepare(self.sid, 'package', **kwargs)
                    self.assertEqual(plan['entries'], [])
                    self.stop_at_draft(runner, plan, boundary)
                    job = plan['job_id']
                    journal = runner.task_path(job) / 'task.json'
                    record = journal.with_name('organize-record.json')
                    self.assertEqual(load_json(record)['status'], 'prepared' if boundary == 'old' else 'moving')
                    self.assertEqual(self.sessions.load(self.sid)['revision'], before + 1)
                    if boundary == 'old':
                        # Previous builds could already have misclassified this interrupted record.
                        stale = load_json(journal)
                        durable_json(journal, dict(stale, status='organize-failed', recovery_status='prepared'))
                    found = runner.task(job)
                    self.assertEqual(found['status'], 'package-failed', found)
                    self.assertEqual(found['revision_after'], before + 1)
                    self.assertEqual(load_json(record)['status'], 'applied')
                    self.assertEqual(runner.task(job), found)
                    finished = runner.retry_package(job, background=False)
                    self.assertEqual(finished['status'], 'packaged', finished)
                    self.assertEqual(self.sessions.load(self.sid)['revision'], before + 1)
                    with ZipFile(finished['zip_files'][0]) as archive:
                        self.assertEqual(archive.read('SYNTH00001.MAIN.png'), self.content)
                    undone = runner.undo(job)
                    self.assertEqual(undone['revision'], before + 2)
                    self.assertEqual(self.photo.read_bytes(), self.content)

    def test_zero_rename_not_committed_clears_pending_without_touching_draft(self):
        plan = self.pipeline.prepare(self.sid, 'organize')
        self.assertEqual(plan['entries'], [])
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        self.stop_at_draft(self.pipeline, plan, 'before')
        job = self.pipeline.task_path(plan['job_id'])
        record = job / 'organize-record.json'
        self.assertEqual(load_json(record)['status'], 'moving')
        result = self.pipeline.task(plan['job_id'])
        self.assertEqual((result['status'], result['recovery_status']), ('organize-failed', 'rolled-back'))
        self.assertEqual(load_json(record)['status'], 'rolled-back')
        self.assertEqual(draft.read_bytes(), before)
        self.assertIsNone(self.pipeline.pending_job(self.sid))
        with self.assertRaises(InputError):
            self.pipeline.undo(plan['job_id'])
        fresh = self.pipeline.prepare(self.sid, 'organize')
        self.assertEqual(self.pipeline.start(fresh['preview_id'], background=False)['status'], 'organized')
        self.assertEqual(self.photo.read_bytes(), self.content)


if __name__ == '__main__':
    unittest.main()
