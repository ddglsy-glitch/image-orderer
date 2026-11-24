"""Verify that the CLI runs the exact saved scope in a confirmed preview."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from session_v34 import Sessions


class ConfirmedPreviewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-confirmed-preview-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.workspace, self.root, self.output = base / 'workspace', base / 'ME1', base / 'output'
        self.root.mkdir()
        self.output.mkdir()
        self.red, self.blue = self.root / 'Red.jpg', self.root / 'Blue.jpg'
        Image.new('RGB', (7, 5), 'red').save(self.red)
        Image.new('RGB', (7, 5), 'blue').save(self.blue)
        report = base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nME1-Red-S\tB012345671\nME1-Blue-S\tB012345672\n', encoding='utf8')
        self.command('report-apply', '--preview-id', self.command('report-preview', '--source', report)['preview_id'])
        self.session = self.command('open', '--root', self.root)['session_id']

    def command(self, command, *args, expect=0):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
             command, '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_organize_preserves_the_approved_color_and_does_not_make_a_second_plan(self):
        original_blue = self.blue.read_bytes()
        approved = self.command('preview', '--session', self.session, '--action', 'organize', '--color', 'Red')

        error = self.command('run', '--preview-id', approved['preview_id'], '--all-colors', expect=2)
        self.assertIn('--all-colors', error['error'])
        self.assertTrue(self.red.is_file())
        self.assertEqual(self.blue.read_bytes(), original_blue)

        executed = self.command('run', '--preview-id', approved['preview_id'])
        self.assertEqual(executed['task_id'], approved['job_id'])
        self.assertEqual(executed['handled_colors'], ['Red'])
        self.assertTrue((self.root / 'Red-1.jpg').is_file())
        self.assertEqual(self.blue.read_bytes(), original_blue)
        self.assertFalse((self.root / 'Blue-1.jpg').exists())
        self.assertEqual(self.command('run', '--preview-id', approved['preview_id'])['task_id'], executed['task_id'])

    def test_slot_preview_exports_only_its_exact_color_and_slot(self):
        red = self.red.read_bytes()
        approved = self.command('slot-preview', '--session', self.session, '--color', 'Red',
                                '--slot', 'MAIN', '--output-root', self.output)
        cross_type = self.command('run', '--preview-id', approved['preview_id'], expect=2)
        self.assertIn('预览操作类型不匹配', cross_type['error'])
        override = self.command('slot-run', '--preview-id', approved['preview_id'], '--slot', 'PT01', expect=2)
        self.assertIn('--slot', override['error'])

        executed = self.command('slot-run', '--preview-id', approved['preview_id'])
        self.assertEqual(executed['task_id'], approved['job_id'])
        with ZipFile(executed['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.jpg'])
            self.assertEqual(archive.read('B012345671.MAIN.jpg'), red)
        self.assertEqual(self.red.read_bytes(), red)
        self.assertTrue(self.blue.is_file())

    def test_confirm_product_accepts_an_exact_seller_sku_without_moving_photos(self):
        state = self.command('confirm-product', '--session', self.session, '--sku', 'ME1-Red-S')
        self.assertEqual(state['product'], 'ME1')
        self.assertTrue(self.red.is_file())
        self.assertTrue(self.blue.is_file())
        self.assertEqual({row['position'] for row in state['files']}, {1})

    def test_confirmed_order_with_no_original_draft_can_use_a_verified_local_replacement(self):
        root = self.root.parent / 'Photos awaiting SKU'
        root.mkdir()
        original = root / 'Red.png'
        Image.new('RGB', (7, 5), 'red').save(original)
        sid = self.command('open', '--root', root)['session_id']
        approved = self.command('confirm-product', '--session', sid, '--sku', 'ME1')
        sessions = Sessions(self.workspace)
        manifest = self.root.parent / 'confirmed.json'
        manifest.write_text(json.dumps(sessions.export(approved, confirmed=True)), encoding='utf8')
        sessions.file(sid).unlink()

        wrong_root = self.command('run', '--order', manifest, '--session', self.session,
                                  '--output-root', self.output, expect=2)
        self.assertIn('清单原图目录', wrong_root['error'])
        replacement = self.command('open', '--root', root)['session_id']
        unverified = self.command('run', '--order', manifest, '--session', replacement,
                                  '--output-root', self.output, expect=2)
        self.assertIn('请先明确款号', unverified['error'])
        self.command('confirm-product', '--session', replacement, '--sku', 'ME1')
        expected = original.read_bytes()
        packaged = self.command('run', '--order', manifest, '--session', replacement,
                                '--output-root', self.output)
        self.assertEqual(packaged['session_id'], replacement)
        with ZipFile(packaged['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.png'])
            self.assertEqual(archive.read('B012345671.MAIN.png'), expected)


if __name__ == '__main__':
    unittest.main()
