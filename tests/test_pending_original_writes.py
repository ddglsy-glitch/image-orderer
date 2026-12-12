"""Paused original-file transactions protect their paths across workflows."""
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

from image_validation import LEGACY_ERROR
from image_zip import InputError, load_json, sha256
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import _move as legacy_move, _transition as legacy_transition, apply_plan, durable_json, undo as legacy_undo
from root_journal import pending_directory
from session_v34 import Sessions


EXIT_AFTER_RENAME = '''
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import pipeline_v3
from pipeline_v34 import Pipeline
from session_v34 import Sessions
move = pipeline_v3.transition
def interrupt(record, path, destination, **kwargs):
    move(record, path, destination, **kwargs)
    if destination == 'new':
        os._exit(73)
if len(sys.argv) > 4 and sys.argv[4] == 'temporary':
    move_picture = pipeline_v3.move_picture_verified
    def exit_after_temporary(source, target, entry):
        result = move_picture(source, target, entry)
        if Path(target).name.startswith('.__glassbox_v3_'):
            os._exit(73)
        return result
    pipeline_v3.move_picture_verified = exit_after_temporary
else:
    pipeline_v3.transition = interrupt
Pipeline(Sessions(sys.argv[2])).start(sys.argv[3], background=False)
raise AssertionError('worker never reached the rename')
'''


class PendingOriginalWriteTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-pending-original-write-')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        state_root = patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.home / 'isolated coordination'))
        state_root.start()
        self.addCleanup(state_root.stop)
        self.root = self.home / 'originals'
        self.root.mkdir()
        self.photo = self.root / 'Red 20.png'
        Image.new('RGB', (5, 4), 'red').save(self.photo)
        self.sessions = Sessions(self.home / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        self.state = self.sessions.open_root(self.root)

    def launcher_environment(self, name, *, isolated=True):
        local_data, temporary = self.home / (name + ' appdata'), self.home / (name + ' temp')
        local_data.mkdir(exist_ok=True)
        temporary.mkdir(exist_ok=True)
        environment = {**os.environ, 'LOCALAPPDATA': str(local_data), 'TEMP': str(temporary), 'TMP': str(temporary)}
        if not isolated:
            environment.pop('IMAGE_ORDERER_TEST_STATE_ROOT')
        return environment

    def test_legacy_recovery_keeps_the_live_temporary_path_across_a_second_interruption(self):
        st = self.photo.stat()
        entry = {'old': self.photo.name, 'new': 'Red-confirmed.png', 'temporary': None,
                 'file_id': [st.st_dev, st.st_ino], 'size': st.st_size, 'sha256': sha256(self.photo)}
        record = {'status': 'prepared', 'root': str(self.root), 'entries': [entry]}
        journal = self.home / 'synthetic-legacy-transition.json'
        with self.assertRaisesRegex(OSError, 'Injected rename failure'):
            legacy_transition(self.root, record, journal, 'new', fault_after=1)
        temporary = load_json(journal)['entries'][0]['temporary']
        self.assertTrue((self.root / temporary).is_file())

        with patch('rename_files._move', side_effect=OSError('synthetic second interruption')):
            with self.assertRaisesRegex(OSError, 'synthetic second interruption'):
                legacy_transition(self.root, load_json(journal), journal, 'old')
        self.assertEqual(load_json(journal)['entries'][0]['temporary'], temporary)
        self.assertTrue((self.root / temporary).is_file())
        legacy_transition(self.root, load_json(journal), journal, 'old')
        self.assertEqual(sha256(self.photo), entry['sha256'])

    def test_legacy_cycles_use_one_complete_intent_and_recover_during_publication(self):
        for interruption in (None, 'stage', 'final'):
            with self.subTest(interruption=interruption):
                root = self.home / ('legacy-' + str(interruption))
                root.mkdir()
                sources = ('Red.png', 'Blue.png', 'Green.png')
                targets = ('RED.png', 'Green.png', 'Blue.png')
                originals = {}
                for name, color in zip(sources, ('red', 'blue', 'green')):
                    path = root / name
                    Image.new('RGB', (5, 4), color).save(path)
                    stat = path.stat()
                    originals[name] = (stat.st_dev, stat.st_ino, sha256(path))
                order = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                         'operation': 'rename-only', 'folder_name': root.name,
                         'files': [{'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)}
                                   for path in root.iterdir()],
                         'renames': [{'source': source, 'target': target} for source, target in zip(sources, targets)]}
                job = self.home / ('job-' + str(interruption))
                journal = job / 'rename-record.json'
                statuses = []
                first_move = True

                def save_record(path, value):
                    if path == journal:
                        statuses.append(value['status'])
                    durable_json(path, value)

                def inspect_first_record(parent, old, new, entry):
                    nonlocal first_move
                    if first_move:
                        first_move = False
                        written = load_json(journal)
                        self.assertEqual(written['status'], 'moving')
                        self.assertTrue(all(row['temporary'] for row in written['entries']))
                    legacy_move(parent, old, new, entry)
                    staged = new.startswith('.__glassbox_')
                    if interruption == ('stage' if staged else 'final'):
                        raise SystemExit('interrupted after a completed move')

                with (patch('rename_files.durable_json', side_effect=save_record),
                      patch('rename_files._move', side_effect=inspect_first_record)):
                    if interruption:
                        with self.assertRaisesRegex(SystemExit, 'completed move'):
                            apply_plan(root, order, job)
                    else:
                        apply_plan(root, order, job)
                self.assertEqual(statuses, ['prepared', 'moving'] if interruption
                                 else ['prepared', 'moving', 'applied'])
                if not interruption:
                    self.assertEqual({p.name: sha256(p) for p in root.iterdir()},
                                     {target: originals[source][2] for source, target in zip(sources, targets)})
                self.assertEqual(legacy_undo(journal)['status'], 'undone')
                self.assertEqual({p.name: (p.stat().st_dev, p.stat().st_ino, sha256(p)) for p in root.iterdir()},
                                 originals)

    def test_interrupted_organize_blocks_new_suffix_and_legacy_and_allows_own_recovery(self):
        sid = self.state['session_id']
        other_draft = self.sessions.open_root(self.root)
        paused = self.pipeline.prepare(sid, 'organize')
        queued = self.pipeline.prepare(sid, 'organize')
        workers = []
        with patch('threading.Thread.start', autospec=True, side_effect=workers.append):
            self.assertEqual(self.pipeline.start(queued['preview_id'])['status'], 'queued')
        self.pipeline._release(queued)
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', EXIT_AFTER_RENAME, str(SCRIPTS),
             str(self.sessions.workspace), paused['preview_id']], capture_output=True, text=True, encoding='utf8',
             check=False, timeout=20,
        )
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        moved = self.root / 'Red-1.png'
        self.assertTrue(moved.is_file())
        self.assertFalse(self.photo.exists())
        interrupted = self.pipeline.task(paused['job_id'])
        self.assertEqual(interrupted['recovery_status'], 'needs-recovery')

        workers[0].run()
        blocked = self.pipeline.task(queued['job_id'])
        self.assertEqual(blocked['status'], 'organize-failed')
        self.assertIn(paused['job_id'], blocked['error'])
        with self.assertRaisesRegex(InputError, paused['job_id']):
            self.preparation.prepare('suffix', root=self.root, suffix='-blocked')
        with self.assertRaisesRegex(InputError, paused['job_id']):
            self.sessions.open_root(self.root)
        with self.assertRaisesRegex(InputError, paused['job_id']):
            self.pipeline.prepare(other_draft['session_id'], 'organize')

        order = {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                 'folder_name': self.root.name, 'operation': 'rename-only',
                 'files': [{'path': moved.name, 'size': moved.stat().st_size, 'sha256': sha256(moved)}],
                 'renames': [{'source': moved.name, 'target': 'elsewhere.png'}]}
        legacy = self.sessions.workspace / 'tasks' / 'legacy-command'
        with self.assertRaisesRegex(InputError, paused['job_id']):
            apply_plan(self.root, order, legacy)
        self.assertFalse(legacy.exists())
        self.assertTrue(moved.is_file())

        self.pipeline.undo(paused['job_id'])
        self.assertTrue(self.photo.is_file())
        self.assertFalse(moved.exists())
        self.assertEqual(self.sessions.open_root(self.root)['files'][0]['source_path'], str(self.photo))
        approved = self.preparation.prepare('suffix', root=self.root, suffix='-ok')
        self.assertEqual(self.preparation.start(approved['preview_id'], background=False)['status'], 'renamed')
        self.assertTrue(self.photo.with_stem(self.photo.stem + '-ok').is_file())

    def test_suffix_cli_skips_unknown_bad_drafts_and_waits_for_known_ones(self):
        other = self.home / 'unrelated originals'
        other.mkdir()
        unrelated = other / 'Blue-1.png'
        Image.new('RGB', (5, 4), 'blue').save(unrelated)
        unrelated_state = self.sessions.open_root(other)
        unrelated_file = self.sessions.file(unrelated_state['session_id'])
        disconnected = self.sessions.open_root(self.root)
        disconnected_id = disconnected['session_id']
        disconnected_file = self.sessions.file(disconnected_id)
        self.sessions.update(disconnected_id, {'revision': disconnected['revision'], 'layout': [
            {**disconnected['files'][0], 'position': 5},
        ]})
        saved_disconnected = disconnected_file.read_bytes()
        damaged = b'{ invalid draft'
        unrelated_file.write_bytes(damaged)
        disconnected_file.write_bytes(damaged)

        def cli(*args, expected=0):
            run = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                 '--workspace', str(self.sessions.workspace), *map(str, args)],
                capture_output=True, text=True, encoding='utf-8', timeout=30,
            )
            self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
            return json.loads(run.stdout)

        plan = cli('suffix-preview', '--root', self.root, '--suffix=-ok')
        self.assertEqual(set(plan['session_revisions']), {self.state['session_id']})
        refused = cli('suffix-preview', '--root', self.root, '--suffix=-ok', '--session', disconnected_id, expected=2)
        self.assertIn(disconnected_id, refused['error'])
        self.assertIn('暂时无法读取草稿', refused['error'])
        known_file = self.sessions.file(self.state['session_id'])
        saved_known = known_file.read_bytes()
        known_file.write_bytes(damaged)
        blocked = cli('suffix-run', '--preview-id', plan['preview_id'], expected=2)
        self.assertIn(self.state['session_id'], blocked['error'])
        self.assertTrue(self.photo.is_file())
        known_file.write_bytes(saved_known)

        complete = cli('suffix-run', '--preview-id', plan['preview_id'])
        self.assertEqual(complete['status'], 'renamed')
        renamed = self.photo.with_stem(self.photo.stem + '-ok')
        self.assertTrue(renamed.is_file())
        self.assertEqual(unrelated_file.read_bytes(), damaged)
        self.assertEqual(disconnected_file.read_bytes(), damaged)
        disconnected_file.write_bytes(saved_disconnected)
        row, = self.sessions.load(disconnected_id)['files']
        self.assertEqual((row['source_path'], row['position']), (str(renamed), 5))

        saved_known = known_file.read_bytes()
        known_file.write_bytes(damaged)
        blocked = cli('prep-undo', '--task', complete['task_id'], expected=2)
        self.assertIn(self.state['session_id'], blocked['error'])
        self.assertTrue(renamed.is_file())
        known_file.write_bytes(saved_known)

        self.assertEqual(cli('prep-undo', '--task', complete['task_id'])['status'], 'undone')
        row, = self.sessions.load(disconnected_id)['files']
        self.assertEqual((row['source_path'], row['position']), (str(self.photo), 5))
        self.assertEqual(unrelated_file.read_bytes(), damaged)
        self.assertTrue(unrelated.is_file())

    def test_suffix_does_not_load_a_disconnected_legacy_draft(self):
        other = self.home / 'unrelated originals'
        other.mkdir()
        disconnected = other / 'Blue-1.png'
        Image.new('RGB', (5, 4), 'blue').save(disconnected)
        legacy = self.sessions.open_root(other)
        legacy['files'][0]['preview_error'] = LEGACY_ERROR
        legacy['files'][0]['supported'] = False
        legacy_path = self.sessions.file(legacy['session_id'])
        durable_json(legacy_path, legacy)
        disconnected.unlink()

        approved = self.preparation.prepare('suffix', root=self.root, suffix='-ok')
        result = self.preparation.start(approved['preview_id'], background=False)
        self.assertEqual(result['status'], 'renamed', result.get('error'))
        self.assertEqual(load_json(legacy_path), legacy)
        current = self.sessions.load(self.state['session_id'])
        self.assertEqual(Path(current['files'][0]['source_path']).name, 'Red 20-ok.png')
        self.assertTrue((self.root / 'Red 20-ok.png').is_file())

    def test_old_draft_rebinds_shared_rename_before_rechecking_legacy_jpeg(self):
        root = self.home / 'Shared JPEGs'
        root.mkdir()
        photo = root / 'Red 79.jpg'
        Image.new('RGB', (5, 4), 'red').save(photo)
        original = photo.read_bytes()
        old = self.sessions.open_root(root)
        row, = old['files']
        row.update(supported=False, preview_error=LEGACY_ERROR, position=3)
        durable_json(self.sessions.file(old['session_id']), old)

        other = self.sessions.open_root(root)
        approved = self.pipeline.prepare(other['session_id'], 'organize')
        result = self.pipeline.start(approved['preview_id'], background=False)
        self.assertEqual(result['status'], 'organized', result.get('error'))
        self.assertFalse(photo.exists())

        reopened = Sessions(self.sessions.workspace).load(old['session_id'])
        recovered, = reopened['files']
        self.assertEqual(recovered['id'], row['id'])
        self.assertEqual(recovered['position'], 3)
        self.assertTrue(recovered['supported'])
        self.assertIsNone(recovered['preview_error'])
        self.assertEqual(Path(recovered['source_path']), root / 'Red-1.jpg')
        self.assertEqual((root / 'Red-1.jpg').read_bytes(), original)
        self.assertEqual(load_json(self.sessions.file(old['session_id']))['files'], reopened['files'])

    def test_legacy_image_recheck_waits_until_an_interrupted_original_is_restored(self):
        kept = self.root / 'Blue-1.png'
        Image.new('RGB', (5, 4), 'blue').save(kept)
        state = self.sessions.open_root(self.root)
        sid = state['session_id']
        rows = [{**row, 'position': None} if row['source_path'] == str(self.photo) else row for row in state['files']]
        self.sessions.update(sid, {'revision': state['revision'], 'layout': rows})
        plan = self.pipeline.prepare(sid, 'organize')
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', EXIT_AFTER_RENAME, str(SCRIPTS),
             str(self.sessions.workspace), plan['preview_id'], 'temporary'],
            capture_output=True, text=True, encoding='utf8', check=False, timeout=20,
        )
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        self.assertFalse(self.photo.exists())
        self.assertTrue(kept.is_file())
        task_dir = self.pipeline.task_path(plan['job_id'])
        receipt = load_json(task_dir / 'organize-record.json')
        moved = Path(next(row['temporary'] for row in receipt['entries'] if row['old'] == str(self.photo)))
        self.assertTrue(moved.is_file())

        def mark_legacy(rows):
            row = next(row for row in rows if row['source_path'] == str(self.photo))
            row.update(supported=False, preview_error=LEGACY_ERROR)

        saved = self.sessions.file(sid)
        draft = load_json(saved)
        mark_legacy(draft['files'])
        durable_json(saved, draft)
        before = saved.read_bytes()
        recorded = load_json(task_dir / 'plan-v3.json')
        mark_legacy(recorded['before']['files'])
        durable_json(task_dir / 'plan-v3.json', recorded)

        opened = self.sessions.load(sid)
        stale = next(row for row in opened['files'] if row['source_path'] == str(self.photo))
        self.assertEqual(stale['preview_error'], LEGACY_ERROR)
        self.assertEqual(saved.read_bytes(), before)
        self.assertEqual(self.pipeline.task(plan['job_id'])['recovery_status'], 'needs-recovery')
        self.pipeline.undo(plan['job_id'])
        self.assertTrue(self.photo.is_file())
        self.assertFalse(moved.exists())
        checked = next(row for row in self.sessions.load(sid)['files'] if row['source_path'] == str(self.photo))
        self.assertTrue(checked['supported'])
        self.assertIsNone(checked['preview_error'])
        self.assertIsNone(checked['position'])

    def test_interrupted_rename_protects_free_name_from_a_second_workspace(self):
        other_image = self.root / 'Blue-1.png'
        Image.new('RGB', (5, 4), 'blue').save(other_image)
        state = self.sessions.open_root(self.root)
        paused = self.pipeline.prepare(state['session_id'], 'organize')
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-c', EXIT_AFTER_RENAME, str(SCRIPTS),
             str(self.sessions.workspace), paused['preview_id'], 'temporary'], capture_output=True, text=True,
            encoding='utf8', check=False, timeout=20, env=self.launcher_environment('worker'),
        )
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        self.assertFalse(self.photo.exists())
        self.assertTrue(other_image.exists())
        record = self.pipeline.task_path(paused['job_id']) / 'organize-record.json'
        self.assertEqual(load_json(record)['status'], 'moving')
        second_workspace = self.home / 'independent workspace'
        order = self.home / 'legacy-order.json'

        def legacy_rename(files, target):
            durable_json(order, {'format': 'glassbox-image-order', 'format_version': 2, 'kind': 'confirmed',
                                 'folder_name': self.root.name, 'operation': 'rename-only',
                                 'files': [{'path': p.name, 'size': p.stat().st_size, 'sha256': sha256(p)} for p in files],
                                 'renames': [{'source': other_image.name, 'target': target}]})
            return subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'), 'rename', '--root', str(self.root),
                 '--workspace', str(second_workspace), '--order', str(order)], capture_output=True, text=True,
                encoding='utf8', check=False, timeout=20, env=self.launcher_environment('CLI'),
            )

        blocked = legacy_rename([other_image], self.photo.name)
        self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
        self.assertIn(str(record), json.loads(blocked.stdout)['error'])
        self.assertFalse(self.photo.exists())
        self.assertTrue(other_image.exists())

        saved = load_json(record)
        record.unlink()
        unavailable = legacy_rename([other_image], self.photo.name)
        self.assertEqual(unavailable.returncode, 2, unavailable.stdout + unavailable.stderr)
        self.assertIn(str(record), json.loads(unavailable.stdout)['error'])
        self.assertFalse(self.photo.exists())
        durable_json(record, saved)

        marker, = pending_directory().glob('*.rename-pending')
        unlink = Path.unlink

        def retain_locked_marker(path, **kwargs):
            if path == marker:
                raise PermissionError('synthetic registry marker sharing violation')
            return unlink(path, **kwargs)

        with patch.object(Path, 'unlink', retain_locked_marker):
            self.pipeline.undo(paused['job_id'])
        self.assertTrue(marker.is_file())
        self.assertTrue(self.photo.is_file())
        finished = legacy_rename([self.photo, other_image], 'Blue-approved.png')
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertFalse(marker.exists())
        self.assertTrue((self.root / 'Blue-approved.png').is_file())

    @unittest.skipUnless(os.name == 'nt', 'Windows shell folders')
    def test_retired_registry_entries_allow_scan_but_unreadable_entries_still_block(self):
        import root_journal as registry

        other = self.home / 'unrelated'
        other.mkdir()
        journal = self.home / 'drop-pending.json'
        rename = self.home / 'rename.json'
        record = dict(root=str(self.root), entries=[], status='moving')
        registrations = (
            ('drop', lambda: registry.track_drop(journal, self.root, 'synthetic'),
             lambda: registry.track_drop(journal, self.root, 'synthetic', finished=True),
             registry.require_no_registered_drops, registry.state_directory() / 'pending-drops-v1'),
            ('rename', lambda: registry.track_rename(rename, record),
             lambda: registry.track_rename(rename, {**record, 'status': 'applied'}),
             registry.require_no_registered_renames, registry.pending_directory()),
        )
        for kind, register, retire, scan, directory in registrations:
            with self.subTest(kind=kind):
                register()
                marker, = directory.glob(f'*.{kind}-pending')
                saved = marker.read_bytes()
                for error in (PermissionError(), FileNotFoundError()):
                    with patch.object(registry, 'load_json', side_effect=error):
                        with self.assertRaisesRegex(InputError, '恢复登记无法核对'):
                            scan(self.sessions.workspace, [other])
                marker.write_bytes(b'{')
                with self.assertRaisesRegex(InputError, '恢复登记无法核对'):
                    scan(self.sessions.workspace, [other])
                marker.write_bytes(saved)

                glob = Path.glob
                def retiring(folder, pattern, **kwargs):
                    listed = list(glob(folder, pattern, **kwargs))
                    if folder == directory and marker in listed:
                        retire()
                        self.assertFalse(marker.exists())
                    return iter(listed)

                with patch.object(Path, 'glob', retiring):
                    scan(self.sessions.workspace, [other])
                self.assertFalse(marker.exists())


    def test_production_registry_paths_ignore_appdata_and_temp_environment(self):
        source = '''
import json
import sys
sys.path.insert(0, sys.argv[1])
from root_journal import active_directory, pending_directory
print(json.dumps([str(pending_directory()), str(active_directory())]))
'''
        paths = []
        for launcher in ('native', 'CLI'):
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', '-c', source, str(SCRIPTS)], capture_output=True, text=True,
                encoding='utf8', check=False, timeout=20, env=self.launcher_environment(launcher, isolated=False),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            paths.append([Path(path) for path in json.loads(result.stdout)])
        self.assertEqual(paths[0], paths[1])
        self.assertEqual(paths[0][0].parent, paths[0][1].parent)
        self.assertFalse(paths[0][0].is_relative_to(self.home))

    def test_live_source_lease_is_shared_by_launchers_with_different_temp(self):
        source = '''
import sys
sys.path.insert(0, sys.argv[1])
from root_journal import transaction
with transaction(sys.argv[2], required=False) as claimed:
    print(claimed)
'''
        with self.sessions.lock_root(self.root):
            result = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', '-c', source, str(SCRIPTS), str(self.root)],
                capture_output=True, text=True, encoding='utf8', check=False, timeout=20,
                env=self.launcher_environment('parallel CLI'),
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'False')
