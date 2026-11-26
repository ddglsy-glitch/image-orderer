"""Synthetic process interruptions and safe replay for external image supplements."""
from os import environ
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(environ.get('IMAGE_ORDERER_TEST_SCRIPTS') or
               Path(__file__).resolve().parents[1] / 'app/scripts').resolve()
sys.path.insert(0, str(SCRIPTS))

from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
from pipeline_v32 import copy_verified
from rename_files import durable_json
from session_v34 import Sessions


class DropRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-drop-recovery-')
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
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
        self.stage = self.root.parent / ('.glassbox-drop-' + self.token)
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

    def assert_reopen_and_reapply(self):
        reopened = Sessions(self.workspace).load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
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

        Image.new('RGB', (4, 4), 'green').save(self.source)
        with self.assertRaisesRegex(InputError, '原图片缺失或已被替换'):
            self.drops.preview([str(self.source)], self.sid)
        self.assertEqual(sha256(self.final / self.source.name), self.source_hash)

    def test_legacy_empty_stage_can_reopen(self):
        durable_json(self.journal, {'preview_id': self.token})
        self.stage.mkdir()
        self.assert_reopen_and_reapply()

    def test_unmarked_nonempty_stage_is_left_alone(self):
        durable_json(self.journal, {'preview_id': self.token})
        self.stage.mkdir()
        unexpected = self.stage / 'foreign.txt'
        unexpected.write_bytes(b'leave this alone')
        with self.assertRaisesRegex(InputError, '补图目录归属无法确认'):
            self.sessions.load(self.sid)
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
        with self.assertRaisesRegex(InputError, '补图目录归属无法确认'):
            self.sessions.load(self.sid)
        self.assertEqual(sha256(unexpected), self.source_hash)
        self.assertTrue(previous.is_dir())
        self.assertTrue(self.journal.is_file())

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

    def test_exit_after_exclusive_partial_creation_reopens_last_saved_draft(self):
        self.interrupt("""
open_path = Path.open
def stop_after_exclusive_open(path, mode='r', *args, **kwargs):
    stream = open_path(path, mode, *args, **kwargs)
    if mode == 'xb' and path.name.endswith('.partial'):
        os._exit(72)
    return stream
Path.open = stop_after_exclusive_open
""")
        partial = self.stage / (self.source.name + '.partial')
        self.assertTrue(partial.is_file())
        self.assertNotIn(self.source.name, load_json(self.journal)['copy_file_ids'])
        reopened = Sessions(self.workspace).load(self.sid)
        self.assertEqual(reopened['files'], self.state['files'])
        self.assertEqual(reopened['revision'], self.state['revision'])
        self.assertIn(str(partial), reopened['drop_recovery_warning'])
        self.sessions.persist(reopened)
        self.assertNotIn('drop_recovery_warning', load_json(self.sessions.file(self.sid)))

        resume = self.drops.preview([str(self.root)])
        restored = self.drops.apply(resume['preview_id'], 'resume')['session']
        self.assertEqual(restored['session_id'], self.sid)
        self.assertEqual(restored['files'], self.state['files'])
        self.assertIn(str(partial), restored['drop_recovery_warning'])
        journal_before = self.journal.read_bytes()
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.apply(self.token)
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.drops.preview([str(self.external)], self.sid)
        self.assertEqual(self.journal.read_bytes(), journal_before)
        self.assertTrue(partial.is_file())
        self.assertFalse(self.final.exists())

        kept = self.stage.parent / 'held-by-user.partial'
        partial.rename(kept)
        self.assert_reopen_and_reapply()
        self.assertEqual(kept.read_bytes(), b'')

    def test_interrupted_partial_is_removed_only_after_recording_its_identity(self):
        self.interrupt("""
from pipeline_v32 import copy_verified
def stop_copy(*args, record_temporary, **kwargs):
    def stop_after_record(temporary, file_id):
        record_temporary(temporary, file_id)
        os._exit(72)
    copy_verified(*args, record_temporary=stop_after_record, **kwargs)
drops_v34.copy_verified = stop_copy
""")
        partial = self.stage / (self.source.name + '.partial')
        self.assertTrue(partial.is_file())
        self.assertIn(self.source.name, load_json(self.journal)['copy_file_ids'])
        self.assert_reopen_and_reapply()

    def test_legacy_directory_owner_does_not_establish_partial_file_ownership(self):
        self.stage.mkdir()
        (self.stage / '.glassbox-drop').write_text(self.token)
        durable_json(self.journal, {'preview_id': self.token})
        unrelated = self.stage / (self.source.name + '.partial')
        unrelated.write_bytes(b'independent temp bytes')
        with self.assertRaisesRegex(InputError, '补图临时内容归属无法确认'):
            self.sessions.load(self.sid)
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
        self.assert_reopen_and_reapply()

    def test_exit_after_publish_before_session_write_rolls_back(self):
        self.interrupt("""
def stop_persist(state):
    os._exit(72)
session.persist = stop_persist
""")
        self.assertTrue(self.final.is_dir())
        self.assert_reopen_and_reapply()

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


if __name__ == '__main__':
    unittest.main()
