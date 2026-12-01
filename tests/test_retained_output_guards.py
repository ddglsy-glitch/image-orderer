"""Retained commands use the same output checks as the desktop."""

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

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

import catalog_data
from catalog_v31 import Reports
from image_zip import sha256
from output_mapping import OUTPUT_PREVIEW_REVISION
from pipeline_v3 import Pipeline as PipelineV30
from pipeline_v31 import Pipeline as PipelineV31
from pipeline_v32 import Pipeline as PipelineV32
from pipeline_v33 import Pipeline as PipelineV33
from rename_files import durable_json
from session_v34 import Sessions


class RetainedOutputGuardTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='image-orderer-retained-guard-')
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.workspace = self.base / 'workspace'
        self.output = self.base / 'deliveries'
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.report = self.base / 'parent-child.csv'
        self.report.write_text('Seller SKU,ASIN,Child ASIN\nME42-Red-M,B000000081,B000000091\n', encoding='utf-8')

    def source(self, label):
        directory = self.base / label / 'ME42'
        directory.mkdir(parents=True)
        photo = directory / 'Red (7).png'
        Image.new('RGB', (5, 3), 'red').save(photo)
        return photo, self.sessions.open_root(directory)['session_id']

    def install_catalog(self, column, *, historic):
        reports = Reports(self.sessions)
        if historic:
            # Build the historical snapshot using the old scanner behavior,
            # including an explicitly selected parent column.
            with (patch.object(catalog_data, 'CLEANER_SCHEMA', 4),
                  patch.object(catalog_data, 'require_child_asin_header')):
                return reports.apply(reports.preview(self.report, sku_column=0, asin_column=column)['preview_id'])
        return reports.apply(reports.preview(self.report, sku_column=0, asin_column=column)['preview_id'])

    def run_cli(self, script, command, *args, expected=0):
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), command,
             '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf-8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
        return json.loads(process.stdout)

    def assert_archive(self, task, asin, data):
        filename = asin + '.MAIN.png'
        archive, = map(Path, task['zip_files'])
        with ZipFile(archive) as packages:
            self.assertEqual(packages.namelist(), [filename])
            self.assertEqual(packages.read(filename), data)
        self.assertEqual(task['packages'][0]['sha256'], sha256(archive))
        return archive

    def test_v33_slot_run_rejects_stale_preview_and_replays_published_history(self):
        self.install_catalog(1, historic=True)
        photo, sid = self.source('old-v33-slots')
        original = photo.read_bytes()
        engine = PipelineV33(self.sessions)
        with (patch.object(PipelineV33, 'output_preview_revision', 4),
              patch.object(catalog_data, 'require_output_catalog')):
            pending = engine.exports.prepare(sid, 'package', colors=['Red'], slots=['MAIN'], output_root=self.output)
            published = engine.exports.prepare(sid, 'package', colors=['Red'], slots=['MAIN'], output_root=self.output)
            delivered = engine.start(published['preview_id'], background=False)
        archive = self.assert_archive(delivered, 'B000000081', original)
        task_file = engine.task_path(published['job_id']) / 'task.json'
        before = task_file.read_bytes(), archive.read_bytes()
        pending.pop('output_preview_revision')
        durable_json(engine.previews / (pending['preview_id'] + '.json'), pending)
        refused = self.run_cli('workflow_v33.py', 'slot-run', '--preview-id', pending['preview_id'], expected=2)
        self.assertIn('旧版本的输出预览尚未执行', refused['error'])
        self.assertFalse(Path(pending['delivery_root']).exists())
        self.assertFalse((engine.task_path(pending['job_id']) / 'task.json').exists())
        replay = self.run_cli('workflow_v33.py', 'slot-run', '--preview-id', published['preview_id'])
        self.assertEqual(replay['zip_files'], [str(archive)])
        self.assertEqual((task_file.read_bytes(), archive.read_bytes()), before)
        self.assertEqual(photo.read_bytes(), original)

        self.install_catalog(2, historic=False)
        opened = self.run_cli('workflow_v33.py', 'open', '--root', photo.parent)
        plan = self.run_cli('workflow_v33.py', 'slot-preview', '--session', opened['session_id'],
                            '--action', 'package', '--output-root', self.output, '--color', 'Red', '--slot', 'MAIN')
        self.assertEqual(plan['output_preview_revision'], OUTPUT_PREVIEW_REVISION)
        task = self.run_cli('workflow_v33.py', 'slot-run', '--preview-id', plan['preview_id'])
        self.assert_archive(task, 'B000000091', original)
        self.assertEqual(photo.read_bytes(), original)

    def test_v30_retry_checks_old_confirmed_asins_without_organizing_again(self):
        for column in (1, 2):
            with self.subTest(asin_column=column):
                self.install_catalog(column, historic=True)
                photo, sid = self.source(f'v30-retry-{column}')
                original = photo.read_bytes()
                engine = PipelineV30(self.sessions)
                with (patch.object(catalog_data, 'require_output_catalog'),
                      patch('image_zip.build', side_effect=OSError('historical interruption before ZIP'))):
                    plan = engine.prepare(sid, 'package')
                    failed = engine.start(plan['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
                self.assertNotIn('scope', plan)
                organized = photo.with_name('Red-1.png')
                self.assertFalse(photo.exists())
                self.assertEqual(organized.read_bytes(), original)
                identity = organized.stat().st_ino
                job = engine.task_path(failed['task_id'])
                record = (job / 'organize-record.json').read_bytes()
                result = self.run_cli('workflow.py', 'retry', '--task', failed['task_id'],
                                      expected=2 if column == 1 else 0)
                if column == 1:
                    self.assertEqual(result['status'], 'package-failed')
                    self.assertIn('旧商品报告的子 ASIN 无法核验', result['error'])
                    self.assertFalse(list(job.glob('packages/*/*.zip')))
                else:
                    self.assertEqual(result['status'], 'packaged')
                    self.assert_archive(result, 'B000000091', original)
                self.assertEqual((job / 'organize-record.json').read_bytes(), record)
                self.assertEqual(organized.stat().st_ino, identity)
                self.assertEqual(organized.read_bytes(), original)

    def test_retained_entries_reject_unexecuted_parent_asin_preview_before_renaming(self):
        self.install_catalog(1, historic=True)
        rejected = []
        for engine, script in ((PipelineV31, 'workflow_v31.py'), (PipelineV32, 'workflow_v32.py')):
            with self.subTest(engine=script):
                photo, sid = self.source(script)
                original = photo.read_bytes()
                pipeline = engine(self.sessions)
                with patch.object(catalog_data, 'require_output_catalog'):
                    old = pipeline.prepare(sid, 'package', output_root=self.output)
                self.assertEqual(old['mapping'], {'Red': ['B000000081']})
                old.pop('output_preview_revision')
                durable_json(pipeline.previews / (old['preview_id'] + '.json'), old)
                failure = self.run_cli(script, 'run', '--preview-id', old['preview_id'], expected=2)
                self.assertIn('旧版本的输出预览尚未执行', failure['error'])
                self.assertFalse((pipeline.task_path(old['job_id']) / 'task.json').exists())
                self.assertFalse(Path(old['delivery_root']).exists())
                self.assertEqual(photo.read_bytes(), original)
                rejected.append((script, photo, original))
        self.install_catalog(2, historic=False)
        for script, photo, original in rejected:
            # A new session sees the corrected current catalog, and the same
            # retained CLI can create and execute an approved preview.
            opened = self.run_cli(script, 'open', '--root', photo.parent)
            plan = self.run_cli(script, 'preview', '--session', opened['session_id'],
                                '--action', 'package', '--output-root', self.output)
            self.assertIn('output_preview_revision', plan)
            task = self.run_cli(script, 'run', '--preview-id', plan['preview_id'])
            self.assert_archive(task, 'B000000091', original)

    def test_retained_reviewed_output_rechecks_old_images_and_preserves_historical_zip(self):
        for column in (1, 2):
            self.install_catalog(column, historic=True)
            for engine, script in ((PipelineV31, 'workflow_v31.py'), (PipelineV32, 'workflow_v32.py')):
                with self.subTest(engine=script, column=column):
                    photo, sid = self.source(f'archive-{column}-{script}')
                    original = photo.read_bytes()
                    pipeline = engine(self.sessions)
                    with (patch.object(engine, 'output_preview_revision', 4),
                          patch.object(catalog_data, 'require_output_catalog'),
                          patch.object(PipelineV32, '_validate_reviewed_mapping')):
                        plan = pipeline.prepare(sid, 'images', output_root=self.output)
                        task = pipeline.start(plan['preview_id'], background=False)
                        self.assertEqual(task['status'], 'images-ready', task)
                        job_id = task['task_id']
                        if column == 1:
                            historical = pipeline.preview_output(job_id)
                            old = pipeline.pack_output(historical['preview_id'], background=False)
                            archive = self.assert_archive(old, 'B000000081', original)
                            frozen_zip = archive.read_bytes()
                        pending = pipeline.preview_output(job_id)
                    # A reviewed delivery relies on the frozen plan, even when
                    # the original draft or original photo are gone.
                    self.sessions.file(sid).unlink()
                    (photo.parent / 'Red-1.png').unlink()
                    if column == 1:
                        for name, arg, value in (
                            ('output-preview', '--task', job_id),
                            ('output-package', '--preview-id', pending['preview_id']),
                        ):
                            refused = self.run_cli(script, name, arg, value, expected=2)
                            self.assertIn('旧商品报告的子 ASIN 无法核验', refused['error'])
                        replay = self.run_cli(script, 'output-package', '--preview-id', historical['preview_id'])
                        self.assertEqual(self.assert_archive(replay, 'B000000081', original), archive)
                        self.assertEqual(archive.read_bytes(), frozen_zip)
                    else:
                        fresh = self.run_cli(script, 'output-preview', '--task', job_id)
                        self.assertEqual(list(fresh['files']), ['B000000091.MAIN.png'])
                        packed = self.run_cli(script, 'output-package', '--preview-id', pending['preview_id'])
                        self.assert_archive(packed, 'B000000091', original)
