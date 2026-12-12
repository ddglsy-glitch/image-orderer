"""Synthetic process interruptions and safe replay for external image supplements."""
from contextlib import contextmanager
import json
from os import environ
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(environ.get('IMAGE_ORDERER_TEST_SCRIPTS') or
               Path(__file__).resolve().parents[1] / 'app/scripts').resolve()
sys.path.insert(0, str(SCRIPTS))

from archive_stage import partial_file_identity
import drops_v34
from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
from pipeline_v32 import copy_temporary_name, copy_verified
from rename_files import durable_json
from reorder_review import ReorderRequired
from session_v3 import identity
from session_v34 import Sessions


class DropRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-drop-recovery-')
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(home / 'coordination')))
        self.root = home / 'synthetic product'
        self.external = home / 'synthetic supplement'
        self.root.mkdir()
        self.external.mkdir()
        self.original = self.root / 'Red-1.png'
        self.source = self.external / 'Blue-1.png'
        Image.new('RGB', (4, 4), 'red').save(self.original)
        Image.new('RGB', (4, 4), 'blue').save(self.source)
        self.source_hash = sha256(self.source)
        self.workspace = home / 'workspace'
        self.sessions = Sessions(self.workspace)
        self.state = self.sessions.open_root(self.root)
        self.sid = self.state['session_id']
        self.drops = Drops(self.sessions)
        self.plan = self.drops.preview([str(self.external)], self.sid)
        self.token = self.plan['preview_id']
        self.stage = self.root / ('.glassbox-drop-' + self.token)
        self.final = Path(self.plan['copy_to'])
        self.journal = self.sessions.file(self.sid).parent / 'drop-pending.json'

    def interrupt(self, inject):
        script = """
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import drops_v34
from session_v34 import Sessions
session = Sessions(sys.argv[2])
preview_id = sys.argv[3]
""" + inject + """
drops_v34.Drops(session).apply(preview_id)
"""
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script, str(SCRIPTS),
                                 str(self.workspace), self.token], capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 72, result.stderr.decode(errors='replace'))

    def test_append_uses_preview_directory_identity_for_a_legacy_draft(self):
        draft = self.sessions.file(self.sid)
        old = load_json(draft)
        old.pop('root_file_id')
        durable_json(draft, old)
        preview = self.drops.preview([str(self.external)], self.sid)
        receipt = self.workspace / 'drop-previews-v34' / (preview['preview_id'] + '.json')
        self.assertEqual(load_json(receipt)['folder_file_id'], identity(self.root))
        result = self.drops.apply(preview['preview_id'])
        self.assertEqual(result['session']['root_file_id'], identity(self.root))
        self.assertEqual(self.sessions.load(self.sid)['revision'], old['revision'] + 1)

    def test_append_fails_before_writing_when_its_draft_is_missing(self):
        draft = self.sessions.file(self.sid)
        draft.rename(draft.with_suffix('.saved'))
        with self.assertRaisesRegex(InputError, '无法读取草稿'):
            self.drops.apply(self.token)
        self.assertFalse(draft.exists())
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.stage.exists())
        self.assertFalse(self.final.exists())

    def test_append_checks_the_previewed_root_before_writing(self):
        receipt = self.workspace / 'drop-previews-v34' / (self.token + '.json')
        data = load_json(receipt)
        data['folder_file_id'] = identity(self.external)
        durable_json(receipt, data)
        with self.assertRaisesRegex(InputError, '原图目录已被替换'):
            self.drops.apply(self.token)
        self.assertEqual(self.sessions.load(self.sid)['revision'], self.state['revision'])
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.final.exists())

    def test_legacy_unpinned_append_can_recover_and_accept_a_fresh_preview(self):
        receipt = self.workspace / 'drop-previews-v34' / (self.token + '.json')
        for path, key in ((receipt, 'folder_file_id'), (self.sessions.file(self.sid), 'root_file_id')):
            data = load_json(path)
            data.pop(key)
            durable_json(path, data)
        self.stage.mkdir()
        durable_json(self.journal, {'preview_id': self.token, 'stage': str(self.stage), 'stage_file_id': None})
        self.assertNotIn('drop_recovery_warning', self.sessions.load(self.sid))
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.stage.exists())
        with self.assertRaisesRegex(InputError, '请重新拖入'):
            self.drops.apply(self.token)
        fresh = self.drops.preview([str(self.external)], self.sid)
        self.assertEqual(self.drops.apply(fresh['preview_id'])['added_count'], 1)

    def test_product_only_write_access_keeps_active_copies_out_of_other_scans(self):
        # Even a matching directory name is ordinary source material without its own registration.
        other = self.root / ('.glassbox-drop-' + 'd' * 32)
        other.mkdir()
        photo = other / 'Green-1.png'
        Image.new('RGB', (3, 3), 'green').save(photo)
        mkdir = Path.mkdir

        def parent_acl(path, *args, **kwargs):
            if path.parent == self.root.parent and not path.exists():
                raise PermissionError('synthetic ACL: cannot create a sibling of the product directory')
            return mkdir(path, *args, **kwargs)

        probe = """
import json
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from drops_v34 import Drops
from image_zip import PHOTO_EXT, InputError
from session_v34 import Sessions
from source_scan import recursive_files
root = Path(sys.argv[2])
other = Sessions(sys.argv[3])
inventory = sorted(str(path.relative_to(root)) for path in recursive_files(root, PHOTO_EXT))
preview = Drops(other).preview([str(root)])
try:
    other.open_root(root)
except InputError as error:
    print(json.dumps([inventory, preview['added_count'], str(error)], ensure_ascii=True))
else:
    raise RuntimeError('Opened the product during active copying')
"""
        checked = []
        def during_copy(*args, **kwargs):
            copy_verified(*args, **kwargs)
            self.assertTrue((self.stage / self.source.name).is_file())
            out = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', probe, str(SCRIPTS),
                                  str(self.root), str(self.workspace / 'concurrent')],
                                 capture_output=True, text=True, encoding='utf8', timeout=15)
            self.assertEqual(out.returncode, 0, out.stderr)
            inventory, count, error = json.loads(out.stdout)
            self.assertEqual(set(inventory), {self.original.name, str(photo.relative_to(self.root))})
            self.assertEqual(count, 2)
            self.assertIn('另一个进程', error)
            checked.append(True)

        with patch.object(Path, 'mkdir', parent_acl), patch('drops_v34.copy_verified', side_effect=during_copy):
            result = self.drops.apply(self.token)
            replay = self.drops.apply(self.token)
        self.assertEqual(checked, [True])
        self.assertEqual(result['session']['files'], replay['session']['files'])
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)
        self.assertEqual(sha256(self.source), self.source_hash)
        self.assertFalse(self.stage.exists())
        self.assertFalse(self.journal.exists())

    def test_old_interrupted_sibling_copy_recovers_without_touching_new_stage_name(self):
        # The old worker recorded directory and copy identities, without a stage path.
        old_stage = self.root.parent / self.stage.name
        self.interrupt("""
from unittest.mock import patch
paths = drops_v34._paths_for_copy
save = drops_v34.durable_json
copy = drops_v34.copy_verified
def old_save(path, value):
    return save(path, {k:v for k,v in value.items() if k != 'stage'} if path.name == 'drop-pending.json' else value)
def stop_after_copy(*args, **kwargs):
    copy(*args, **kwargs)
    os._exit(72)
drops_v34.durable_json = old_save
drops_v34._paths_for_copy = lambda sessions, plan: paths(sessions, plan, legacy=True)
drops_v34.copy_verified = stop_after_copy
""")
        self.assertTrue((old_stage / self.source.name).is_file())
        self.assertNotIn('stage', load_json(self.journal))
        self.stage.mkdir()
        foreign = self.stage / 'user-note.txt'
        foreign.write_bytes(b'keep this new occupant')
        self.assertEqual(self.sessions.load(self.sid)['files'], self.state['files'])
        self.assertFalse(old_stage.exists())
        self.assertEqual(foreign.read_bytes(), b'keep this new occupant')
        self.assertFalse(self.journal.exists())
        with self.assertRaisesRegex(InputError, '占用'):
            self.drops.apply(self.token)
        self.stage.rename(self.root / 'user data')
        self.assert_reopen_and_reapply()

    def test_wrong_recorded_stage_is_retained_with_the_recovery_warning(self):
        self.interrupt("""
def stop_before_copy(*args, **kwargs):
    os._exit(72)
drops_v34.copy_verified = stop_before_copy
""")
        journal = load_json(self.journal)
        self.assertEqual(Path(journal['stage']), self.stage)
        foreign = self.root.parent / self.stage.name
        foreign.mkdir()
        note = foreign / 'user-note.txt'
        note.write_bytes(b'keep both directories')
        durable_json(self.journal, {**journal, 'stage': str(foreign)})
        warning = self.sessions.load(self.sid)['drop_recovery_warning']
        self.assertIn('暂存路径与本批不一致', warning)
        self.assertTrue(self.stage.is_dir())
        self.assertEqual(note.read_bytes(), b'keep both directories')
        durable_json(self.journal, journal)
        self.assert_reopen_and_reapply()
        self.assertEqual(note.read_bytes(), b'keep both directories')

    def test_folder_drop_ignores_unrelated_unavailable_history_and_checks_its_own_draft(self):
        from session_v3 import DraftUnavailable

        stale = self.sessions.file(self.sid)
        gone = self.sessions.file('e' * 32)
        glob = Path.glob
        stat = Path.stat

        def listed(directory, pattern, **options):
            if directory == self.sessions.directory and pattern == '*/session.json':
                yield gone  # Removed after the file was listed.
            yield from glob(directory, pattern, **options)

        def inaccessible(path, **options):
            if path in (stale, gone):
                raise PermissionError('synthetic temporary stat failure')
            return stat(path, **options)

        with patch.object(Path, 'glob', listed), patch.object(Path, 'stat', inaccessible):
            opened = self.drops.preview([str(self.external)])
            self.assertEqual((opened['kind'], opened['recent']), ('open', None))
            with self.assertRaisesRegex(DraftUnavailable, '当前目录的草稿'):
                self.drops.preview([str(self.root)])

        latest = self.sessions.open_root(self.root)
        resumed = self.drops.preview([str(self.root)])
        self.assertEqual((resumed['kind'], resumed['recent']['session_id']), ('resume', latest['session_id']))
        file = self.sessions.file(latest['session_id'])
        broken = {**latest, 'files': None}
        durable_json(file, broken)
        with self.assertRaisesRegex(DraftUnavailable, '记录不完整'):
            self.drops.preview([str(self.root)])
        self.assertEqual(self.drops.preview([str(self.external)])['kind'], 'open')
        self.assertEqual(load_json(file), broken)

    def assert_reopen_and_reapply(self):
        reopened = Sessions(self.workspace).load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertNotIn('drop_recovery_warning', reopened)
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.stage.exists())
        self.assertFalse(self.final.exists())
        self.assertEqual(sha256(self.source), self.source_hash)
        self.assertTrue(self.original.is_file())
        first = self.drops.apply(self.token)['session']
        repeated = self.drops.apply(self.token)['session']
        self.assertEqual(first['files'], repeated['files'])
        self.assertEqual(len(first['files']), 2)
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)
        self.assertFalse(self.journal.exists())

    def test_exit_after_mkdir_before_recording_identity(self):
        self.interrupt("""
create = Path.mkdir
def mkdir(path, *args, **kwargs):
    create(path, *args, **kwargs)
    if path.name == '.glassbox-drop-' + preview_id:
        os._exit(72)
Path.mkdir = mkdir
""")
        self.assertIsNone(load_json(self.journal)['stage_file_id'])
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assert_reopen_and_reapply()

    def test_already_copied_external_source_still_checks_for_replacement(self):
        self.drops.apply(self.token)
        duplicate = self.drops.preview([str(self.source)], self.sid)
        self.assertEqual((duplicate['added_count'], duplicate['duplicates']), (0, 1))
        self.assertIsNone(duplicate['copy_to'])
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        self.assertEqual(self.drops.apply(duplicate['preview_id'])['duplicates'], 1)
        self.assertEqual(draft.read_bytes(), before)

        Image.new('RGB', (4, 4), 'green').save(self.source)
        with self.assertRaisesRegex(InputError, '已跳过的外部原图.*重新拖入'):
            self.drops.apply(duplicate['preview_id'])
        with self.assertRaisesRegex(InputError, '原图片缺失或已被替换'):
            self.drops.preview([str(self.source)], self.sid)
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)

    def test_drop_does_not_silently_collapse_distinct_unicode_names(self):
        first = self.external / 'Straße.png'
        second = self.external / 'Strasse.png'
        Image.new('RGB', (4, 4), 'red').save(first)
        Image.new('RGB', (4, 4), 'green').save(second)
        self.assertNotEqual(identity(first), identity(second))
        preview_dir = self.workspace / 'drop-previews-v34'
        before = set(preview_dir.iterdir())

        for inputs in ([str(first), str(second)], [str(self.external)]):
            with self.subTest(inputs=inputs):
                with self.assertRaisesRegex(InputError, '无法区分.*Straße.*Strasse|无法区分.*Strasse.*Straße'):
                    self.drops.preview(inputs)
                self.assertEqual(set(preview_dir.iterdir()), before)

        repeated = self.drops.preview([str(first), str(first)])
        self.assertEqual((repeated['kind'], repeated['added_count']), ('select', 1))

    def test_drop_folder_again_after_suffix_rename_only_copies_new_photo(self):
        existing = self.drops.apply(self.token)['session']['files']
        file_id = identity(self.source)

        def cli(command, *args):
            result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
                                     command, '--workspace', str(self.workspace), *args],
                                    capture_output=True, encoding='utf-8', timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        suffix = cli('suffix-preview', '--root', str(self.external), '--suffix=-7')
        cli('suffix-run', '--preview-id', suffix['preview_id'])
        renamed = self.external / 'Blue-1-7.png'
        self.assertFalse(self.source.exists())
        self.assertEqual(identity(renamed), file_id)
        self.assertEqual(sha256(renamed), self.source_hash)
        new = self.external / 'Red-2.png'
        Image.new('RGB', (4, 4), 'red').save(new)

        drops = Drops(Sessions(self.workspace))
        preview = drops.preview([str(self.external)], self.sid)
        self.assertEqual((preview['duplicates'], preview['added_count']), (1, 1))
        applied = drops.apply(preview['preview_id'])
        self.assertEqual(applied['session']['files'][:len(existing)], existing)
        self.assertEqual({path.name for path in Path(preview['copy_to']).iterdir()}, {new.name})
        self.assertEqual(sha256(Path(preview['copy_to']) / new.name), sha256(new))
        self.assertEqual(drops.apply(preview['preview_id'])['session']['files'], applied['session']['files'])
        repeated = drops.preview([str(self.external)], self.sid)
        self.assertEqual((repeated['duplicates'], repeated['added_count']), (2, 0))
        self.assertEqual(drops.apply(repeated['preview_id'])['session']['files'], applied['session']['files'])

    def test_moved_external_original_does_not_allow_simultaneous_hardlinks(self):
        self.drops.apply(self.token)
        renamed = self.source.rename(self.external / 'Blue-1-7.png')
        new = self.external / 'Red-2.png'
        Image.new('RGB', (4, 4), 'red').save(new)
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        preview = self.drops.preview([str(renamed), str(new)], self.sid)

        self.source.hardlink_to(renamed)
        with self.assertRaisesRegex(InputError, '多条路径指向同一文件'):
            self.drops.preview([str(renamed), str(new)], self.sid)
        with self.assertRaisesRegex(InputError, '已跳过的外部原图.*重新拖入'):
            self.drops.apply(preview['preview_id'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(Path(preview['copy_to']).exists())
        self.source.unlink()

        alias = self.external / 'Blue-1-copy.png'
        alias.hardlink_to(renamed)
        with self.assertRaisesRegex(InputError, '多条路径指向同一文件'):
            self.drops.preview([str(self.external)], self.sid)
        alias.unlink()
        applied = self.drops.apply(preview['preview_id'])
        self.assertEqual((applied['duplicates'], applied['added_count']), (1, 1))

    def test_mixed_drop_rejects_duplicate_with_identical_bytes_but_new_identity(self):
        self.drops.apply(self.token)
        new = self.external / 'Red-2.png'
        Image.new('RGB', (4, 4), 'red').save(new)
        preview = self.drops.preview([str(self.source), str(new)], self.sid)
        self.assertEqual((preview['duplicates'], preview['copy_count']), (1, 1))
        self.assertNotIn('skipped_sources', preview)
        stored = load_json(self.workspace / 'drop-previews-v34' / (preview['preview_id'] + '.json'))
        original_id = identity(self.source)
        self.assertEqual(stored['skipped_sources'], [dict(
            source_path=str(self.source), file_id=original_id,
            size=self.source.stat().st_size, sha256=self.source_hash)])
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()

        original = self.source.rename(self.external / 'held-original')
        self.source.write_bytes(original.read_bytes())
        self.assertNotEqual(identity(self.source), original_id)
        self.assertEqual(sha256(self.source), self.source_hash)

        with patch('drops_v34.copy_verified', side_effect=AssertionError('copied a stale preview')):
            with self.assertRaisesRegex(InputError, '已跳过的外部原图.*重新拖入'):
                self.drops.apply(preview['preview_id'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(Path(preview['copy_to']).exists())
        self.assertFalse(self.journal.exists())

    def test_mixed_folder_checks_skipped_hash_and_current_file_set(self):
        self.drops.apply(self.token)
        new = self.external / 'Red-2.png'
        Image.new('RGB', (4, 4), 'red').save(new)
        preview = self.drops.preview([str(self.external)], self.sid)
        self.assertEqual((preview['duplicates'], preview['copy_count']), (1, 1))
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        original = self.source.read_bytes()
        source_id = identity(self.source)

        Image.new('RGB', (4, 4), (0, 0, 254)).save(self.source)
        self.assertEqual(identity(self.source), source_id)
        self.assertEqual(self.source.stat().st_size, len(original))
        self.assertNotEqual(sha256(self.source), self.source_hash)
        with patch('drops_v34.copy_verified', side_effect=AssertionError('copied a stale preview')):
            with self.assertRaisesRegex(InputError, '已跳过的外部原图.*重新拖入'):
                self.drops.apply(preview['preview_id'])
            self.source.write_bytes(original)
            another = self.external / 'Red-3.png'
            Image.new('RGB', (4, 4), 'pink').save(another)
            with self.assertRaisesRegex(InputError, '拖入目录内容已变化.*重新拖入'):
                self.drops.apply(preview['preview_id'])

        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(Path(preview['copy_to']).exists())
        fresh = self.drops.preview([str(self.external)], self.sid)
        applied = self.drops.apply(fresh['preview_id'])
        self.assertEqual((applied['duplicates'], applied['added_count']), (1, 2))
        self.assertEqual({path.name for path in Path(fresh['copy_to']).iterdir()}, {new.name, another.name})

    def test_legacy_mixed_preview_rechecks_registered_external_original(self):
        self.drops.apply(self.token)
        new = self.external / 'Red-2.png'
        Image.new('RGB', (4, 4), 'red').save(new)
        preview = self.drops.preview([str(self.external)], self.sid)
        plan_file = self.workspace / 'drop-previews-v34' / (preview['preview_id'] + '.json')
        plan = load_json(plan_file)
        del plan['skipped_sources']
        durable_json(plan_file, plan)
        original = self.source.read_bytes()

        Image.new('RGB', (4, 4), 'green').save(self.source)
        with patch('drops_v34.copy_verified', side_effect=AssertionError('copied a stale preview')):
            with self.assertRaisesRegex(InputError, '已跳过的外部原图.*重新拖入'):
                self.drops.apply(preview['preview_id'])

        self.source.write_bytes(original)
        applied = self.drops.apply(preview['preview_id'])
        self.assertEqual((applied['duplicates'], applied['added_count']), (1, 1))
        self.assertEqual(sha256(Path(preview['copy_to']) / new.name), sha256(new))

    def test_skipped_source_change_during_copy_does_not_publish_or_update_draft(self):
        self.drops.apply(self.token)
        new = self.external / 'Red-2.png'
        Image.new('RGB', (4, 4), 'red').save(new)
        preview = self.drops.preview([str(self.external)], self.sid)
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()

        def change_skipped_source(*args, **kwargs):
            copy_verified(*args, **kwargs)
            Image.new('RGB', (4, 4), 'green').save(self.source)

        with patch('drops_v34.copy_verified', side_effect=change_skipped_source):
            with self.assertRaisesRegex(InputError, '已跳过的外部原图.*重新拖入'):
                self.drops.apply(preview['preview_id'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(Path(preview['copy_to']).exists())
        self.assertFalse(self.journal.exists())

    def test_mixed_drop_rechecks_local_addition_after_copying_external_images(self):
        local = self.root / 'Red-2.png'
        Image.new('RGB', (4, 4), 'pink').save(local)
        local_id = identity(local)
        content = local.read_bytes()
        held = local.with_suffix('.held')
        preview = self.drops.preview([str(self.root), str(self.external)], self.sid)
        self.assertEqual((preview['added_count'], preview['copy_count']), (2, 1))
        stage = self.root / ('.glassbox-drop-' + preview['preview_id'])
        final = Path(preview['copy_to'])
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()

        def replace_local_after_external_copy(*args, **kwargs):
            copy_verified(*args, **kwargs)
            self.assertTrue((stage / self.source.name).is_file())
            local.rename(held)
            local.write_bytes(content)
            self.assertNotEqual(identity(local), local_id)

        with patch('drops_v34.copy_verified', side_effect=replace_local_after_external_copy):
            with self.assertRaisesRegex(InputError, '图片缺失或已改动.*Red-2.png'):
                self.drops.apply(preview['preview_id'])
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual(local.read_bytes(), content)
        self.assertEqual(identity(held), local_id)
        self.assertFalse(stage.exists())
        self.assertFalse(final.exists())
        self.assertFalse(self.journal.exists())
        self.assertEqual(sha256(self.source), self.source_hash)

        fresh = self.drops.preview([str(self.root), str(self.external)], self.sid)
        appended = self.drops.apply(fresh['preview_id'])
        self.assertEqual(appended['added_count'], 2)
        local_row = next(row for row in appended['session']['files'] if row['source_path'] == str(local))
        self.assertEqual(local_row['file_id'], identity(local))
        self.assertEqual(sha256(Path(fresh['copy_to']) / self.source.name), self.source_hash)

    def test_second_copy_rejects_same_bytes_from_a_replaced_source(self):
        later = self.external / 'Green-2.png'
        Image.new('RGB', (4, 4), 'green').save(later)
        preview = self.drops.preview([str(self.external)], self.sid)
        stage = self.root / ('.glassbox-drop-' + preview['preview_id'])
        final = Path(preview['copy_to'])
        draft = self.sessions.file(self.sid)
        before = draft.read_bytes()
        later_id = identity(later)
        later_bytes = later.read_bytes()
        held = later.with_suffix('.held')
        open_path = Path.open
        replaced = False

        def replace_before_source_open(path, mode='r', *args, **kwargs):
            nonlocal replaced
            if path == later and mode == 'rb' and (stage / self.source.name).is_file() and not replaced:
                replaced = True
                later.rename(held)
                later.write_bytes(later_bytes)
                self.assertNotEqual(identity(later), later_id)
                self.assertEqual(later.read_bytes(), later_bytes)
            return open_path(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', replace_before_source_open):
            with self.assertRaisesRegex(InputError, '图片缺失或已改动.*Green-2.png'):
                self.drops.apply(preview['preview_id'])
        self.assertTrue(replaced)
        self.assertEqual(draft.read_bytes(), before)
        self.assertFalse(final.exists())
        self.assertFalse(stage.exists())
        self.assertFalse(self.journal.exists())
        self.assertEqual(identity(held), later_id)
        self.assertEqual(later.read_bytes(), later_bytes)

        held.replace(later)
        result = self.drops.apply(preview['preview_id'])
        self.assertEqual(result['added_count'], 2)
        copied = next(row for row in result['session']['files'] if row['source_path'] == str(final / later.name))
        self.assertEqual(copied['drop_origin']['file_id'], later_id)
        self.assertEqual(Path(copied['source_path']).read_bytes(), later_bytes)
        self.assertFalse(self.journal.exists())

    def test_legacy_empty_stage_can_reopen(self):
        self.stage = self.root.parent / ('.glassbox-drop-' + self.token)
        durable_json(self.journal, {'preview_id': self.token})
        self.stage.mkdir()
        self.assert_reopen_and_reapply()

    def test_unmarked_nonempty_stage_is_left_alone(self):
        self.stage = self.root.parent / ('.glassbox-drop-' + self.token)
        durable_json(self.journal, {'preview_id': self.token})
        self.stage.mkdir()
        unexpected = self.stage / 'foreign.txt'
        unexpected.write_bytes(b'leave this alone')
        reopened = self.sessions.load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertIn('补图目录归属无法确认', reopened['drop_recovery_warning'])
        self.assertEqual(unexpected.read_bytes(), b'leave this alone')
        self.assertTrue(self.journal.is_file())

    def test_replaced_owned_stage_is_left_alone(self):
        self.interrupt("""
def stop_copy(*args, **kwargs):
    os._exit(72)
drops_v34.copy_verified = stop_copy
""")
        self.assertIsNotNone(load_json(self.journal)['stage_file_id'])
        previous = self.stage.with_name(self.stage.name + '-original')
        self.stage.rename(previous)
        self.stage.mkdir()
        unexpected = self.stage / self.source.name
        unexpected.write_bytes(self.source.read_bytes())
        reopened = self.sessions.load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertIn('补图目录归属无法确认', reopened['drop_recovery_warning'])
        self.assertEqual(sha256(unexpected), self.source_hash)
        self.assertTrue(previous.is_dir())
        self.assertTrue(self.journal.is_file())

    def test_unknown_stage_content_leaves_the_saved_layout_readable_and_blocks_operations(self):
        from pipeline_v34 import Pipeline
        from preparation_v33 import Preparation
        self.interrupt("""
def stop_copy(*args, **kwargs):
    os._exit(72)
drops_v34.copy_verified = stop_copy
""")
        unknown = self.stage / 'unrelated-note.txt'
        unknown.write_bytes(b'preserve unknown contents')
        saved = self.sessions.file(self.sid).read_bytes()
        resume = self.drops.preview([str(self.root)])
        restored = self.drops.apply(resume['preview_id'], 'resume')['session']
        self.assertEqual(restored['files'], self.state['files'])
        self.assertEqual(restored['revision'], self.state['revision'])
        self.assertIn(str(unknown), restored['drop_recovery_warning'])
        pipeline = Pipeline(self.sessions)
        for action in (
            lambda: self.drops.apply(self.token),
            lambda: pipeline.prepare(self.sid, 'organize'),
            lambda: pipeline.exports.prepare(self.sid, 'images'),
            lambda: Preparation(self.sessions, pipeline).prepare('suffix', root=self.root),
            lambda: self.sessions.update(self.sid, {'revision': restored['revision'], 'layout': restored['files']}),
        ):
            with self.subTest(action=action):
                with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
                    action()
        self.assertEqual(self.sessions.file(self.sid).read_bytes(), saved)
        moved = self.stage.parent / 'preserved-unrelated-note.txt'
        unknown.rename(moved)
        self.assert_reopen_and_reapply()
        self.assertEqual(moved.read_bytes(), b'preserve unknown contents')

    def test_unowned_partial_with_an_expected_filename_is_preserved(self):
        self.interrupt("""
def stop_copy(*args, **kwargs):
    os._exit(72)
drops_v34.copy_verified = stop_copy
""")
        self.assertIsNotNone(load_json(self.journal)['stage_file_id'])
        unrelated = self.stage / (self.source.name + '.partial')
        unrelated.write_bytes(b'independent temp bytes')
        reopened = self.sessions.load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertIn(str(unrelated), reopened['drop_recovery_warning'])
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.apply(self.token)
        self.assertEqual(unrelated.read_bytes(), b'independent temp bytes')
        self.assertTrue(self.journal.is_file())

    def test_exit_after_private_copy_creation_reopens_and_reapplies(self):
        self.interrupt("""
open_path = Path.open
def stop_after_exclusive_open(path, mode='r', *args, **kwargs):
    stream = open_path(path, mode, *args, **kwargs)
    if mode == 'xb' and path.name == 'unpublished' and path.parent.name.startswith('.drop-partial-init-'):
        os._exit(72)
    return stream
Path.open = stop_after_exclusive_open
""")
        self.assertEqual(list(self.stage.iterdir()), [])
        scratch, = self.stage.parent.glob('.drop-partial-init-*')
        self.assertEqual((scratch / 'unpublished').read_bytes(), b'')
        self.assertNotIn(self.source.name, load_json(self.journal)['copy_file_ids'])
        self.assert_reopen_and_reapply()

    def test_foreign_copy_created_after_identity_is_recorded_is_preserved(self):
        self.interrupt("""
from pipeline_v32 import copy_verified
def stop_copy(*args, record_temporary, **kwargs):
    def stop_after_record(temporary, file_id):
        record_temporary(temporary, file_id)
        with temporary.open('xb'):
            pass
        os._exit(72)
    copy_verified(*args, record_temporary=stop_after_record, **kwargs)
drops_v34.copy_verified = stop_copy
""")
        partial = self.stage / (self.source.name + '.partial')
        partial_id = partial_file_identity(partial.lstat())
        self.assertNotEqual(partial_id, load_json(self.journal)['copy_file_ids'][self.source.name])
        resume = self.drops.preview([str(self.root)])
        restored = self.drops.apply(resume['preview_id'], 'resume')['session']
        self.assertEqual(restored['session_id'], self.sid)
        self.assertEqual(restored['files'], self.state['files'])
        self.assertEqual(restored['revision'], self.state['revision'])
        self.assertIn(str(partial), restored['drop_recovery_warning'])
        self.sessions.persist(restored)
        self.assertNotIn('drop_recovery_warning', load_json(self.sessions.file(self.sid)))
        journal_before = self.journal.read_bytes()
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.apply(self.token)
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.preview([str(self.external)], self.sid)
        self.assertEqual(self.journal.read_bytes(), journal_before)
        self.assertEqual(partial_file_identity(partial.lstat()), partial_id)
        self.assertFalse(self.final.exists())

        kept = self.stage.parent / 'held-by-user.partial'
        partial.rename(kept)
        self.assert_reopen_and_reapply()
        self.assertEqual(kept.read_bytes(), b'')

    def test_failed_copy_defers_registered_partial_to_verified_rollback(self):
        partial = self.stage / copy_temporary_name(self.source.name)
        changed = b'synthetic concurrent write'

        def inspect(path):
            if path == partial:
                path.write_bytes(changed)
            return sha256(path)

        with patch('pipeline_v32.sha256', side_effect=inspect):
            with self.assertRaises(InputError):
                self.drops.apply(self.token)
        self.assertTrue(partial.is_file())
        self.assertEqual(partial.read_bytes(), changed)
        self.assertEqual(load_json(self.journal)['copy_file_ids'][self.source.name],
                         partial_file_identity(partial.lstat()))
        self.assertIn('drop_recovery_warning', self.sessions.load(self.sid))
        partial.write_bytes(self.source.read_bytes()[:8])
        self.assert_reopen_and_reapply()


    def test_partial_rollback_requires_the_registered_original_and_its_prefix(self):
        self.interrupt("""
open_path = Path.open
def stop(path, mode='r', *args, **kwargs):
    if mode == 'r+b' and path.name.endswith('.partial'):
        os._exit(72)
    return open_path(path, mode, *args, **kwargs)
Path.open = stop
""")
        partial = self.stage / (self.source.name + '.partial')
        registered = partial_file_identity(partial.lstat())
        original = self.source.read_bytes()
        journal = self.journal.read_bytes()
        draft = self.sessions.file(self.sid).read_bytes()

        def assert_preserved(content):
            partial.write_bytes(content)
            reopened = Sessions(self.workspace).load(self.sid)
            self.assertIn('drop_recovery_warning', reopened)
            self.assertEqual(partial_file_identity(partial.lstat()), registered)
            self.assertEqual(partial.read_bytes(), content)
            self.assertEqual(self.journal.read_bytes(), journal)
            self.assertEqual(self.sessions.file(self.sid).read_bytes(), draft)

        # A valid ID alone cannot establish the provenance of the bytes now in it.
        assert_preserved(b'independent text')
        assert_preserved(original + b'extra')
        parked = self.external / 'parked.png'
        self.source.rename(parked)
        assert_preserved(b'')
        self.source.write_bytes(original)
        self.assertNotEqual(identity(self.source), identity(parked))
        assert_preserved(original[:16])
        self.source.unlink()
        parked.rename(self.source)
        self.source.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        assert_preserved(original[:16])
        self.source.write_bytes(original)
        self.assert_reopen_and_reapply()

    def exercise_linked_partial(self, *, folder):
        target = self.source.rename(self.external / 'original-bytes.bin')
        if folder:
            child = self.external / 'child'
            child.mkdir()
            target = target.rename(child / target.name)
            self.source = child / self.source.name
        try:
            self.source.symlink_to(target)
        except OSError as exc:
            if os.name == 'nt' and exc.winerror == 1314:
                self.skipTest('Windows account cannot create test symlinks')
            raise
        inputs = [self.external if folder else self.source]
        self.plan = self.drops.preview(list(map(str, inputs)), self.sid)
        self.token = self.plan['preview_id']
        self.stage = self.root / ('.glassbox-drop-' + self.token)
        self.final = Path(self.plan['copy_to'])
        self.interrupt("""
open_path = Path.open
def stop(path, mode='r', *args, **kwargs):
    if mode == 'r+b' and path.name.endswith('.partial'):
        os._exit(72)
    return open_path(path, mode, *args, **kwargs)
Path.open = stop
""")
        partial = self.stage / copy_temporary_name(self.source.name)
        prefix = target.read_bytes()[:12]
        partial.write_bytes(prefix)
        proof = partial_file_identity(partial.lstat()), self.journal.read_bytes()
        outside = self.source.parent.parent / 'outside.bin'
        os.link(target, outside)  # Same object, outside the confirmed input.
        different = target.with_name('other.bin')
        different.write_bytes(target.read_bytes())  # Same bytes but a different object.
        for replacement in (outside, different):
            self.source.unlink()
            self.source.symlink_to(replacement)
            reopened = Sessions(self.workspace).load(self.sid)
            self.assertIn('drop_recovery_warning', reopened)
            self.assertEqual((partial_file_identity(partial.lstat()), self.journal.read_bytes()), proof)
            self.assertEqual(partial.read_bytes(), prefix)
        self.source.unlink()
        self.source.symlink_to(target)
        self.assert_reopen_and_reapply()

    def test_partial_copy_from_a_selected_leaf_link_uses_its_real_source(self):
        self.exercise_linked_partial(folder=False)

    def test_partial_copy_from_a_folder_leaf_link_uses_the_confirmed_folder_scope(self):
        self.exercise_linked_partial(folder=True)


    def test_interrupted_partial_is_removed_only_after_recording_its_identity(self):
        self.interrupt("""
open_path = Path.open
def stop_after_publication(path, mode='r', *args, **kwargs):
    if mode == 'r+b' and path.name.endswith('.partial'):
        os._exit(72)
    return open_path(path, mode, *args, **kwargs)
Path.open = stop_after_publication
""")
        partial = self.stage / (self.source.name + '.partial')
        self.assertTrue(partial.is_file())
        self.assertEqual(load_json(self.journal)['copy_file_ids'][self.source.name],
                         partial_file_identity(partial.lstat()))
        self.assertEqual(list(self.stage.parent.glob('.drop-partial-init-*')), [])
        self.assert_reopen_and_reapply()

    def test_copy_failure_does_not_delete_unknown_scratch_contents(self):
        def stop_copy(*args, record_temporary, **kwargs):
            def stop_after_record(temporary, file_id):
                record_temporary(temporary, file_id)
                scratch, = self.stage.parent.glob('.drop-partial-init-*')
                (scratch / 'independent.txt').write_bytes(b'independent note')
                raise OSError('simulated copy interruption')
            return copy_verified(*args, record_temporary=stop_after_record, **kwargs)

        with patch('drops_v34.copy_verified', side_effect=stop_copy):
            with self.assertRaisesRegex(OSError, 'simulated copy interruption'):
                self.drops.apply(self.token)
        scratch, = self.stage.parent.glob('.drop-partial-init-*')
        self.assertEqual(list(scratch.iterdir()), [scratch / 'independent.txt'])
        self.assertEqual((scratch / 'independent.txt').read_bytes(), b'independent note')
        self.assert_reopen_and_reapply()

    def test_existing_two_field_partial_receipt_can_still_recover(self):
        self.interrupt("""
def stop_copy(*args, **kwargs):
    os._exit(72)
drops_v34.copy_verified = stop_copy
""")
        partial = self.stage / (self.source.name + '.partial')
        partial.write_bytes(self.source.read_bytes()[:16])
        journal = load_json(self.journal)
        journal['copy_file_ids'][self.source.name] = identity(partial)
        durable_json(self.journal, journal)
        self.assert_reopen_and_reapply()

    def test_home_open_rebuild_and_selection_require_the_previewed_file(self):
        for mode in ('open', 'resume', 'select'):
            for replace_file in (False, True):
                with self.subTest(mode=mode, replace_file=replace_file):
                    folder = self.root.parent / (mode + str(replace_file))
                    folder.mkdir()
                    photo = folder / 'Red-1.png'
                    Image.new('RGB', (4, 4), 'red').save(photo)
                    old_id, old_hash = identity(photo), sha256(photo)
                    if mode == 'resume':
                        prior = self.sessions.open_root(folder)
                    item = photo if mode == 'select' else folder
                    preview = self.drops.preview([str(item)])
                    self.assertEqual(preview['kind'], mode)
                    if replace_file:
                        photo.rename(self.root.parent / (mode + '-parked.png'))
                    Image.new('RGB', (4, 4), 'blue').save(photo)
                    self.assertEqual(identity(photo) == old_id, not replace_file)
                    self.assertNotEqual(sha256(photo), old_hash)
                    choice = 'new' if mode == 'resume' else None
                    with self.assertRaisesRegex(InputError, '身份或内容已变化'):
                        self.drops.apply(preview['preview_id'], choice)
                    self.assertFalse(self.sessions.file(preview['session_id']).is_file())
                    if mode == 'resume':
                        self.assertEqual(self.sessions.load(prior['session_id'])['files'][0]['sha256'], old_hash)

                    fresh = self.drops.preview([str(item)])
                    review_id = None
                    if mode == 'resume':
                        with self.assertRaises(ReorderRequired) as pending:
                            self.drops.apply(fresh['preview_id'], choice)
                        review = pending.exception.review
                        self.assertEqual(review['changed_files'], [
                            {'file': photo.name, 'content_changed': True, 'identity_changed': replace_file}])
                        self.assertFalse(self.sessions.file(fresh['session_id']).is_file())
                        review_id = review['review_id']
                    opened = self.drops.apply(fresh['preview_id'], choice, review_id)
                    self.assertEqual(opened['session']['files'][0]['sha256'], sha256(photo))

    def test_legacy_resume_preview_recovers_the_existing_draft_without_a_snapshot(self):
        preview = self.drops.preview([str(self.root)])
        path = self.workspace / 'drop-previews-v34' / (preview['preview_id'] + '.json')
        legacy = load_json(path)
        legacy.pop('file_snapshot')
        durable_json(path, legacy)
        with self.assertRaisesRegex(InputError, '缺少图片校验记录'):
            self.drops.apply(preview['preview_id'], 'new')
        resumed = self.drops.apply(preview['preview_id'], 'resume')
        self.assertEqual(resumed['session']['session_id'], self.sid)
        self.assertEqual(resumed['session']['files'], self.state['files'])

    def test_external_drop_avoids_a_collision_between_long_valid_filenames(self):
        name = 'Red-' + 'a' * 246 + '.png'
        local, external = self.root / name, self.external / name
        self.original.rename(local)
        self.source.rename(external)
        draft = self.sessions.open_root(self.root)
        preview = self.drops.preview([str(external)], draft['session_id'])
        renamed, = preview['conflicts']
        self.assertTrue(renamed['name'].endswith('-2.png'))
        self.assertEqual(len(renamed['name']), 255)
        result = self.drops.apply(preview['preview_id'])
        self.assertEqual(result['added_count'], 1)
        copied = Path(preview['copy_to']) / renamed['name']
        self.assertEqual(sha256(copied), sha256(external))
        self.assertNotEqual(sha256(copied), sha256(local))

    def test_interrupted_long_drop_uses_recorded_identity_and_keeps_the_filename(self):
        original = self.source
        self.source = original.with_name('Blue-' + 'a' * 239 + '.png')
        self.assertEqual(len(self.source.name), 248)
        original.rename(self.source)
        self.plan = self.drops.preview([str(self.external)], self.sid)
        self.token = self.plan['preview_id']
        self.stage = self.root / ('.glassbox-drop-' + self.token)
        self.final = Path(self.plan['copy_to'])
        self.interrupt("""
open_path = Path.open
def stop_after_publication(path, mode='r', *args, **kwargs):
    if mode == 'r+b' and path.name.startswith('.copy-') and path.name.endswith('.partial'):
        os._exit(72)
    return open_path(path, mode, *args, **kwargs)
Path.open = stop_after_publication
""")
        partial = self.stage / copy_temporary_name(self.source.name)
        self.assertLess(len(partial.name), len(self.source.name))
        self.assertEqual(load_json(self.journal)['copy_file_ids'][self.source.name],
                         partial_file_identity(partial.lstat()))

        parked = self.stage.parent / 'owned.partial'
        partial.rename(parked)
        partial.write_bytes(b'foreign bytes')
        reopened = Sessions(self.workspace).load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertIn(str(partial), reopened['drop_recovery_warning'])
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.apply(self.token)
        self.assertEqual(partial.read_bytes(), b'foreign bytes')
        partial.unlink()
        parked.rename(partial)
        self.assert_reopen_and_reapply()

    def test_legacy_directory_owner_does_not_establish_partial_file_ownership(self):
        self.stage = self.root.parent / ('.glassbox-drop-' + self.token)
        self.stage.mkdir()
        (self.stage / '.glassbox-drop').write_text(self.token)
        durable_json(self.journal, {'preview_id': self.token})
        unrelated = self.stage / (self.source.name + '.partial')
        unrelated.write_bytes(b'independent temp bytes')
        reopened = self.sessions.load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertIn(str(unrelated), reopened['drop_recovery_warning'])
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.apply(self.token)
        self.assertEqual(unrelated.read_bytes(), b'independent temp bytes')
        self.assertTrue(self.journal.is_file())

    def test_upgrade_recovers_draft_with_stage_identity_but_no_copy_identities(self):
        self.interrupt("""
def stop_copy(*args, **kwargs):
    os._exit(72)
drops_v34.copy_verified = stop_copy
""")
        journal = load_json(self.journal)
        self.assertIsNotNone(journal['stage_file_id'])
        journal.pop('copy_file_ids')
        durable_json(self.journal, journal)
        partial = self.stage / (self.source.name + '.partial')
        partial.write_bytes(b'incomplete bytes from an older copy')

        reopened = Sessions(self.workspace).load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertEqual(reopened['revision'], self.state['revision'])
        self.assertIn(str(partial), reopened['drop_recovery_warning'])
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.apply(self.token)
        self.assertEqual(load_json(self.journal), journal)
        self.assertFalse(self.final.exists())

        kept = self.stage.parent / 'held-upgrade.partial'
        partial.rename(kept)
        self.assert_reopen_and_reapply()
        self.assertEqual(kept.read_bytes(), b'incomplete bytes from an older copy')

    def test_publish_rejects_an_unapproved_picture_without_changing_the_draft(self):
        unrelated = self.stage / 'unapproved.png'

        def insert_foreign_picture(*args, **kwargs):
            copy_verified(*args, **kwargs)
            Image.new('RGB', (4, 4), 'green').save(unrelated)

        with patch('drops_v34.copy_verified', side_effect=insert_foreign_picture):
            with self.assertRaisesRegex(InputError, 'unapproved.png'):
                self.drops.apply(self.token)
        self.assertTrue(self.journal.is_file())
        self.assertFalse(self.final.exists())
        self.assertTrue(unrelated.is_file())
        with Image.open(unrelated) as image:
            self.assertEqual(image.getpixel((0, 0)), (0, 128, 0))
        saved = load_json(self.sessions.file(self.sid))
        self.assertEqual(saved['files'], self.state['files'])
        self.assertEqual(saved['revision'], self.state['revision'])
        self.assertNotIn(self.token, saved.get('drop_receipts', []))

        unrelated.unlink()
        from picture_move import remove_empty_directory_verified
        retired = False

        def already_unlinked_but_still_closing(path, directory_id):
            nonlocal retired
            if path == self.stage and not retired:
                retired = True
                error = OSError('Windows has not yet retired the verified directory entries')
                error.winerror = 145
                raise error
            return remove_empty_directory_verified(path, directory_id)

        with patch('drops_v34.remove_empty_directory_verified', side_effect=already_unlinked_but_still_closing):
            self.assert_reopen_and_reapply()
        self.assertTrue(retired)

    def test_vanished_directory_entry_does_not_block_verified_supplement(self):
        entries = Path.iterdir

        def with_disappeared_entry(path):
            yield from entries(path)
            if path == self.stage:
                yield path / 'synthetic-stale-entry-that-no-longer-exists'

        with patch.object(Path, 'iterdir', with_disappeared_entry):
            result = self.drops.apply(self.token)['session']
        self.assertEqual(len(result['files']), 2)
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)
        self.assertEqual([path.name for path in self.final.iterdir()], [self.source.name])
        self.assertFalse(self.journal.exists())

    def test_transient_windows_rename_trace_must_disappear_before_publication(self):
        temporary = self.stage / 'synthetic-transient-rename-trace'

        def put_trace_in_stage(*args, **kwargs):
            copy_verified(*args, **kwargs)
            temporary.write_bytes(b'only this test creates and removes the trace')

        def retire_trace(_delay):
            temporary.unlink(missing_ok=True)

        with (patch('drops_v34.copy_verified', side_effect=put_trace_in_stage),
              patch('drops_v34.os_name', 'nt'), patch('drops_v34.sleep', side_effect=retire_trace) as wait):
            result = self.drops.apply(self.token)['session']
        self.assertTrue(wait.called)
        self.assertEqual(len(result['files']), 2)
        self.assertEqual([path.name for path in self.final.iterdir()], [self.source.name])
        self.assertFalse(self.journal.exists())

    def test_exit_after_publish_before_session_write_rolls_back(self):
        self.interrupt("""
def stop_persist(state):
    os._exit(72)
session.persist = stop_persist
""")
        self.assertTrue(self.final.is_dir())
        self.assert_reopen_and_reapply()

    def test_published_uncommitted_copy_rechecks_its_identity_at_removal(self):
        from picture_move import remove_file_verified

        self.interrupt("""
def stop_persist(state):
    os._exit(72)
session.persist = stop_persist
""")
        copied = self.final / self.source.name
        approved = self.external / 'original-copy-held-for-test'
        incoming = self.external / 'incoming-copy-held-for-test'
        incoming.write_bytes(copied.read_bytes())
        incoming_id = identity(incoming)
        journal = self.journal.read_bytes()

        def concurrent_sync(path, receipt):
            self.assertEqual(path, copied)
            self.assertEqual(receipt['file_id'], identity(path))
            path.rename(approved)
            incoming.rename(path)
            return remove_file_verified(path, receipt)

        with patch('drops_v34.remove_file_verified', side_effect=concurrent_sync):
            reopened = self.sessions.load(self.sid)
        self.assertIn('drop_recovery_warning', reopened)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertEqual(self.journal.read_bytes(), journal)
        self.assertEqual((identity(copied), sha256(copied)), (incoming_id, self.source_hash))

        copied.rename(incoming)
        approved.rename(copied)
        self.assert_reopen_and_reapply()
        self.assertEqual((identity(incoming), sha256(incoming)), (incoming_id, self.source_hash))

    def test_published_copy_stays_open_through_draft_save_and_closes_before_recovery(self):
        final_copy = self.final / self.source.name
        original_open = drops_v34.open_stable_reader
        original_persist = self.sessions.persist
        original_recover = drops_v34.recover_pending
        held = {}
        saves, recoveries = [], []

        @contextmanager
        def track_reader(path):
            with original_open(path) as stream:
                held[path] = stream
                try:
                    yield stream
                finally:
                    del held[path]

        def persist(state):
            self.assertEqual(set(held), {final_copy})
            self.assertEqual(identity(final_copy), state['files'][-1]['file_id'])
            self.assertFalse(held[final_copy].closed)
            saves.append(state['revision'])
            return original_persist(state)

        def recover(*args, **kwargs):
            self.assertFalse(held)
            recoveries.append(self.final.exists())
            return original_recover(*args, **kwargs)

        with (patch('drops_v34.open_stable_reader', side_effect=track_reader),
              patch.object(self.sessions, 'persist', side_effect=persist),
              patch('drops_v34.recover_pending', side_effect=recover)):
            result = self.drops.apply(self.token)
        self.assertEqual(saves, [self.state['revision'] + 1])
        self.assertIn(True, recoveries)
        self.assertFalse(self.journal.exists())
        self.assertEqual(result['session']['files'][-1]['file_id'], identity(final_copy))
        self.assertEqual(sha256(final_copy), self.source_hash)

    def test_opened_copy_identity_mismatch_leaves_the_previous_draft(self):
        draft = self.sessions.file(self.sid)
        previous = draft.read_bytes()
        original = self.original.read_bytes()

        def other_identity(fd):
            info = os.fstat(fd)
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1, st_size=info.st_size,
                                   st_mode=info.st_mode, st_birthtime_ns=getattr(info, 'st_birthtime_ns', None))

        with (patch('drops_v34.fstat', side_effect=other_identity),
              self.assertRaisesRegex(InputError, '归属无法确认')):
            self.drops.apply(self.token)
        self.assertEqual(draft.read_bytes(), previous)
        self.assertEqual(self.original.read_bytes(), original)
        self.assertEqual(sha256(self.source), self.source_hash)
        self.assertFalse(self.final.exists())
        self.assertFalse(self.journal.exists())

    def test_copy_replaced_by_sync_at_publication_is_not_registered_in_the_draft(self):
        draft = self.sessions.file(self.sid)
        previous = draft.read_bytes()
        copied = self.final / self.source.name
        approved = self.external.parent / 'original-copy-held-for-test'
        incoming = self.external.parent / 'incoming-copy-held-for-test'
        incoming.write_bytes(self.source.read_bytes())
        incoming_id = identity(incoming)
        rename = Path.rename

        def publish_with_concurrent_sync(path, destination):
            result = rename(path, destination)
            if path == self.stage and destination == self.final:
                rename(copied, approved)
                rename(incoming, copied)
            return result

        with (patch.object(Path, 'rename', publish_with_concurrent_sync),
              self.assertRaisesRegex(InputError, '归属无法确认')):
            self.drops.apply(self.token)
        self.assertEqual(draft.read_bytes(), previous)
        self.assertEqual(identity(copied), incoming_id)
        self.assertEqual(sha256(copied), self.source_hash)
        self.assertTrue(self.journal.is_file())

        copied.rename(incoming)
        approved.rename(copied)
        self.assert_reopen_and_reapply()
        self.assertEqual(identity(incoming), incoming_id)

    def test_other_workspace_cannot_use_published_but_uncommitted_supplement(self):
        from pipeline_v34 import Pipeline
        self.enterContext(patch.dict(environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.workspace.parent / 'drop-locks')))
        same_workspace = self.sessions.open_root(self.root)
        alternate = Sessions(self.workspace.with_name('other-workspace'))
        original = alternate.open_root(self.root)
        alternate_pipeline = Pipeline(alternate)
        before = alternate_pipeline.prepare(original['session_id'], 'organize')
        self.interrupt("""
def stop_persist(state):
    os._exit(72)
session.persist = stop_persist
""")
        uncommitted = self.final / self.source.name
        self.assertEqual(sha256(uncommitted), self.source_hash)
        with self.assertRaisesRegex(InputError, '请从原工作区继续'):
            alternate.open_root(self.root)
        with self.assertRaisesRegex(InputError, '请从原工作区继续'):
            self.sessions.open_root(self.root)
        with self.assertRaisesRegex(InputError, '请从原工作区继续'):
            Pipeline(self.sessions).exports.prepare(same_workspace['session_id'], 'images')
        view = alternate.load(original['session_id'])
        self.assertEqual(view['files'], original['files'])
        self.assertIn(str(self.journal), view['drop_recovery_warning'])
        for action in (
            lambda: alternate_pipeline.prepare(original['session_id'], 'organize'),
            lambda: alternate_pipeline.start(before['preview_id'], background=False),
        ):
            with self.assertRaisesRegex(InputError, '请从原工作区继续'):
                action()
        self.assertEqual(sha256(uncommitted), self.source_hash)

        outside = self.external.parent / 'unrelated'
        outside.mkdir()
        Image.new('RGB', (4, 4), 'green').save(outside / 'Green-1.png')
        self.assertEqual(len(alternate.open_root(outside)['files']), 1)
        resumed = self.sessions.load(self.sid)
        self.assertEqual(resumed['files'], self.state['files'])
        self.assertFalse(uncommitted.exists())
        self.assertFalse(self.journal.exists())
        self.assertEqual(alternate_pipeline.start(before['preview_id'], background=False)['status'], 'organized')

    def test_exit_after_session_write_keeps_the_registered_copy(self):
        self.interrupt("""
persist = session.persist
def stop_after_persist(state):
    persist(state)
    os._exit(72)
session.persist = stop_after_persist
""")
        restored = self.sessions.load(self.sid)
        self.assertEqual(len(restored['files']), 2)
        self.assertEqual(restored['drop_receipts'], [self.token])
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.drops.apply(self.token)['session']['files'], restored['files'])

    def test_cleanup_after_releasing_other_workspaces_does_not_recheck_published_files(self):
        self.enterContext(patch.dict(environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.workspace.parent / 'drop-locks')))
        self.interrupt("""
track_drop = drops_v34.track_drop
def stop_after_releasing_workspace(*args, finished=False, **kwargs):
    track_drop(*args, finished=finished, **kwargs)
    if finished:
        os._exit(72)
drops_v34.track_drop = stop_after_releasing_workspace
""")
        self.assertIs(load_json(self.journal)['cleanup_complete'], True)
        original = self.final.with_name('committed-supplement')
        self.final.rename(original)
        self.final.mkdir()
        note = self.final / 'existing.txt'
        note.write_bytes(b'outside edits remain intact')
        self.assertNotIn('drop_recovery_warning', self.sessions.load(self.sid))
        self.assertFalse(self.journal.exists())
        self.assertEqual(sha256(original / self.source.name), self.source_hash)
        self.assertEqual(note.read_bytes(), b'outside edits remain intact')

    def test_repeating_home_import_recovers_publication_before_the_first_draft_exists(self):
        self.enterContext(patch.dict(environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.workspace.parent / 'drop-locks')))
        original_paths = [str(self.original), str(self.source)]
        plan = self.drops.preview(original_paths)
        self.token = plan['preview_id']
        self.journal = self.sessions.file(plan['session_id']).with_name('drop-pending.json')
        self.final = Path(plan['root'])
        self.interrupt("""
def stop_before_first_draft(state):
    os._exit(72)
session.persist = stop_before_first_draft
""")
        self.assertFalse(self.sessions.file(plan['session_id']).exists())
        self.assertTrue(self.journal.is_file())
        foreign = Sessions(self.workspace.with_name('different-workspace'))
        with self.assertRaisesRegex(InputError, '请从原工作区继续'):
            foreign.open_root(self.final)
        foreign_note = self.final / 'later notes.txt'
        foreign_note.write_bytes(b'preserve unverified content')
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.preview(original_paths)
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)
        parked = self.final.parent / 'later notes.txt'
        foreign_note.rename(parked)
        restarted = self.drops.preview(original_paths)
        restored = self.drops.apply(restarted['preview_id'])['session']
        self.assertEqual(len(restored['files']), 2)
        self.assertEqual(sha256(Path(restored['root']) / self.source.name), self.source_hash)
        self.assertEqual(parked.read_bytes(), b'preserve unverified content')
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.final.exists())
        foreign.require_recovered_sources([self.final])


if __name__ == '__main__':
    unittest.main()
