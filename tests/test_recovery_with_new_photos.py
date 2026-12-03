"""Exercise a real interrupted organize transaction with synthetic local images."""
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
import pipeline_v3
from pipeline_v34 import Pipeline
from session_v34 import Sessions


class RecoveryWithNewPhotosTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-recovery-')
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(home / 'coordination')))
        self.root = home / 'Synthetic images'
        self.root.mkdir()
        self.red = self.image('Red (1).png', 15)
        self.blue = self.image('Blue (1).png', 50)
        self.sessions = Sessions(home / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.drops = Drops(self.sessions)
        self.original = self.sessions.open_root(self.root)
        self.sid = self.original['session_id']

    def image(self, name, shade):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', (5, 4), (shade, 95, 125)).save(path)
        return path

    def interrupt_organize(self):
        plan = self.pipeline.prepare(self.sid, 'organize', scope={'mode': 'colors', 'colors': ['Red']})
        transition = pipeline_v3.transition

        def fail_in_staging(record, path, direction, **kwargs):
            if direction == 'old':
                raise OSError('Synthetic interruption in rollback')
            return transition(record, path, direction, fault_after=1)

        with patch.object(pipeline_v3, 'transition', side_effect=fail_in_staging):
            task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['recovery_status'], 'needs-recovery')
        self.assertFalse(self.red.exists())
        return task['task_id']

    def organize_record(self, job_id):
        return load_json(self.pipeline.task_path(job_id) / 'organize-record.json')

    def test_interrupted_main_rename_blocks_new_drafts_but_existing_draft_can_resume(self):
        alternative = self.image('Red (2).png', 76)
        self.original = self.sessions.open_root(self.root)
        self.sid = self.original['session_id']
        job_id = self.interrupt_organize()
        staged = Path(self.organize_record(job_id)['entries'][0]['temporary'])
        before = self.sessions.file(self.sid).read_bytes()
        drafts = set(self.sessions.session_paths())
        alternative_bytes = alternative.read_bytes()

        for entry in ('workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
            with self.subTest(entry=entry):
                rejected = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / entry), 'open',
                                           '--workspace', str(self.sessions.workspace), '--root', str(self.root)],
                                          capture_output=True, encoding='utf8', timeout=15)
                self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
                self.assertIn(job_id, json.loads(rejected.stdout)['error'])

        drag = self.drops.preview([str(self.root)])
        with self.assertRaisesRegex(InputError, job_id):
            self.drops.apply(drag['preview_id'], 'new')
        resumed = self.drops.apply(drag['preview_id'], 'resume')['session']
        self.assertEqual(resumed['session_id'], self.sid)
        self.assertEqual(self.sessions.file(self.sid).read_bytes(), before)
        self.assertEqual(set(self.sessions.session_paths()), drafts)
        self.assertTrue(staged.is_file())
        self.assertEqual(alternative.read_bytes(), alternative_bytes)

        unrelated = self.root.with_name('Unrelated images')
        unrelated.mkdir()
        Image.new('RGB', (5, 4), 'white').save(unrelated / 'White.png')
        self.assertEqual(len(self.sessions.open_root(unrelated)['files']), 1)
        self.pipeline.undo(job_id)
        restored = self.sessions.open_root(self.root)
        self.assertEqual([row['position'] for row in restored['files'] if row['color'] == 'Red'], [1, 2])

    def test_resume_recover_and_append_with_unregistered_photo_on_disk(self):
        job_id = self.interrupt_organize()
        new = self.image('详情/Blue (2).png', 85)
        new_digest = sha256(new)
        resume = self.drops.preview([str(self.root)])
        continued = self.drops.apply(resume['preview_id'], 'resume')
        self.assertEqual(continued['session']['session_id'], self.sid)
        self.assertEqual(continued['deferred_count'], 1)

        restored = self.pipeline.undo(job_id)
        self.assertEqual(self.pipeline.task(job_id)['status'], 'undone')
        self.assertEqual(restored['files'], self.original['files'])
        self.assertTrue(self.red.is_file())
        self.assertEqual(sha256(new), new_digest)
        with self.assertRaisesRegex(InputError, '原目录图片清单变化'):
            self.pipeline.prepare(self.sid, 'organize')

        append = self.drops.preview([str(self.root)], self.sid)
        added = self.drops.apply(append['preview_id'])
        self.assertEqual(added['added_count'], 1)
        self.assertEqual(added['session']['files'][:2], self.original['files'])
        self.assertEqual(added['session']['files'][2]['source_path'], str(new))
        self.assertIsNone(added['session']['files'][2]['position'])
        self.sessions.verify(added['session'])

    def test_new_photo_cannot_occupy_a_recovery_destination(self):
        job_id = self.interrupt_organize()
        staged = Path(self.organize_record(job_id)['entries'][0]['temporary'])
        occupied = self.image(self.red.name, 91)
        digest = sha256(occupied)
        with self.assertRaisesRegex(InputError, '目标名称已被其他文件占用'):
            self.pipeline.undo(job_id)
        self.assertTrue(staged.is_file())
        self.assertEqual(sha256(occupied), digest)
        self.assertEqual(self.organize_record(job_id)['status'], 'needs-recovery')

    def test_changed_registered_photo_still_blocks_recovery(self):
        job_id = self.interrupt_organize()
        self.image(self.blue.name, 78)
        original_state = self.sessions.file(self.sid).read_bytes()
        with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
            self.pipeline.undo(job_id)
        self.assertEqual(self.sessions.file(self.sid).read_bytes(), original_state)
        self.assertEqual(self.organize_record(job_id)['status'], 'needs-recovery')

    def test_append_again_at_name_vacated_by_a_previous_supplement(self):
        supplement = self.image('Blue (2).png', 88)
        old_digest = sha256(supplement)
        draft = self.drops.apply(self.drops.preview([str(supplement)], self.sid)['preview_id'])['session']
        rows = [{**row, 'position': 2} if row['source_path'] == str(supplement) else row
                for row in draft['files']]
        self.sessions.update(self.sid, {'revision': draft['revision'], 'layout': rows})
        preview = self.pipeline.prepare(self.sid, 'organize', scope={'mode': 'colors', 'colors': ['Blue']})
        task = self.pipeline.start(preview['preview_id'], background=False)
        self.assertEqual(task['status'], 'organized')
        renamed = self.root / 'Blue-2.png'
        self.assertFalse(supplement.exists())
        self.assertEqual(sha256(renamed), old_digest)

        new = self.image(supplement.name, 101)
        new_digest = sha256(new)
        preview = self.drops.preview([str(self.root)], self.sid)
        self.assertEqual((preview['added_count'], preview['copy_count']), (1, 0))
        result = self.drops.apply(preview['preview_id'])['session']
        rows_by_path = {row['source_path']: row for row in result['files']}
        self.assertEqual(rows_by_path[str(renamed)]['position'], 2)
        self.assertEqual(rows_by_path[str(renamed)]['drop_origin']['source_path'], str(supplement))
        self.assertIsNone(rows_by_path[str(new)]['position'])
        self.assertEqual(sha256(new), new_digest)
        self.assertEqual(self.drops.preview([str(self.root)], self.sid)['added_count'], 0)
        self.sessions.verify(result)

        self.image(new.name, 113)
        with self.assertRaisesRegex(InputError, '图片缺失或已改动'):
            self.drops.preview([str(new)], self.sid)


if __name__ == '__main__':
    unittest.main()
