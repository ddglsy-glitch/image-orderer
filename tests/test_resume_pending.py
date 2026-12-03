"""Resume interrupted sessions through the folder drop flow with synthetic files."""
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS',
                             Path(__file__).resolve().parents[1] / 'app/scripts'))
sys.path.insert(0, str(SCRIPTS.resolve()))

from drops_v34 import Drops
from image_zip import InputError
from local_app_v34 import LocalServer
from rename_files import durable_json
from session_v34 import Sessions


class ResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='image-orderer-342-resume-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
        self.root = base / 'Synthetic Pictures'
        self.root.mkdir()
        self.workspace = base / 'workspace'
        self.sessions = Sessions(self.workspace)
        self.drops = Drops(self.sessions)
        self.photos = [self.image('Red-1.bmp', 1), self.image('Red-2.bmp', 2)]
        self.state = self.sessions.open_root(self.root)
        self.sid = self.state['session_id']
        self.state['tool_version'] = '3.4.0'
        self.state['files'][1]['color'] = 'RED'
        self.state_path = self.sessions.file(self.sid)
        durable_json(self.state_path, self.state)
        self.draft = self.state_path.read_bytes()
        self.job_id = 'v3-' + '1' * 24
        self.job_path = self.workspace / 'tasks' / self.job_id / 'task.json'

    def image(self, name, shade):
        path = self.root / name
        Image.new('RGB', (3, 3), (shade, shade, shade)).save(path)
        return path

    def journal(self, status='organize-failed', recovery='needs-recovery'):
        self.job_path.parent.mkdir(parents=True, exist_ok=True)
        durable_json(self.job_path, {'session_id': self.sid, 'task_id': self.job_id, 'status': status,
                                     'recovery_status': recovery, 'action': 'package', 'version': '3.4.0'})

    def resume(self):
        preview = self.drops.preview([str(self.root)])
        self.assertEqual(preview['kind'], 'resume')
        return self.drops.apply(preview['preview_id'], 'resume')

    def assert_deferred(self, expected):
        result = self.resume()
        self.assertEqual((result['added_count'], result['deferred_count']), (0, expected))
        self.assertEqual(result['session'], self.state)
        self.assertEqual(self.state_path.read_bytes(), self.draft)

    def test_legacy_recovery_hints_do_not_choose_between_two_owners_or_a_damaged_log(self):
        other = self.sessions.open_root(self.root)
        self.assertEqual(self.drops.preview([str(self.root)])['recent']['session_id'], other['session_id'])
        self.journal()  # Old task with session ownership but no root or plan.
        self.assertEqual(self.drops.preview([str(self.root)])['recent']['session_id'], self.sid)
        retained = json.loads(self.job_path.read_bytes())
        durable_json(self.job_path, {**retained, 'root': str(self.root).upper()})
        self.assertEqual(self.drops.preview([str(self.root)])['recent']['session_id'], self.sid)
        second_id = 'v3-' + '2' * 24
        second = self.job_path.parent.parent / second_id / 'task.json'
        second.parent.mkdir()
        durable_json(second, {'task_id': second_id, 'session_id': other['session_id'], 'status': 'organize-failed',
                              'recovery_status': 'needs-recovery'})
        with self.assertRaisesRegex(InputError, '最近任务') as ambiguous:
            self.drops.preview([str(self.root)])
        self.assertIn(self.sid, str(ambiguous.exception))
        self.assertIn(other['session_id'], str(ambiguous.exception))
        self.journal(status='undone', recovery='undone')
        second.write_bytes(b'unreadable')
        durable_json(second.with_name('plan-v3.json'), {'job_id': second_id, 'session_id': other['session_id']})
        with self.assertRaisesRegex(InputError, other['session_id']):
            self.drops.preview([str(self.root)])

    def test_resume_without_new_images_surfaces_recovery(self):
        self.journal()
        self.assert_deferred(0)
        server = LocalServer(self.workspace)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port)
        self.addCleanup(connection.close)
        connection.request('GET', '/api/session/' + self.sid, headers={'X-Glassbox-Token': server.token})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.load(response)['pending_job'], self.job_id)

    def test_resume_defers_only_new_images_and_later_appends(self):
        self.journal()
        old = self.photos[0]
        moved = old.rename(self.root / 'Red-moved.bmp')
        new = self.image('Blue-3.bmp', 3)
        self.assert_deferred(1)
        self.assertEqual(set(self.root.iterdir()), {moved, new, self.photos[1]})
        moved.rename(old)
        self.journal('undone', 'undone')
        result = self.resume()
        self.assertEqual(result['added_count'], 1)
        self.assertEqual([(row['color'], row['position']) for row in result['session']['files']],
                         [('Red', 1), ('Red', 2), ('Blue', None)])

    def test_resume_even_when_every_input_is_in_transaction_staging(self):
        self.journal()
        for photo in self.photos:
            photo.rename(photo.with_suffix('.tmp'))
        self.assert_deferred(0)
        preview = self.drops.preview([str(self.root)])
        with self.assertRaisesRegex(InputError, '没有可识别'):
            self.drops.apply(preview['preview_id'], 'new')

    def test_append_preview_and_apply_stop_while_recovery_is_pending(self):
        new = self.image('Blue-3.bmp', 3)
        preview = self.drops.preview([str(self.root)], self.sid)
        self.assertEqual(preview['added_count'], 1)
        self.journal()
        with self.assertRaisesRegex(InputError, '先恢复或完成旧批次'):
            self.drops.apply(preview['preview_id'])
        with self.assertRaisesRegex(InputError, '先恢复或完成旧批次'):
            self.drops.preview([str(self.root)], self.sid)
        self.assertEqual(Path(preview['root']), self.root)
        self.assertTrue(new.exists())


if __name__ == '__main__':
    unittest.main()
