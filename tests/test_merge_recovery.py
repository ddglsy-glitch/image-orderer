"""Verify merge publication against real process exit and unrelated files."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

import catalog_data
from image_zip import InputError, load_json, sha256
from pipeline_v3 import transition
from pipeline_v32 import copy_verified
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import identity
from session_v34 import Sessions


EXIT_AFTER_PUBLICATION = '''
import os
import sys
sys.path.insert(0, sys.argv[1])
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions
from unittest.mock import patch
sessions = Sessions(sys.argv[2])
preparation = Preparation(sessions, Pipeline(sessions))
finish = Preparation._finish_merge
def interrupt(self, plan, task, checkpoint):
    if sys.argv[4] == 'draft':
        finish(self, plan, task, checkpoint)
    os._exit(73)
with patch.object(Preparation, '_finish_merge', interrupt):
    preparation.start(sys.argv[3], background=False)
raise AssertionError('merge did not reach publication')
'''


class MergeRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-merge-recovery-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(self.base / 'locks')}))
        self.sources = [self.base / 'A1 photographs', self.base / 'A1 alternate']
        self.output = self.base / 'output'
        self.output.mkdir()
        self.sessions = Sessions(self.base / 'workspace')
        self.preparation = Preparation(self.sessions, Pipeline(self.sessions))
        report = self.base / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nA1-Red-S\tB000000001\n', encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        for number, folder in enumerate(self.sources, 1):
            folder.mkdir()
            Image.new('RGB', (5, 4), (number, 100, 200)).save(folder / f'Red-{number}.png')
        self.plan = self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
        self.final = Path(self.plan['destination'])
        self.stage = self.output / ('.building-' + self.plan['task_id'])
        self.job = self.preparation.task_dir(self.plan['task_id'])

    def command(self, name, *args, expect=0):
        call = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), name,
             '--workspace', str(self.sessions.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf8', timeout=20,
        )
        self.assertEqual(call.returncode, expect, call.stdout + call.stderr)
        return json.loads(call.stdout)

    def test_broken_picture_links_stop_directory_scan_and_merge(self):
        source = self.sources[0]
        picture_link = source / 'Missing.PNG'
        unrelated_link = source / 'missing.tmp'
        directory_link = source / 'not-a-picture.png'
        other_folder = self.base / 'unscanned directory'
        other_folder.mkdir()
        Image.new('RGB', (2, 3), 'green').save(other_folder / 'Red-3.png')
        try:
            picture_link.symlink_to('missing-file')
            unrelated_link.symlink_to('missing-temp')
            directory_link.symlink_to(other_folder, target_is_directory=True)
        except OSError as exc:
            if os.name == 'nt' and exc.winerror == 1314:
                self.skipTest('Windows account cannot create test symlinks')
            raise

        actions = (
            lambda: self.sessions.open_root(source),
            lambda: self.preparation.prepare('merge', sources=self.sources, output_root=self.output),
            lambda: self.preparation.start(self.plan['preview_id'], background=False),
        )
        for action in actions:
            with self.subTest(action=action):
                with self.assertRaisesRegex(OSError, 'Missing.PNG'):
                    action()
        self.assertFalse(self.final.exists())
        self.assertEqual(picture_link.readlink(), Path('missing-file'))

        picture_link.unlink()
        done = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(done['status'], 'merge-ready', done)
        self.assertEqual({path.name for path in self.final.iterdir()}, {'Red-1.png', 'Red-2.png'})
        self.assertTrue(unrelated_link.is_symlink())
        self.assertTrue(directory_link.is_symlink())

    def test_preparation_rejects_blank_paths_without_selecting_the_working_directory(self):
        from contextlib import chdir

        cwd = self.sources[0]
        (cwd / 'None').mkdir()
        Image.new('RGB', (5, 4), 'red').save(cwd / 'None' / 'Red-6.png')
        before = set(self.preparation.plans.iterdir())
        with chdir(cwd):
            for value in (None, '', '   ', '"   "', '""'):
                with self.subTest(mode='suffix', path=value), self.assertRaisesRegex(InputError, '图片目录'):
                    self.preparation.prepare('suffix', root=value)
            with self.assertRaisesRegex(InputError, '图片目录'):
                self.preparation.prepare('merge', sources=['', self.sources[1]], output_root=self.output)
        with chdir(self.output), self.assertRaisesRegex(InputError, '保存位置'):
            self.preparation.prepare('merge', sources=self.sources, output_root='""')
        self.assertEqual(set(self.preparation.plans.iterdir()), before)
        with chdir(cwd):
            plan = self.preparation.prepare('suffix', root='.')
        self.assertEqual(plan['sources'], [str(cwd)])

    def test_replaced_merge_output_root_rejects_before_copy_and_allows_a_fresh_preview(self):
        moved = self.output.rename(self.base / 'original output')
        replacement = self.base / 'replacement'
        replacement.mkdir()
        inputs = {p: (p.stat().st_ino, sha256(p)) for root in self.sources for p in root.iterdir()}
        if os.name == 'nt':
            from _winapi import CreateJunction
            CreateJunction(str(replacement), str(self.output))
        else:
            self.output.symlink_to(replacement, target_is_directory=True)
        for folder in (replacement, self.output):
            with self.subTest(swapped_target=folder):
                with self.assertRaisesRegex(InputError, '保存位置'):
                    self.preparation.start(self.plan['preview_id'], background=False)
                self.assertEqual(list(folder.iterdir()), [])
            if folder == replacement:
                if os.name == 'nt':
                    self.output.rmdir()
                else:
                    self.output.unlink()
                self.output.mkdir()
        self.assertFalse(self.job.exists())
        self.assertEqual(list(moved.iterdir()), [])
        fresh = self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
        merged = self.preparation.start(fresh['preview_id'], background=False)
        self.assertEqual(merged['status'], 'merge-ready', merged)
        self.assertEqual({p: (p.stat().st_ino, sha256(p)) for p in inputs}, inputs)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory sharing semantics')
    def test_merge_keeps_previewed_parent_and_stage_in_place_while_copying(self):
        def copy_with_sync(source, destination, row):
            for directory in (self.output, destination.parent):
                with self.assertRaises(PermissionError) as locked:
                    directory.rename(self.base / 'moved-during-copy')
                self.assertEqual(locked.exception.winerror, 32)
            return copy_verified(source, destination, row)

        with patch('preparation_v33.copy_verified', side_effect=copy_with_sync) as copy:
            task = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'merge-ready', task)
        self.assertEqual(copy.call_count, 2)
        self.output.rename(self.base / 'released-after-copy')

    def test_equivalent_new_path_invalidates_merge_and_whole_folder_draft(self):
        source = self.sources[0]
        first = (source / 'Red-1.png').rename(source / 'Red Straße.png')
        sid = self.command('open', '--root', source)['session_id']
        args = ('--folder', source, '--folder', self.sources[1], '--output-root', self.output)
        plan = self.command('merge-preview', *args)
        extra = source / 'Red Strasse.png'
        Image.new('RGB', (5, 4), 'gold').save(extra)
        before = {p.name: p.read_bytes() for p in (first, extra)}
        self.assertEqual(len({p.stat().st_ino for p in (first, extra)}), 2)
        for command, options in (('merge-run', ('--preview-id', plan['preview_id'])),
                                 ('merge-preview', args),
                                 ('preview', ('--session', sid, '--only-organize'))):
            with self.subTest(command=command):
                refused = self.command(command, *options, expect=2)
                self.assertIn('无法区分', refused['error'])
                for name in before:
                    self.assertIn(name, refused['error'])
        self.assertFalse(Path(plan['destination']).exists())
        self.assertEqual({p.name: p.read_bytes() for p in (first, extra)}, before)
        extra.rename(source / 'Red alternate.png')
        fresh = self.command('merge-preview', *args)
        result = self.command('merge-run', '--preview-id', fresh['preview_id'])
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertEqual(len(list(Path(fresh['destination']).glob('*.png'))), 3)

    def test_failed_merge_cleanup_preserves_a_replaced_copy_and_retries_with_a_new_preview(self):
        import preparation_v33

        prepare = lambda: self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
        save = preparation_v33.durable_json
        remove = preparation_v33.remove_file_verified

        def fail_before_publication(path, value):
            if path.name == 'merge-publication.json':
                raise OSError('synthetic publication failure')
            return save(path, value)

        for replace in (False, True):
            with self.subTest(replace=replace):
                plan = prepare()
                stage = self.output / ('.building-' + plan['task_id'])
                expected = []

                def remove_copy(path, row):
                    if replace and not expected:
                        foreign = self.base / 'synchronized copy.png'
                        foreign.write_bytes(path.read_bytes())
                        distinct = foreign.stat().st_ino
                        self.assertNotEqual(distinct, row['file_id'][1])
                        foreign.replace(path)
                        expected.append((path, distinct, path.read_bytes()))
                    return remove(path, row)

                with (patch.object(preparation_v33, 'durable_json', side_effect=fail_before_publication),
                      patch.object(preparation_v33, 'remove_file_verified', side_effect=remove_copy)):
                    task = self.preparation.start(plan['preview_id'], background=False)
                self.assertEqual(task['status'], 'prepare-failed', task)
                if replace:
                    path, identity, data = expected[0]
                    self.assertIn(str(stage), task['error'])
                    self.assertEqual((path.stat().st_ino, path.read_bytes()), (identity, data))
                else:
                    self.assertFalse(stage.exists(), task)
        fresh = prepare()
        complete = self.preparation.start(fresh['preview_id'], background=False)
        self.assertTrue(Path(complete['destination']).is_dir(), complete)

    def test_merge_copy_failure_keeps_in_place_content_and_allows_fresh_preview(self):
        changed = b'synthetic synchronized note'
        observed = []
        def inspect(path):
            if path.suffix == '.partial' and not observed:
                path.write_bytes(changed)
                observed.append((path, identity(path)))
            return sha256(path)

        originals = [(path, identity(path), sha256(path)) for folder in self.sources for path in folder.iterdir()]
        with patch('pipeline_v32.sha256', side_effect=inspect):
            failed = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'prepare-failed', failed)
        path, file_id = observed[0]
        self.assertTrue(path.is_file())
        self.assertEqual((identity(path), path.read_bytes()), (file_id, changed))
        self.assertFalse(self.final.exists())
        fresh = self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
        self.assertEqual(self.preparation.start(fresh['preview_id'], background=False)['status'], 'merge-ready')
        self.assertEqual([(identity(p), sha256(p)) for p, _, _ in originals], [(i, d) for _, i, d in originals])
        self.assertEqual(path.read_bytes(), changed)


    def merge_with_cli(self):
        args = [value for root in self.sources for value in ('--folder', root)]
        preview = self.command('merge-preview', *args, '--output-root', self.output)
        task = self.command('merge-run', '--preview-id', preview['preview_id'])
        self.assertEqual(task['status'], 'merge-ready', task)
        return preview, task

    def test_merge_copies_and_opens_when_unreadable_evidence_has_no_known_scope(self):
        broken = self.sessions.file('a' * 32)
        broken.parent.mkdir()
        broken.write_text('{corrupt synthetic old draft', encoding='utf8')
        unchanged = broken.read_bytes()
        originals = {image.name: image.read_bytes() for root in self.sources for image in root.iterdir()}
        preview, task = self.merge_with_cli()
        for result in (preview, task):
            self.assertEqual(result['merge_product'], '')
            self.assertIn(broken.parent.name, result['merge_product_warning'])
            self.assertIn('仍可合并副本', result['merge_product_warning'])
        self.assertEqual(set(preview['merge_unresolved_sources']), set(map(str, self.sources)))
        self.assertEqual({p.name: p.read_bytes() for p in Path(task['destination']).iterdir()}, originals)
        opened = self.command('open', '--root', task['destination'])
        self.assertEqual(opened['product'], '')
        self.assertEqual(len(opened['files']), 2)
        edited = self.command('run', '--session', opened['session_id'], '--only-organize')
        self.assertEqual(edited['status'], 'organized')
        self.assertEqual(broken.read_bytes(), unchanged)
        self.assertEqual({image.name: image.read_bytes() for root in self.sources for image in root.iterdir()}, originals)

    def test_merge_retains_proved_product_only_when_corrupt_draft_is_provably_unrelated(self):
        source = self.sessions.open_root(self.sources[0])
        self.sessions.confirm_product(source['session_id'], 'A1')
        independent = self.base / 'independent photos'
        independent.mkdir()
        Image.new('RGB', (5, 4), 'yellow').save(independent / 'Red.png')
        outside = self.sessions.open_root(independent)
        outside_id = outside['session_id']
        broken = self.sessions.file(outside_id)
        durable_json(broken, {**outside, 'files': None})
        outside_bytes = broken.read_bytes()

        preview, task = self.merge_with_cli()
        self.assertEqual(preview['merge_product'], 'A1')
        self.assertEqual(task['merge_product'], 'A1')
        self.assertNotIn('merge_product_warning', preview)
        self.assertEqual(broken.read_bytes(), outside_bytes)

        related = self.sessions.file(source['session_id'])
        approved = load_json(related)
        durable_json(related, {**approved, 'files': None})
        related_bytes = related.read_bytes()
        preview, task = self.merge_with_cli()
        self.assertEqual(preview['merge_product'], '')
        self.assertEqual(task['merge_product'], '')
        self.assertIn(source['session_id'], preview['merge_product_warning'])
        self.assertNotIn(outside_id, preview['merge_product_warning'])
        self.assertEqual(related.read_bytes(), related_bytes)
        self.assertEqual(broken.read_bytes(), outside_bytes)

    def die_after_publication(self, point):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', EXIT_AFTER_PUBLICATION,
             str(SCRIPTS), str(self.sessions.workspace), self.plan['preview_id'], point],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        self.assertEqual(load_json(self.job / 'task.json')['status'], 'running')
        self.assertTrue(self.final.is_dir())
        return load_json(self.job / 'merge-publication.json')

    def status(self):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'prep-status',
             '--workspace', str(self.sessions.workspace), '--task', self.plan['task_id']],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertIn(result.returncode, {0, 2}, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def pause_rename(self, source):
        workspace = self.base / 'other-workspace'
        task = workspace / 'tasks' / ('v3-' + '5' * 24)
        task.mkdir(parents=True)
        journal = task / 'organize-record.json'
        record = {'root': str(source.parent), 'allowed_roots': [str(source.parent)], 'status': 'prepared',
                  'entries': [{'old': str(source), 'new': str(source.with_name('Red-8.png')), 'temporary': None,
                               'file_id': identity(source), 'size': source.stat().st_size, 'sha256': sha256(source)}]}
        with self.sessions.lock_root(source.parent):
            with self.assertRaisesRegex(OSError, 'Injected organize failure'):
                transition(record, journal, 'new', fault_after=1)
        self.assertFalse(source.exists())
        self.assertTrue(Path(record['entries'][0]['temporary']).is_file())
        return journal

    def recover_rename(self, journal):
        record = load_json(journal)
        with self.sessions.lock_root(record['root']):
            transition(record, journal, 'old')
            record['status'] = 'undone'
            durable_json(journal, record)

    def test_pending_rename_blocks_merge_before_scanning_and_again_at_start(self):
        source = self.sources[0] / 'Red-1.png'
        pending = self.pause_rename(source)
        try:
            with (patch.object(self.preparation, '_scan', wraps=self.preparation._scan) as scan,
                  self.assertRaisesRegex(InputError, pending.parent.name)):
                self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
            scan.assert_not_called()
            with self.assertRaisesRegex(InputError, pending.parent.name):
                self.preparation.start(self.plan['preview_id'], background=False)
            self.assertFalse(self.job.exists())
            self.assertFalse(self.stage.exists())
            self.assertFalse(self.final.exists())
        finally:
            self.recover_rename(pending)
        result = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertEqual(result['image_count'], 2)
        self.assertTrue(source.is_file())

    def test_pending_rename_detected_at_publication_does_not_publish_staged_copies(self):
        source = self.sources[0] / 'Red-1.png'
        verify = self.preparation._verify
        pending = None

        def interrupt_after_final_verify(plan):
            nonlocal pending
            verify(plan)
            if self.stage.is_dir():
                pending = self.pause_rename(source)

        try:
            with patch.object(self.preparation, '_verify', side_effect=interrupt_after_final_verify):
                failed = self.preparation.start(self.plan['preview_id'], background=False)
            self.assertIsNotNone(pending)
            self.assertEqual(failed['status'], 'prepare-failed', failed)
            self.assertIn(pending.parent.name, failed['error'])
            self.assertFalse(self.stage.exists())
            self.assertFalse(self.final.exists())
        finally:
            if pending is not None:
                self.recover_rename(pending)
        self.assertTrue(source.is_file())

    def test_dead_worker_recovers_verified_output_even_if_originals_now_changed(self):
        checkpoint = self.die_after_publication('rename')
        source = self.sources[0] / 'Red-1.png'
        source.write_bytes(b'Independent change after merge publication')
        result = self.status()
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertEqual(result['session_id'], checkpoint['session_id'])
        self.assertEqual(result['merge_product'], 'A1')
        self.assertEqual(result['image_count'], 2)
        self.assertEqual(self.sessions.load(result['session_id'])['product'], 'A1')
        self.assertEqual(sorted(path.name for path in self.final.iterdir()), ['Red-1.png', 'Red-2.png'])
        self.assertNotEqual((self.final / source.name).read_bytes(), source.read_bytes())
        self.assertEqual(self.preparation.start(self.plan['preview_id'], background=False), result)
        self.assertEqual(list(self.output.iterdir()), [self.final])

    def test_missing_report_during_published_copy_recovery_retains_approved_evidence(self):
        checkpoint = self.die_after_publication('rename')
        version = self.plan['merge_catalog_version']
        snapshot = self.sessions.workspace / 'catalogs' / version / 'catalog.json'
        snapshot.rename(self.base / 'offline-report.json')
        result = self.status()
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertIn('报告', result['merge_product_warning'])
        state = self.sessions.load(checkpoint['session_id'])
        self.assertEqual((state['product'], state['catalog_version']), ('', version))
        self.assertEqual(state['product_proof']['confirmed_product'], 'A1')
        self.assertEqual(state['product_proof']['confirmed_catalog_version'], version)
        self.assertEqual(self.preparation.start(self.plan['preview_id'], background=False), result)
        with self.assertRaises(InputError):
            self.preparation.pipeline.exports.prepare(state['session_id'], 'images', slots=['MAIN'], output_root=self.output)

    def test_death_after_creating_the_draft_does_not_create_a_second_session(self):
        checkpoint = self.die_after_publication('draft')
        drafts = list(self.sessions.session_paths())
        self.assertEqual(drafts, [self.sessions.file(checkpoint['session_id'])])
        result = self.status()
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertEqual(result['session_id'], checkpoint['session_id'])
        self.assertEqual(list(self.sessions.session_paths()), drafts)

    def test_dead_worker_preserves_modified_inventory_without_claiming_it(self):
        checkpoint = self.die_after_publication('rename')
        other = self.final / 'independent.txt'
        other.write_text('unrelated extra', encoding='utf8')
        result = self.status()
        self.assertEqual(result['status'], 'prepare-failed', result)
        self.assertIn(str(self.final), result['error'])
        self.assertTrue(other.is_file())
        self.assertFalse(self.sessions.file(checkpoint['session_id']).exists())

    def test_an_unrelated_file_in_the_published_directory_is_preserved(self):
        other = self.final / 'independent.txt'

        def fail_after_publication(*args, **kwargs):
            other.write_text('unrelated extra', encoding='utf8')
            raise OSError('synthetic failure opening published copies')

        with patch.object(self.sessions, 'open_root', side_effect=fail_after_publication):
            result = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'prepare-failed', result)
        self.assertIn(str(self.final), result['error'])
        self.assertEqual(other.read_text(encoding='utf8'), 'unrelated extra')
        self.assertTrue((self.final / 'Red-1.png').is_file())
        self.assertFalse(self.stage.exists())

    def test_published_directory_can_finalize_after_a_transient_error(self):
        with patch.object(self.sessions, 'open_root', side_effect=PermissionError('synthetic share violation')):
            failed = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'prepare-failed')
        checkpoint = load_json(self.job / 'merge-publication.json')
        copied = {file.name: (file.stat().st_ino, sha256(file)) for file in self.final.iterdir()}
        result = self.status()
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertNotIn('error', result)
        self.assertEqual(result['merge_product'], 'A1')
        self.assertEqual(result['session_id'], checkpoint['session_id'])
        self.assertEqual(self.preparation.start(self.plan['preview_id'], background=False), result)
        self.assertEqual(copied, {file.name: (file.stat().st_ino, sha256(file)) for file in self.final.iterdir()})

    @unittest.skipUnless(os.name == 'nt', 'requires Windows replacement sharing modes')
    def test_live_process_recovers_a_published_merge_after_terminal_journal_unlock(self):
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            accepted = self.preparation.start(self.plan['preview_id'])
        self.assertEqual(self.status()['status'], 'queued')
        finish = self.preparation._finish_merge
        journal = self.job / 'task.json'
        with ExitStack() as handles:
            def lock_after_publishing(*args):
                result = finish(*args)
                handles.enter_context(journal.open('rb'))
                self.assertEqual(self.status()['status'], 'running')
                return result

            with patch.object(self.preparation, '_finish_merge', side_effect=lock_after_publishing):
                with self.assertRaises(PermissionError):
                    workers[0].run()
            self.assertEqual(load_json(journal)['status'], 'running')
            self.assertEqual(load_json(journal)['worker_pid'], os.getpid())
            copied = {file.name: (file.stat().st_ino, sha256(file)) for file in self.final.iterdir()}
        result = self.status()
        self.assertEqual(result['status'], 'merge-ready', result)
        self.assertEqual(result['session_id'], load_json(self.job / 'merge-publication.json')['session_id'])
        self.assertEqual(self.preparation.start(self.plan['preview_id'], background=False), result)
        self.assertEqual(copied, {file.name: (file.stat().st_ino, sha256(file)) for file in self.final.iterdir()})
        self.assertNotIn('prep:' + accepted['task_id'], self.sessions.busy)

    @unittest.skipUnless(os.name == 'nt', 'requires Windows replacement sharing modes')
    def test_live_process_can_start_fresh_after_suffix_rollback_and_terminal_journal_unlock(self):
        root = self.sources[0]
        original = root / 'Red-1.png'
        before = sha256(original)
        choice = self.preparation.prepare('suffix', root=root, suffix='-copy')
        journal = self.preparation.task_dir(choice['task_id']) / 'task.json'
        sync = self.preparation._sync_paths
        with ExitStack() as handles:
            def lock_after_sync(*args):
                result = sync(*args)
                handles.enter_context(journal.open('rb'))
                return result

            with patch.object(self.preparation, '_sync_paths', side_effect=lock_after_sync):
                with self.assertRaises(PermissionError):
                    self.preparation.start(choice['preview_id'], background=False)
        self.assertEqual(load_json(journal)['status'], 'running')
        reopened = Preparation(Sessions(self.sessions.workspace), self.preparation.pipeline)
        result = reopened.task(choice['task_id'])
        self.assertEqual(result['status'], 'prepare-failed', result)
        self.assertNotIn('recovery_status', result)
        self.assertEqual(sha256(original), before)
        fresh = self.preparation.prepare('suffix', root=root, suffix='-copy')
        self.assertEqual(self.preparation.start(fresh['preview_id'], background=False)['status'], 'renamed')

    def test_suffix_fixes_the_physical_source_directory_through_rename_and_undo(self):
        from contextlib import contextmanager
        from picture_move import hold_directory

        root = self.sources[0]
        sid = self.sessions.open_root(root)['session_id']
        source = root / 'Red-1.png'
        proof = identity(source), sha256(source)
        active = []

        @contextmanager
        def directory_lease(path, file_id, *args):
            with hold_directory(path, file_id, *args):
                active.append((path, file_id))
                try:
                    yield
                finally:
                    active.pop()

        def expect_lease(method):
            def checked(*args, **kwargs):
                self.assertIn((root, identity(root)), active)
                return method(*args, **kwargs)
            return checked

        with (patch('preparation_v33.hold_directory', side_effect=directory_lease),
              patch.object(self.preparation, '_scan', side_effect=expect_lease(self.preparation._scan)),
              patch.object(self.preparation, '_verify', side_effect=expect_lease(self.preparation._verify)),
              patch.object(self.preparation, '_sync_paths', side_effect=expect_lease(self.preparation._sync_paths))):
            plan = self.preparation.prepare('suffix', root=root, session_id=sid)
            self.assertEqual(plan['suffix_root_id'], identity(root))
            parked = root.rename(self.base / 'parked-originals')
            root.mkdir()
            try:
                with self.assertRaisesRegex(InputError, '后缀改名源目录已变化'):
                    self.preparation.start(plan['preview_id'], background=False)
                self.assertEqual(list(root.iterdir()), [])
                self.assertFalse(self.preparation.task_dir(plan['task_id']).exists())
            finally:
                root.rmdir()
                parked.rename(root)
            performed = self.preparation.start(plan['preview_id'], background=False)
            self.assertEqual(performed['status'], 'renamed', performed)
            self.assertEqual(load_json(Path(performed['rename_record']))['suffix_root_id'], plan['suffix_root_id'])
            self.assertEqual(self.preparation.undo(performed['task_id'])['status'], 'undone')
        self.assertEqual((identity(source), sha256(source)), proof)

    def test_suffix_requires_a_new_preview_but_an_old_record_can_still_restore_its_originals(self):
        root = self.sources[0]
        photo = root / 'Red-1.png'
        plan = self.command('suffix-preview', '--root', root)
        unbound = dict(plan)
        unbound.pop('suffix_root_id')
        preview_file = self.preparation.plans / (plan['preview_id'] + '.json')
        durable_json(preview_file, unbound)
        refusal = self.command('suffix-run', '--preview-id', plan['preview_id'], expect=2)
        self.assertIn('缺少源目录身份', refusal['error'])
        self.assertTrue(photo.is_file())
        self.assertFalse(self.preparation.task_dir(plan['task_id']).exists())

        durable_json(preview_file, plan)
        done = self.command('suffix-run', '--preview-id', plan['preview_id'])
        self.assertEqual(done['status'], 'renamed')
        record_path = Path(done['rename_record'])
        record = load_json(record_path)
        record.pop('suffix_root_id')
        durable_json(record_path, record)
        durable_json(record_path.with_name('plan.json'), unbound)
        self.assertEqual(self.command('prep-undo', '--task', done['task_id'])['status'], 'undone')
        self.assertTrue(photo.is_file())
        self.assertEqual(self.command('prep-undo', '--task', done['task_id'])['status'], 'undone')

    def test_suffix_rejects_first_move_preflight_without_blocking_new_batches(self):
        root = self.sources[0]
        source = root / 'Red-1.png'
        sid = self.sessions.open_root(root)['session_id']
        draft = self.sessions.file(sid)
        before_draft = draft.read_bytes()
        plan = self.command('suffix-preview', '--root', root)

        def editor_saves_before_first_move(path, record):
            durable_json(path, record)
            if path.name == 'rename-record.json' and record['status'] == 'prepared':
                Image.new('RGB', (5, 4), 'green').save(source)

        original_sha = sha256(source)
        with patch('preparation_v33.durable_json', side_effect=editor_saves_before_first_move):
            failed = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'prepare-failed')
        self.assertNotIn('recovery_status', failed)
        self.assertNotEqual(sha256(source), original_sha)
        self.assertEqual(draft.read_bytes(), before_draft)
        self.assertEqual(list(root.iterdir()), [source])
        record = self.preparation.task_dir(plan['task_id']) / 'rename-record.json'
        self.assertEqual(load_json(record)['status'], 'prepared')

        edited_sha = sha256(source)
        fresh = self.command('suffix-preview', '--root', root)
        renamed = self.command('suffix-run', '--preview-id', fresh['preview_id'])
        self.assertEqual(renamed['status'], 'renamed')
        self.assertEqual(sha256(root / 'Red-1-.png'), edited_sha)
        self.assertEqual(self.command('prep-undo', '--task', fresh['task_id'])['status'], 'undone')
        self.assertEqual(sha256(source), edited_sha)

    @unittest.skipUnless(os.name == 'nt', 'requires Windows case aliases')
    def test_suffix_requires_original_relative_case_after_preview(self):
        for boundary, root in zip(('file', 'subdirectory'), self.sources):
            with self.subTest(boundary=boundary):
                source, = root.iterdir()
                folder = root / 'Camera'
                folder.mkdir()
                source = source.rename(folder / source.name)
                source_id = identity(source)
                preview = self.preparation.prepare('suffix', root=root)
                edited = source if boundary == 'file' else folder
                staged = edited.rename(edited.with_name('case-change-fixture'))
                changed = staged.rename(edited.with_name(edited.name.swapcase()))
                actual = changed if boundary == 'file' else changed / source.name
                self.assertEqual(identity(actual), source_id)

                with self.assertRaisesRegex(InputError, '名称大小写已变化'):
                    self.preparation.start(preview['preview_id'], background=False)
                self.assertFalse(self.preparation.task_dir(preview['task_id']).exists())

                fresh = self.preparation.prepare('suffix', root=root)
                task = self.preparation.start(fresh['preview_id'], background=False)
                self.assertEqual(task['status'], 'renamed')
                self.assertEqual(self.preparation.undo(task['task_id'])['status'], 'undone')
                self.assertEqual([str(path) for path in actual.parent.iterdir()], [str(actual)])
                self.assertEqual(identity(actual), source_id)

    @unittest.skipUnless(os.name == 'nt', 'requires Windows case aliases')
    def test_suffix_checks_case_again_before_the_first_file_move(self):
        root = self.sources[0]
        source, = root.iterdir()
        source_id = identity(source)
        preview = self.preparation.prepare('suffix', root=root)
        edited = source.with_name(source.name.swapcase())

        def editor_saves_after_the_intent(path, record):
            durable_json(path, record)
            if path.name == 'rename-record.json' and record['status'] == 'prepared':
                stage = source.rename(source.with_name('case-change-fixture'))
                stage.rename(edited)

        with patch('preparation_v33.durable_json', side_effect=editor_saves_after_the_intent):
            failed = self.preparation.start(preview['preview_id'], background=False)
        self.assertEqual(failed['status'], 'prepare-failed')
        self.assertIn('名称大小写已变化', failed['error'])
        self.assertNotIn('recovery_status', failed)
        self.assertEqual([path.name for path in root.iterdir()], [edited.name])
        self.assertEqual(identity(edited), source_id)

    def test_suffix_undo_requires_its_own_frozen_record_in_every_state(self):
        plans = [self.preparation.prepare('suffix', root=root) for root in self.sources]
        for plan in plans:
            self.assertEqual(self.preparation.start(plan['preview_id'], background=False)['status'], 'renamed')
        own, other = [self.preparation.task_dir(plan['task_id']) / 'rename-record.json' for plan in plans]
        files = [next(root.glob('*.png')) for root in self.sources]
        originals = [(identity(path), sha256(path)) for path in files]
        saved, foreign = load_json(own), load_json(other)
        journal = own.with_name('task.json')
        before = journal.read_bytes()
        for status in ('applied', 'moving', 'needs-recovery', 'undone'):
            with self.subTest(status=status):
                # Simulate a restore from a neighboring historical batch without a job-id field.
                misplaced = {k: v for k, v in foreign.items() if k != 'task_id'}
                own.write_text(json.dumps(dict(misplaced, status=status)), encoding='utf8')
                with self.assertRaisesRegex(InputError, '确认清单不一致'):
                    self.preparation.undo(plans[0]['task_id'])
                self.assertEqual([(identity(path), sha256(path)) for path in files], originals)
                self.assertEqual(journal.read_bytes(), before)
        saved.pop('task_id', None)
        own.write_text(json.dumps(saved), encoding='utf8')
        self.assertEqual(self.preparation.undo(plans[0]['task_id'])['status'], 'undone')
        self.assertEqual(self.preparation.undo(plans[0]['task_id'])['status'], 'undone')
        own.write_text(json.dumps(dict(foreign, status='undone')), encoding='utf8')
        with self.assertRaisesRegex(InputError, '确认清单不一致'):
            self.preparation.undo(plans[0]['task_id'])
        self.assertEqual((identity(files[1]), sha256(files[1])), originals[1])

    def test_prep_undo_releases_old_unstaged_failure_but_preserves_real_recovery(self):
        for staged, root in zip((False, True), self.sources):
            with self.subTest(staged=staged):
                original, = root.glob('*.png')
                plan = self.command('suffix-preview', '--root', root)
                job = self.preparation.task_dir(plan['task_id'])
                record_file = job / 'rename-record.json'

                def frozen_failure(path, record):
                    durable_json(path, record)
                    if path == record_file and record['status'] == 'prepared':
                        if staged:
                            with self.assertRaisesRegex(OSError, 'Injected'):
                                transition(record, path, 'new', fault_after=1)
                            Path(record['entries'][0]['temporary']).rename(self.base / 'displaced-original.png')
                        Image.new('RGB', (5, 4), 'green').save(original)
                        record.update(status='needs-recovery', error='original changed', recovery_error='original changed')
                        durable_json(path, record)
                        raise OSError('original changed')

                with patch('preparation_v33.durable_json', side_effect=frozen_failure):
                    failed = self.preparation.start(plan['preview_id'], background=False)
                self.assertEqual(failed['recovery_status'], 'needs-recovery')
                self.assertEqual(self.command('suffix-preview', '--root', root, expect=2)['status'], 'failed')
                changed = identity(original), sha256(original)
                if staged:
                    self.assertEqual(self.command('prep-undo', '--task', plan['task_id'], expect=2)['status'], 'failed')
                    self.assertEqual(self.command('suffix-preview', '--root', root, expect=2)['status'], 'failed')
                else:
                    undone = self.command('prep-undo', '--task', plan['task_id'])
                    self.assertEqual((undone['status'], undone['affected_session_ids']), ('undone', []))
                    self.assertEqual(self.command('suffix-preview', '--root', root)['mode'], 'suffix')
                self.assertEqual((identity(original), sha256(original)), changed)

    def test_suffix_undo_reports_active_moves_then_allows_recovery_after_process_exit(self):
        worker = '''
import os
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from pipeline_v3 import transition
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions

def exit_at_checkpoint():
    Path(sys.argv[4]).touch()
    sys.stdin.readline()
    os._exit(73)

def interrupt(record, journal, destination):
    try:
        transition(record, journal, destination, fault_after=1 if sys.argv[5] == 'staged' else None)
    except OSError as exc:
        if str(exc) != 'Injected organize failure':
            raise
    exit_at_checkpoint()

sync_paths = Preparation._sync_paths
def interrupt_after_draft(preparation, rows, destination, session_ids):
    sync_paths(preparation, rows, destination, session_ids)
    exit_at_checkpoint()

sessions = Sessions(sys.argv[2])
if sys.argv[5] == 'after-draft':
    interruption = patch.object(Preparation, '_sync_paths', interrupt_after_draft)
else:
    interruption = patch('preparation_v33.transition', interrupt)
with interruption:
    Preparation(sessions, Pipeline(sessions)).undo(sys.argv[3])
raise AssertionError('suffix undo did not start')
'''
        synced = self.base / 'A1 synced draft source'
        synced.mkdir()
        Image.new('RGB', (5, 4), 'red').save(synced / 'Red-3.png')
        for root, point in zip([*self.sources, synced], ('staged', 'renamed', 'after-draft')):
            with self.subTest(point=point):
                original, = root.glob('*.png')
                before = identity(original), sha256(original)
                sid = self.sessions.open_root(root)['session_id']
                preview = self.preparation.prepare('suffix', root=root, suffix='-copy', session_id=sid)
                task = self.preparation.start(preview['preview_id'], background=False)
                self.assertEqual(task['status'], 'renamed')
                draft = self.sessions.file(sid)
                revision = load_json(draft)['revision']
                directory = self.preparation.task_dir(task['task_id'])
                record = directory / 'rename-record.json'
                journal = directory / 'task.json'
                ready = self.base / (point + '-ready')
                companion = Preparation(Sessions(self.sessions.workspace), self.preparation.pipeline)
                with subprocess.Popen(
                    [sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS), str(self.sessions.workspace),
                     task['task_id'], str(ready), point],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                ) as process:
                    try:
                        deadline = time.monotonic() + 10
                        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                            time.sleep(.025)
                        self.assertTrue(ready.exists())
                        saved = load_json(record)
                        self.assertEqual(saved['status'], 'moving')
                        if point == 'staged':
                            self.assertTrue(Path(saved['entries'][0]['temporary']).is_file())
                            self.assertFalse(original.exists())
                        else:
                            self.assertEqual((identity(original), sha256(original)), before)
                        self.assertEqual(companion.task(task['task_id'])['status'], 'running')
                        self.assertEqual(load_json(journal), task)
                    finally:
                        stdout, stderr = process.communicate(input='\n', timeout=15)
                    self.assertEqual(process.returncode, 73, stdout + stderr)

                interrupted = companion.task(task['task_id'])
                self.assertEqual((interrupted['status'], interrupted['recovery_status']),
                                 ('prepare-failed', 'needs-recovery'))
                self.assertEqual(load_json(journal), interrupted)
                if point == 'after-draft':
                    self.assertEqual(load_json(draft)['revision'], revision + 1)
                    self.assertEqual(load_json(draft)['files'][0]['source_path'], str(original))
                    synced_draft = (identity(draft), draft.stat().st_mtime_ns, draft.read_bytes())
                with self.assertRaisesRegex(InputError, task['task_id']):
                    self.preparation.prepare('suffix', root=root)
                result = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'prep-undo',
                     '--workspace', str(self.sessions.workspace), '--task', task['task_id']],
                    capture_output=True, text=True, encoding='utf-8', timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                undone = json.loads(result.stdout)
                self.assertEqual((undone['status'], undone['recovery_status']), ('undone', None))
                self.assertNotIn('error', undone)
                self.assertEqual(undone['affected_session_ids'], [sid])
                self.assertEqual(companion.task(task['task_id']), undone)
                self.assertEqual((identity(original), sha256(original)), before)
                restored = self.sessions.load(sid)
                self.assertEqual(restored['files'][0]['source_path'], str(original))
                self.assertEqual(restored['revision'], revision + 1)
                if point == 'after-draft':
                    self.assertEqual((identity(draft), draft.stat().st_mtime_ns, draft.read_bytes()), synced_draft)
                self.assertEqual(list(root.iterdir()), [original])

    def test_stage_failure_preserves_unknown_contents(self):
        other = self.stage / 'independent.txt'
        verify = self.preparation._verify

        def add_foreign_file_before_publication(plan):
            verify(plan)
            if self.stage.is_dir():
                other.write_text('unrelated extra', encoding='utf8')

        with patch.object(self.preparation, '_verify', side_effect=add_foreign_file_before_publication):
            result = self.preparation.start(self.plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'prepare-failed', result)
        self.assertIn(str(self.stage), result['error'])
        self.assertEqual(other.read_text(encoding='utf8'), 'unrelated extra')
        self.assertFalse(self.final.exists())

    def test_applied_suffix_recovers_as_renamed_after_process_exit(self):
        root = self.sources[0]
        original = root / 'Red-1.png'
        fingerprint = identity(original), sha256(original)
        state = self.sessions.open_root(root)
        sid = state['session_id']
        plan = self.preparation.prepare('suffix', root=root, suffix='-copy', session_id=sid)
        worker = """
import os
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from pipeline_v34 import Pipeline
import preparation_v33
from session_v34 import Sessions
sessions = Sessions(sys.argv[2])
save = preparation_v33.durable_json
def exit_before_task(path, value):
    if path.name == 'task.json' and value['status'] == 'renamed':
        os._exit(73)
    return save(path, value)
with patch.object(preparation_v33, 'durable_json', exit_before_task):
    preparation_v33.Preparation(sessions, Pipeline(sessions)).start(sys.argv[3], background=False)
raise AssertionError('did not reach suffix task completion')
"""
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', worker, str(SCRIPTS),
                                str(self.sessions.workspace), plan['preview_id']],
                               capture_output=True, text=True, encoding='utf8', timeout=20)
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        job = self.preparation.task_dir(plan['task_id'])
        self.assertEqual(load_json(job / 'task.json')['status'], 'running')
        self.assertEqual(load_json(job / 'rename-record.json')['status'], 'applied')
        draft = self.sessions.file(sid)
        committed = draft.read_bytes()
        renamed = root / 'Red-1-copy.png'
        self.assertEqual((identity(renamed), sha256(renamed)), fingerprint)
        self.assertEqual(load_json(draft)['files'][0]['source_path'], str(renamed))
        self.assertFalse(original.exists())

        cli = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'prep-status',
                              '--task', plan['task_id'], '--workspace', str(self.sessions.workspace)],
                             capture_output=True, text=True, encoding='utf8', timeout=20)
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        recovered = json.loads(cli.stdout)
        self.assertEqual(recovered['status'], 'renamed', recovered)
        self.assertEqual((recovered['progress'], recovered['image_count'], recovered['affected_session_ids']), (1, 1, [sid]))
        self.assertNotIn('recovery_status', recovered)
        self.assertEqual(self.preparation.start(plan['preview_id'], background=False), recovered)
        self.assertEqual(draft.read_bytes(), committed)
        self.assertEqual((identity(renamed), sha256(renamed)), fingerprint)
        self.assertFalse(original.exists())

    def test_merge_avoids_collisions_between_long_valid_filenames(self):
        name = 'Red-' + 'a' * 246 + '.png'
        self.assertEqual(len(name), 254)
        for index, folder in enumerate(self.sources, 1):
            (folder / f'Red-{index}.png').rename(folder / name)
        plan = self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
        destinations = [Path(row['destination']) for row in plan['rows']]
        self.assertEqual(destinations[0].name, name)
        self.assertEqual({len(path.name) for path in destinations}, {254, 255})
        self.assertTrue(destinations[1].name.endswith('-2.png'))
        finished = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(finished['status'], 'merge-ready', finished)
        for destination, source in zip(destinations, self.sources):
            self.assertEqual(sha256(destination), sha256(source / name))

    def test_merge_preserves_long_valid_filenames(self):
        original = self.sources[0] / 'Red-1.png'
        source = original.with_name('Red-' + 'a' * 240 + '.png')
        self.assertEqual(len(source.name), 248)
        original.rename(source)
        plan = self.preparation.prepare('merge', sources=self.sources, output_root=self.output)
        result = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'merge-ready', result)
        folder = Path(plan['destination'])
        self.assertEqual(sha256(folder / source.name), sha256(source))
        self.assertEqual({path.name for path in folder.iterdir()}, {source.name, 'Red-2.png'})

    def test_copy_does_not_unlink_a_competing_partial_it_failed_to_create(self):
        source = self.sources[0] / 'Red-1.png'
        destination = self.output / 'delivery.png'
        partial = self.output / 'delivery.png.partial'
        expected = {'size': source.stat().st_size, 'sha256': sha256(source)}
        real_open = Path.open

        def create_competing_file(path, mode='r', *args, **kwargs):
            if path == partial and mode == 'xb':
                path.write_bytes(b'competitor')
            return real_open(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', create_competing_file), self.assertRaises(FileExistsError):
            copy_verified(source, destination, expected)
        self.assertEqual(partial.read_bytes(), b'competitor')
        self.assertFalse(destination.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows rename must reject a destination created after preflight')
    def test_copy_preserves_destination_created_at_windows_rename(self):
        source = self.sources[0] / 'Red-1.png'
        destination = self.output / 'delivery.png'
        partial = self.output / 'delivery.png.partial'
        expected = {'size': source.stat().st_size, 'sha256': sha256(source)}
        real_rename = Path.rename

        def create_competing_file(path, target):
            if path == partial and target == destination:
                destination.write_bytes(b'competitor')
            return real_rename(path, target)

        with patch.object(Path, 'rename', create_competing_file), self.assertRaises(FileExistsError):
            copy_verified(source, destination, expected)
        self.assertEqual(destination.read_bytes(), b'competitor')
        self.assertFalse(partial.exists())


if __name__ == '__main__':
    unittest.main()
