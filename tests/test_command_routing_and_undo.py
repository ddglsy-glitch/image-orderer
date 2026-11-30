"""Exercise CLI dispatch and batch ordering with synthetic local images."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, sha256
from pipeline_v3 import Pipeline as OriginalPipeline
from pipeline_v31 import Pipeline as OldPipeline
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions


class CommandRoutingAndUndoTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='image-orderer-route-undo-')
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.workspace = self.base / 'isolated workspace'
        self.photos = self.base / 'ME42 photos'
        self.photos.mkdir()
        self.original = self.photos / 'Red 20.png'
        Image.new('RGB', (3, 2), 'red').save(self.original)
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)

    def cli(self, *args, expect=0):
        program = str(SCRIPTS / 'workflow_v34.py')
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', program, *map(str, args)],
            capture_output=True, encoding='utf8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, expect, process.stdout + process.stderr)
        return json.loads(process.stdout)

    def test_workspace_prefix_keeps_current_preview_execution_and_validation(self):
        blue = self.photos / 'Blue 20.png'
        Image.new('RGB', (3, 2), 'blue').save(blue)
        session = self.cli('--workspace', self.workspace, 'open', '--root', self.photos)
        preview = self.cli('--workspace', self.workspace, 'preview', '--session', session['session_id'],
                           '--only-organize', '--color', 'Red')
        self.assertEqual(preview['tool_version'], self.pipeline.version)
        self.assertEqual(preview['handled_colors'], ['Red'])
        rejected = self.cli(f'--workspace={self.workspace}', 'run', '--preview-id', preview['preview_id'],
                            '--all-colors', expect=2)
        self.assertIn('--all-colors', rejected['error'])
        self.assertTrue(self.original.is_file())
        self.assertTrue(blue.is_file())

        completed = self.cli(f'--workspace={self.workspace}', 'run', '--preview-id', preview['preview_id'])
        self.assertEqual(completed['status'], 'organized')
        self.assertTrue((self.photos / 'Red-1.png').is_file())
        self.assertTrue(blue.is_file())

    def test_cli_export_leaves_sibling_writing_file_and_can_use_that_extension(self):
        session_id = self.sessions.open_root(self.photos)['session_id']
        target = self.base / 'Draft.json'
        sibling = target.with_suffix('.writing')
        sibling.write_bytes(b'user notes')

        self.cli('--workspace', self.workspace, 'export', '--session', session_id, '--output', target)
        self.assertEqual(sibling.read_bytes(), b'user notes')
        self.assertEqual(json.loads(target.read_text(encoding='utf8'))['task_id'], session_id)

        self.cli('--workspace', self.workspace, 'export', '--session', session_id, '--output', sibling)
        self.assertEqual(json.loads(sibling.read_text(encoding='utf8'))['task_id'], session_id)
        self.assertFalse(list(self.base.glob('.json-*.writing')))

    def test_ordinary_selection_rename_and_undo_preserve_sibling_slots(self):
        Image.new('RGB', (3, 2), 'blue').save(self.photos / 'Blue 20.png')
        full = self.sessions.open_root(self.photos)
        slots = {'Red': 4, 'Blue': 2}
        full = self.sessions.update(full['session_id'], {'revision': full['revision'], 'layout': [
            {**row, 'position': slots[row['color']]} for row in full['files']
        ]})

        drops = Drops(self.sessions)
        selected = drops.apply(drops.preview([str(self.original)])['preview_id'])['session']
        plan = self.pipeline.prepare(selected['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)

        reopened = Drops(Sessions(self.workspace))
        resumed = reopened.apply(reopened.preview([str(self.photos)])['preview_id'], 'resume')['session']
        red = next(row for row in resumed['files'] if row['color'] == 'Red')
        self.assertEqual(resumed['session_id'], full['session_id'])
        self.assertEqual(resumed['revision'], full['revision'] + 1)
        self.assertEqual(Path(red['source_path']), self.photos / 'Red-1.png')
        self.assertEqual({row['color']: row['position'] for row in resumed['files']}, slots)
        self.sessions.verify(resumed)

        self.pipeline.undo(task['task_id'])
        restored = self.sessions.load(full['session_id'])
        self.assertEqual(restored['revision'], resumed['revision'] + 1)
        self.assertEqual({row['color']: row['position'] for row in restored['files']}, slots)
        self.assertIn(str(self.original), [row['source_path'] for row in restored['files']])
        self.sessions.verify(restored)

    def test_shared_draft_keeps_its_slot_when_another_draft_archives_the_original(self):
        Image.new('RGB', (3, 2), 'blue').save(self.photos / 'Blue 20.png')
        saved = self.sessions.open_root(self.photos)
        working = self.sessions.open_root(self.photos)
        working = self.sessions.update(working['session_id'], {'revision': working['revision'], 'layout': [
            {**row, 'position': None} if row['color'] == 'Red' else row for row in working['files']
        ]})
        plan = self.pipeline.prepare(working['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)
        rebound = Sessions(self.workspace).load(saved['session_id'])
        red = next(row for row in rebound['files'] if row['color'] == 'Red')
        archive = Path(task['archive_roots'][0])
        self.assertEqual(red['position'], 1)
        self.assertEqual(Path(red['source_path']), archive / self.original.name)
        self.assertIn(str(archive), rebound['archive_roots'])
        self.sessions.verify(rebound)

    def test_shared_draft_does_not_rebind_to_a_byte_identical_replacement(self):
        saved = self.sessions.open_root(self.photos)
        working = self.sessions.open_root(self.photos)
        plan = self.pipeline.prepare(working['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized', task)
        destination = self.photos / 'Red-1.png'
        held_original = self.base / 'held.png'
        destination.rename(held_original)
        destination.write_bytes(held_original.read_bytes())

        retained = Sessions(self.workspace).load(saved['session_id'])
        self.assertEqual(retained['revision'], saved['revision'])
        self.assertEqual(retained['files'][0]['source_path'], str(self.original))
        with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
            self.sessions.verify(retained)

    def test_status_keeps_readable_batches_with_unreadable_recent_entries(self):
        sid = self.sessions.open_root(self.photos)['session_id']
        plan = self.pipeline.prepare(sid, 'organize')
        valid = self.pipeline.start(plan['preview_id'], background=False)
        prep = Preparation(self.sessions, self.pipeline)
        suffix = prep.prepare('suffix', root=self.photos)
        valid_prep = prep.start(suffix['preview_id'], background=False)
        broken = self.pipeline.tasks / ('v3-' + 'f' * 24)
        broken_prep = prep.tasks / ('prep-' + 'f' * 24)
        broken.mkdir()
        broken_prep.mkdir()
        (broken / 'task.json').write_text('{invalid JSON', encoding='utf8')
        (broken_prep / 'task.json').write_text('[]', encoding='utf8')

        for args in ([], ['--session', sid]):
            with self.subTest(scope=args):
                view = self.cli('--workspace', self.workspace, 'status', *args)
                self.assertEqual([row['task_id'] for row in view['recent_tasks']], [valid['task_id']])
                self.assertEqual([row['task_id'] for row in view['recent_preparations']], [valid_prep['task_id']])
                warnings = {row['task_id']: row['error'] for row in view['status_warnings']}
                self.assertEqual(warnings.keys(), {broken.name, broken_prep.name})
                self.assertTrue(all('无法读取批次记录' in error for error in warnings.values()))
                if args:
                    links = view['session_batches']
                    self.assertEqual(links['visible_job'], valid['task_id'])
                    self.assertIn(broken.name, links['batch_status_warnings'])

    def test_prefixed_legacy_command_and_explicit_old_rename_record(self):
        destination = self.photos / 'Red approved.png'
        order = self.base / 'legacy manifest.json'
        manifest = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                    'folder_name': self.photos.name, 'operation': 'rename-only',
                    'files': [{'path': self.original.name, 'size': self.original.stat().st_size,
                               'sha256': sha256(self.original)}],
                    'renames': [{'source': self.original.name, 'target': destination.name}]}
        order.write_text(json.dumps(manifest), encoding='utf8')
        checked = self.cli('--workspace', self.workspace, 'check', '--root', self.photos, '--order', order)
        self.assertEqual(checked['status'], 'passed')
        task = self.cli(f'--workspace={self.workspace}', 'rename', '--root', self.photos, '--order', order)
        self.assertEqual(task['status'], 'renamed')
        self.assertTrue(destination.is_file())
        restored = self.cli('--workspace', self.workspace, 'undo', '--record', task['rename_record'])
        self.assertEqual(restored['status'], 'undone')
        self.assertTrue(self.original.is_file())
        self.assertFalse(destination.exists())

    def test_current_undo_by_record_preserves_archived_locations(self):
        extra = self.photos / 'unassigned.png'
        Image.new('RGB', (3, 2), 'orange').save(extra)
        state = self.sessions.open_root(self.photos)
        plan = self.pipeline.prepare(state['session_id'], 'organize')
        task = self.pipeline.start(plan['preview_id'], background=False)
        archive = Path(task['archive_roots'][0]) / extra.name
        self.assertTrue(archive.is_file())
        restored = self.cli('--workspace', self.workspace, 'undo', '--record', task['record'])
        self.assertEqual(restored['session_id'], state['session_id'])
        self.assertTrue(self.original.is_file())
        self.assertTrue(archive.is_file())
        self.assertFalse(extra.exists())

    def test_ordinary_undo_waits_for_the_later_suffix_in_current_and_old_batches(self):
        for batch_pipeline in (self.pipeline, OldPipeline(self.sessions), OriginalPipeline(self.sessions)):
            with self.subTest(pipeline=batch_pipeline.__class__):
                state = self.sessions.open_root(self.photos)
                plan = batch_pipeline.prepare(state['session_id'], 'organize')
                task = batch_pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(task['status'], 'organized')
                preparation = Preparation(self.sessions, self.pipeline)
                suffix = preparation.prepare('suffix', root=self.photos, suffix='-new')
                renamed = preparation.start(suffix['preview_id'], background=False)
                self.assertEqual(renamed['status'], 'renamed')
                newer = self.photos / 'Red-1-new.png'
                before = self.sessions.load(state['session_id'])
                with self.assertRaisesRegex(InputError, '请先撤销较新'):
                    self.pipeline.undo(task['task_id'])
                self.assertEqual(self.sessions.load(state['session_id']), before)
                self.assertTrue(newer.is_file())
                self.assertFalse((Path(task['output']) / 'name-undo-v31.json').exists())
                preparation.undo(renamed['task_id'])
                self.pipeline.undo(task['task_id'])
                self.assertTrue(self.original.is_file())
                self.assertFalse(newer.exists())

    def test_ordinary_undo_can_restore_a_name_in_a_later_archive(self):
        other = self.photos / 'Red 99.png'
        Image.new('RGB', (3, 2), 'darkred').save(other)
        state = self.sessions.open_root(self.photos)
        original_id, other_id = [row['id'] for row in state['files']]
        sid = state['session_id']

        def choose(main):
            draft = self.sessions.load(sid)
            rows = [{**row, 'position': 1 if row['id'] == main else None} for row in draft['files']]
            self.sessions.update(sid, {'revision': draft['revision'], 'layout': rows})
            approved = self.pipeline.prepare(sid, 'organize')
            return self.pipeline.start(approved['preview_id'], background=False)

        first = choose(original_id)
        second = choose(other_id)
        self.pipeline.undo(second['task_id'])
        result = self.pipeline.undo(first['task_id'])
        row = next(row for row in result['files'] if row['id'] == original_id)
        restored = Path(row['source_path'])
        self.assertEqual(restored.name, self.original.name)
        self.assertTrue(restored.is_file())
        self.assertNotEqual(restored.parent, self.photos)
        self.assertTrue((self.photos / other.name).is_file())

    def ready_images(self, pipeline):
        output = self.base / 'output'
        output.mkdir()
        report = self.base / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tB000000001\n', encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        sid = self.sessions.open_root(self.photos)['session_id']
        plan = pipeline.prepare(sid, 'images', output_root=output)
        task = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'images-ready')
        return task

    def test_reviewed_pack_worker_lease_is_held_through_cleanup_and_released(self):
        task = self.ready_images(self.pipeline)
        approved = self.pipeline.preview_output(task['task_id'])
        with patch('threading.Thread.start', side_effect=RuntimeError('synthetic thread failure')):
            failed = self.pipeline.pack_output(approved['preview_id'])
        self.assertEqual(failed['status'], 'review-pack-failed')
        self.assertIn('synthetic thread failure', failed['error'])
        self.assertFalse(self.pipeline.reviewed_pack_jobs)

        fresh = self.pipeline.preview_output(task['task_id'])
        cleanup = self.pipeline._resume_zip_cleanup
        seen_active = []

        def observe(*args):
            seen_active.append(fresh['preview_id'] in self.pipeline.reviewed_pack_jobs)
            return cleanup(*args)

        with patch.object(self.pipeline, '_resume_zip_cleanup', side_effect=observe):
            completed = self.pipeline.pack_output(fresh['preview_id'], background=False)
        self.assertEqual(completed['status'], 'packaged')
        self.assertIn(True, seen_active)
        self.assertFalse(self.pipeline.reviewed_pack_jobs)

    def test_legacy_reviewed_pack_holds_a_worker_reservation(self):
        pipeline = OldPipeline(self.sessions)
        task = self.ready_images(pipeline)
        preview = pipeline.preview_output(task['task_id'])['preview_id']
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            accepted = pipeline.pack_output(preview)
        self.assertEqual(accepted['status'], 'running')
        self.assertEqual(pipeline.reviewed_pack_jobs, {preview})
        worker, = workers
        worker.run()
        self.assertEqual(pipeline.task(task['task_id'])['status'], 'packaged')
        self.assertFalse(pipeline.reviewed_pack_jobs)


if __name__ == '__main__':
    unittest.main()
