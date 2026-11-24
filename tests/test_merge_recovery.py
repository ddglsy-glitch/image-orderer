"""Verify merge publication against real process exit and unrelated files."""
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

import catalog_data
from image_zip import load_json, sha256
from pipeline_v32 import copy_verified
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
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
