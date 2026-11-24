"""Verify that the CLI runs the exact saved scope in a confirmed preview."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from drops_v34 import Drops
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions
from workflow_v34 import main as workflow_main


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
        ignored_slot = self.command('run', '--session', self.session, '--action', 'organize',
                                    '--slot', 'MAIN', expect=2)
        self.assertIn('slot-run', ignored_slot['error'])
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

    def test_named_replacement_requires_explicit_sku_and_keeps_saved_v4_scope(self):
        sessions = Sessions(self.workspace)
        original = sessions.load(self.session)
        scoped = sessions.update(self.session, {'revision': original['revision'], 'layout': original['files'],
                                                'scope': {'mode': 'colors', 'colors': ['Red']}})
        manifest = self.root.parent / 'confirmed-v4.json'
        approved = sessions.export(scoped, confirmed=True)
        self.assertEqual(approved['format_version'], 4)
        manifest.write_text(json.dumps(approved), encoding='utf8')
        sessions.file(self.session).unlink()
        replacement = self.command('open', '--root', self.root)
        self.assertEqual(replacement['product'], 'ME1')

        args = ('--order', manifest, '--output-root', self.output)
        self.assertIn('--session', self.command('run', *args, expect=2)['error'])
        error = self.command('run', *args, '--session', replacement['session_id'], expect=2)
        self.assertIn('confirm-product', error['error'])
        error = self.command('run', *args, '--session', replacement['session_id'], '--only-organize', expect=2)
        self.assertIn('confirm-product', error['error'])
        red, blue = self.red.read_bytes(), self.blue.read_bytes()
        self.assertFalse(list(self.output.iterdir()))

        self.command('confirm-product', '--session', replacement['session_id'], '--sku', 'ME1')
        for flags in (('--all-colors',), ('--color', 'Blue')):
            changed_scope = self.command('run', *args, '--session', replacement['session_id'], *flags, expect=2)
            self.assertIn('原处理颜色', changed_scope['error'])
            self.assertEqual(self.blue.read_bytes(), blue)
            self.assertFalse(list(self.output.iterdir()))
        execution = self.command('run', *args, '--session', replacement['session_id'])
        self.assertEqual(execution['handled_colors'], ['Red'])
        self.assertEqual(self.blue.read_bytes(), blue)
        with ZipFile(execution['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345671.MAIN.jpg'])
            self.assertEqual(package.read('B012345671.MAIN.jpg'), red)

    def test_confirmed_manifest_holds_source_through_import_and_preview(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        manifest = self.root.parent / 'concurrent-confirmed.json'
        changed = sessions.export(state, confirmed=True)
        next(row for row in changed['files'] if row['color'] == 'Red')['position'] = 2
        manifest.write_text(json.dumps(changed), encoding='utf8')
        original_import = Sessions.import_order
        original_prepare = Pipeline.prepare
        attempts = []

        def other_process():
            result = self.command('confirm-product', '--session', self.session, '--sku', 'ME1', expect=2)
            self.assertIn('另一个进程', result['error'])
            attempts.append(result)

        def check_import(instance, *args, **kwargs):
            other_process()
            return original_import(instance, *args, **kwargs)

        def check_prepare(instance, *args, **kwargs):
            other_process()
            return original_prepare(instance, *args, **kwargs)

        cli = ['workflow_v34.py', 'preview', '--workspace', str(self.workspace), '--order', str(manifest),
               '--output-root', str(self.output)]
        output = StringIO()
        with (patch.object(Sessions, 'import_order', check_import), patch.object(Pipeline, 'prepare', check_prepare),
              patch.object(sys, 'argv', cli), redirect_stdout(output)):
            self.assertEqual(workflow_main(), 0, output.getvalue())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(json.loads(output.getvalue())['session_id'], self.session)
        self.command('confirm-product', '--session', self.session, '--sku', 'ME1')

    def test_previewing_same_current_manifest_twice_does_not_advance_draft_revision(self):
        sessions = Sessions(self.workspace)
        state = sessions.load(self.session)
        manifest = self.root.parent / 'repeat-confirmed.json'
        manifest.write_text(json.dumps(sessions.export(state, confirmed=True)), encoding='utf8')
        outputs = []
        for _ in range(2):
            outputs.append(self.command('preview', '--order', manifest, '--output-root', self.output))
            self.assertEqual(sessions.load(self.session), state)
        self.assertEqual(outputs[0]['summary'], outputs[1]['summary'])
        result = self.command('run', '--preview-id', outputs[0]['preview_id'])
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(sorted(package.namelist()), ['B012345671.MAIN.jpg', 'B012345672.MAIN.jpg'])

    def test_same_existing_selected_manifest_can_organize_with_stale_sku(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        preparation = Preparation(sessions, pipeline)
        drops = Drops(sessions)
        other = self.root.parent / 'More photos'
        other.mkdir()
        Image.new('RGB', (7, 5), 'red').save(other / 'Red-7.jpg')
        for action, flags in (('organize', ()), ('package', ('--only-organize',))):
            with self.subTest(action=action):
                plan = preparation.prepare('merge', sources=[str(self.root), str(other)], output_root=str(self.output))
                task = preparation.start(plan['preview_id'], background=False)
                merged = Path(task['destination'])
                selected = drops.apply(drops.preview([str(merged / 'Red.jpg')])['preview_id'])['session']
                self.assertEqual(selected['product'], 'ME1')
                manifest = self.root.parent / (action + '-v6.json')
                approved = {**sessions.export(selected, confirmed=True), 'action': action}
                self.assertEqual(approved['format_version'], 6)
                manifest.write_text(json.dumps(approved), encoding='utf8')
                unselected = merged / 'Red-7.jpg'
                Image.new('RGB', (7, 5), 'green').save(unselected)
                expected = unselected.read_bytes()

                refused = self.command('run', '--order', manifest, '--action', 'package', '--output-root', self.output, expect=2)
                self.assertIn('请先明确款号', refused['error'])
                self.assertEqual(sessions.load(selected['session_id'])['revision'], selected['revision'])
                organize = self.command('run', '--order', manifest, *flags)
                self.assertEqual(organize['status'], 'organized', organize)
                self.assertEqual(organize['zip_files'], [])
                self.assertTrue((merged / 'Red-1.jpg').is_file())
                self.assertEqual(unselected.read_bytes(), expected)
                self.assertEqual(self.command('slot-preview', '--session', selected['session_id'],
                                              '--output-root', self.output, expect=2)['status'], 'failed')

    def test_v5_order_rejects_ignored_overrides_and_does_not_output(self):
        sessions = Sessions(self.workspace)
        pipeline = Pipeline(sessions)
        plan = pipeline.exports.prepare(self.session, 'package', colors=['Red'], output_root=self.output)
        manifest = self.root.parent / 'slot-v5.json'
        manifest.write_text(json.dumps(pipeline.exports.manifest(plan)), encoding='utf8')
        for command, options in (
            ('run', ('--only-organize',)), ('slot-run', ('--all-colors',)),
            ('slot-run', ('--slot', 'PT01')), ('slot-run', ('--color', 'Blue')),
            ('slot-run', ('--action', 'images')), ('slot-run', ('--mapping', 'fake.json')),
            ('slot-run', ('--sku', 'ME1-Blue-S')),
        ):
            with self.subTest(command=command, options=options):
                self.command(command, '--order', manifest, *options, expect=2)
                self.assertFalse(list(self.output.iterdir()))
        self.command('slot-preview', '--session', self.session, '--output-root', self.output, '--only-organize', expect=2)
        relocated = self.root.parent / 'planned output'
        relocated.mkdir()
        result = self.command('slot-run', '--order', manifest, '--output-root', relocated)
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345671.MAIN.jpg'])
        self.assertEqual(Path(result['zip_files'][0]).parent.parent, relocated)


if __name__ == '__main__':
    unittest.main()
