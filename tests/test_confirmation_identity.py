"""Mixed-up local confirmations must never execute or update a different batch."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
from pipeline_v3 import read_organize_record
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions


class ConfirmationIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-batch-identity-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'locks')))
        self.roots = [self.base / name for name in ('ME1', 'ME2')]
        for root in self.roots:
            root.mkdir()
            Image.new('RGB', (4, 3), 'red').save(root / 'Red.png')
        self.sessions = Sessions(self.base / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)

    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow.py'), '--workspace',
                               str(self.sessions.workspace), *map(str, args)], capture_output=True, encoding='utf8')

    def open_roots(self):
        return [self.sessions.open_root(root)['session_id'] for root in self.roots]

    def misplaced(self, directory, plans):
        first, second = [directory / (plan['preview_id'] + '.json') for plan in plans]
        approved = first.read_bytes()
        shutil.copyfile(second, first)
        return first, approved

    def test_organize_and_suffix_confirm_only_the_requested_preview(self):
        sessions = self.open_roots()
        for prepare, execute, directory in (
                (lambda i: self.pipeline.prepare(sessions[i], 'organize'), self.pipeline.start, self.pipeline.previews),
                (lambda i: self.preparation.prepare('suffix', root=self.roots[i]),
                 self.preparation.start, self.preparation.plans)):
            with self.subTest(directory=directory.name):
                plans = [prepare(i) for i in range(2)]
                self.misplaced(directory, plans)
                with self.assertRaisesRegex(InputError, '预览'):
                    execute(plans[0]['preview_id'], background=False)
                for root in self.roots:
                    self.assertEqual([p.name for p in root.iterdir()], ['Red.png'])
                self.assertFalse(list(self.pipeline.tasks.glob('*/task.json')))
                self.assertFalse(list(self.preparation.tasks.glob('*/task.json')))

    def test_drop_confirms_only_the_requested_preview(self):
        drops = Drops(self.sessions)
        plans = [drops.preview([str(root)]) for root in self.roots]
        self.misplaced(self.sessions.workspace / 'drop-previews-v34', plans)
        with self.assertRaisesRegex(InputError, '预览'):
            drops.apply(plans[0]['preview_id'])
        self.assertFalse(list(self.sessions.directory.glob('*/session.json')))

    def test_report_confirms_only_the_requested_preview(self):
        reports = Reports(self.sessions)
        plans = []
        for i, root in enumerate(self.roots, 1):
            source = self.base / (root.name + '.tsv')
            source.write_text(f'seller-sku\tasin1\n{root.name}-Red-S\tB00000000{i}\n', encoding='utf8')
            plans.append(reports.preview(source))
        path, approved = self.misplaced(reports.staging, plans)
        with self.assertRaisesRegex(InputError, '预览'):
            reports.apply(plans[0]['preview_id'])
        self.assertFalse((self.sessions.workspace / 'catalog-current.json').exists())
        path.write_bytes(approved)
        self.assertEqual(reports.apply(plans[0]['preview_id'])['version'], plans[0]['version'])

    def test_misplaced_draft_cannot_route_recovery(self):
        first, second = self.open_roots()
        path = self.sessions.file(first)
        approved = path.read_bytes()
        shutil.copyfile(self.sessions.file(second), path)
        with self.assertRaises(InputError):
            self.sessions.load(first)
        path.write_bytes(approved)
        self.assertEqual(self.sessions.load(first)['session_id'], first)

    def test_misplaced_task_stops_undo(self):
        first, second = self.open_roots()
        plans = [self.pipeline.prepare(sid, 'organize') for sid in (first, second)]
        tasks = [self.pipeline.start(plan['preview_id'], background=False) for plan in plans]
        jobs = [self.pipeline.task_path(task['task_id']) for task in tasks]
        shutil.copyfile(jobs[1] / 'task.json', jobs[0] / 'task.json')
        with self.assertRaisesRegex(InputError, '批'):
            self.pipeline.undo(tasks[0]['task_id'])
        for root in self.roots:
            self.assertEqual([p.name for p in root.iterdir()], ['Red-1.png'])

    def test_historical_scope_binds_the_archive_to_the_job_and_frozen_plan(self):
        root = self.roots[0]
        sid = self.sessions.open_root(root)['session_id']
        approved = self.pipeline.prepare(sid, 'organize')
        task = self.pipeline.start(approved['preview_id'], background=False)
        job = self.pipeline.task_path(task['task_id'])
        plan_file, record_file = job / 'plan-v3.json', job / 'organize-record.json'
        plan = load_json(plan_file)
        record = load_json(record_file)
        for key in ('job_id', 'archive_root', 'archive_location'):
            record.pop(key)
        plan.pop('archive_location')
        archive = plan['archive_root']
        self.assertEqual(record['allowed_roots'][-1], archive)
        for case, saved_plan, saved_record in (
                ('original', plan, record),
                ('swapped job', plan, {**record, 'job_id': 'v3-' + 'f' * 24}),
                ('missing range', plan, {**record, 'allowed_roots': [str(root)]}),
                ('different frozen scope', {**plan, 'allowed_roots': [str(root), 'unrelated', archive]}, record),
                ('modern fields removed', {**plan, 'archive_location': archive}, record),
                ('different parent with same batch name',
                 {**plan, 'archive_root': str(root / job.name), 'allowed_roots': [str(root), str(root / job.name)]},
                 {**record, 'allowed_roots': [str(root), str(root / job.name)]})):
            with self.subTest(case=case):
                plan_file.write_text(json.dumps(saved_plan), encoding='utf8')
                record_file.write_text(json.dumps(saved_record), encoding='utf8')
                if case == 'original':
                    self.assertEqual(read_organize_record(job, task), record)
                else:
                    with self.assertRaises(InputError):
                        read_organize_record(job, task)
                self.assertEqual((root / 'Red-1.png').read_bytes(), (self.roots[1] / 'Red.png').read_bytes())

    def test_retry_requires_the_plan_frozen_for_the_requested_job(self):
        plans = [self.pipeline.prepare(sid, 'organize') for sid in self.open_roots()]
        tasks = [self.pipeline.start(plan['preview_id'], background=False) for plan in plans]
        job, other = [self.pipeline.task_path(task['task_id']) for task in tasks]
        shutil.copyfile(other / 'plan-v3.json', job / 'plan-v3.json')
        journal = job / 'task.json'
        failed = {**load_json(journal), 'status': 'package-failed', 'stage': 'packaging'}
        journal.write_text(json.dumps(failed), encoding='utf8')
        unchanged = journal.read_bytes()
        with self.assertRaisesRegex(InputError, '本批'):
            self.pipeline.retry_package(job.name, background=False)
        self.assertEqual(journal.read_bytes(), unchanged)
        self.assertEqual(load_json(other / 'task.json'), tasks[1])

    def test_preparation_undo_checks_the_job_id_before_touching_either_root(self):
        plans = [self.preparation.prepare('suffix', root=root) for root in self.roots]
        tasks = [self.preparation.start(plan['preview_id'], background=False) for plan in plans]
        jobs = [self.preparation.task_dir(task['task_id']) for task in tasks]
        shutil.copyfile(jobs[1] / 'task.json', jobs[0] / 'task.json')
        with self.assertRaisesRegex(InputError, '本批'):
            self.preparation.undo(jobs[0].name)
        for root in self.roots:
            self.assertEqual([p.name for p in root.iterdir()], ['Red-.png'])

    def test_misplaced_organize_record_stops_interrupted_recovery(self):
        plans = [self.pipeline.prepare(sid, 'organize') for sid in self.open_roots()]
        tasks = [self.pipeline.start(plan['preview_id'], background=False) for plan in plans]
        jobs = [self.pipeline.task_path(task['task_id']) for task in tasks]
        wrong = load_json(jobs[1] / 'organize-record.json')
        (jobs[0] / 'organize-record.json').write_text(json.dumps({**wrong, 'status': 'moving'}), encoding='utf8')
        with self.assertRaisesRegex(InputError, '批'):
            self.pipeline.undo(tasks[0]['task_id'])
        for root in self.roots:
            self.assertEqual([p.name for p in root.iterdir()], ['Red-1.png'])

    def test_nonobject_legacy_order_returns_one_json_error(self):
        order = self.base / 'order.json'
        for data in (None, [], 'order', 4, False):
            order.write_text(json.dumps(data), encoding='utf8')
            for command in ('check', 'rename', 'package'):
                with self.subTest(data=data, command=command):
                    result = self.cli(command, '--root', self.roots[0], '--order', order)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(json.loads(result.stdout)['status'], 'failed')
                    self.assertIn('JSON 对象', json.loads(result.stdout)['error'])
                    self.assertFalse(result.stderr)
        self.assertFalse(list(self.pipeline.tasks.glob('*/task.json')))

    def legacy_rename(self, root):
        photo = root / 'Red.png'
        value = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed', 'operation': 'rename-only',
                 'folder_name': root.name, 'files': [{'path': photo.name, 'size': photo.stat().st_size,
                                                       'sha256': sha256(photo)}],
                 'renames': [{'source': photo.name, 'target': 'approved.png'}]}
        order = self.base / (root.name + '.json')
        order.write_text(json.dumps(value), encoding='utf8')
        result = self.cli('rename', '--root', root, '--order', order)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return Path(json.loads(result.stdout)['rename_record'])

    def test_old_workspace_record_without_task_id_uses_its_original_handoff(self):
        path = self.legacy_rename(self.roots[0])
        record = load_json(path)
        record.pop('task_id', None)
        record.pop('input_order_sha256', None)
        path.write_text(json.dumps(record), encoding='utf8')
        handoff = path.with_name('order-after-rename.json')
        approved = handoff.read_bytes()
        handoff.write_text(json.dumps({**load_json(handoff), 'rename_record': 'other'}), encoding='utf8')
        task = path.with_name('task.json')
        unchanged = task.read_bytes()
        result = self.cli('undo', '--record', path)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertEqual(task.read_bytes(), unchanged)
        self.assertTrue((self.roots[0] / 'approved.png').is_file())
        handoff.write_bytes(approved)
        result = self.cli('undo', '--record', path)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(load_json(task)['status'], 'undone')

    def test_old_interrupted_record_can_restore_files_without_claiming_its_neighbor(self):
        path = self.legacy_rename(self.roots[0])
        record = load_json(path)
        record.pop('task_id', None)
        path.write_text(json.dumps(record), encoding='utf8')
        task = path.with_name('task.json')
        prepared = {k: v for k, v in load_json(task).items() if k not in {'rename_record', 'order', 'input_order_sha256'}}
        task.write_text(json.dumps({**prepared, 'status': 'prepared'}), encoding='utf8')
        unchanged = task.read_bytes()
        path.with_name('order-after-rename.json').unlink()
        result = self.cli('undo', '--record', path)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(task.read_bytes(), unchanged)
        self.assertEqual(load_json(path)['status'], 'undone')
        self.assertTrue((self.roots[0] / 'Red.png').is_file())

    def test_standalone_legacy_undo_leaves_a_neighbor_journal_untouched(self):
        logs = [self.legacy_rename(root) for root in self.roots]
        external = self.base / 'restored'
        external.mkdir()
        neighbor = external / 'task.json'
        shutil.copyfile(logs[1].with_name('task.json'), neighbor)
        journal = neighbor.read_bytes()
        for name in ('rename-record.json', 'input-order.json'):
            shutil.copyfile(logs[0].with_name(name), external / name)
        result = self.cli('undo', '--record', external / 'rename-record.json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(neighbor.read_bytes(), journal)
        self.assertTrue((self.roots[0] / 'Red.png').is_file())
        self.assertTrue((self.roots[1] / 'approved.png').is_file())
        self.assertTrue((external / 'order-restored.json').is_file())

    def test_workspace_legacy_undo_requires_ownership_before_moving_files(self):
        logs = [self.legacy_rename(root) for root in self.roots]
        journal = logs[0].with_name('task.json')
        approved = journal.read_bytes()
        owner = load_json(journal)
        for changes in ({'task_id': logs[1].parent.name}, {'root': str(self.roots[1])},
                        {'rename_record': str(logs[1])}, {'output': str(logs[1].parent)}):
            with self.subTest(field=next(iter(changes))):
                journal.write_text(json.dumps({**owner, **changes}), encoding='utf8')
                before = journal.read_bytes()
                result = self.cli('undo', '--record', logs[0])
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(journal.read_bytes(), before)
                self.assertTrue((self.roots[0] / 'approved.png').is_file())
        journal.write_bytes(approved)
        result = self.cli('undo', '--record', logs[0])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(load_json(journal)['status'], 'undone')


if __name__ == '__main__':
    unittest.main()
