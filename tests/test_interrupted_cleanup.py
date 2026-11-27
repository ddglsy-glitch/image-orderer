"""Retry a synthetic slot export after termination partway through stage cleanup."""

import hashlib
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_SCRIPTS = PROJECT / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

from archive_stage import AppendOnly, create_partial, write_batch
from catalog_v31 import Reports
from export_v33 import STAGE_OWNER, STAGE_PAYLOAD
from image_zip import sha256
from pipeline_v34 import Pipeline
from session_v34 import Sessions


INTERRUPT_CLEANUP = r"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

scripts, workspace, token = sys.argv[1:]
sys.path.insert(0, scripts)

import export_v33
from pipeline_v34 import Pipeline
from session_v34 import Sessions

pipeline = Pipeline(Sessions(workspace))
plan = pipeline.preview(token)
output = Path(plan['output_root']).resolve()

real_unlink = Path.unlink

def stop_after_removing_owner(path, *args, **kwargs):
    result = real_unlink(path, *args, **kwargs)
    if path.name == export_v33.STAGE_OWNER and path.parent.name.startswith('.building-' + plan['job_id'] + '-cleanup-'):
        assert path.parent.parent == output
        assert path.resolve() == path
        assert not list(path.parent.iterdir())
        os._exit(73)
    return result

with patch.object(Path, 'unlink', stop_after_removing_owner):
    pipeline.start(token, background=False)
"""


class InterruptedCleanupTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix='image-orderer-cleanup-')
        self.addCleanup(fixture.cleanup)
        base = Path(fixture.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(base / 'coordination')))
        photos = base / 'ME42 photos'
        self.output = base / 'out'
        self.workspace = base / 'workspace'
        photos.mkdir()
        self.output.mkdir()

        report = base / 'synthetic.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-M\tSYNTH00001\n', encoding='utf-8')
        self.source = photos / 'Red (1).png'
        Image.new('RGB', (2, 2), (150, 20, 90)).save(self.source)
        self.source_digest = sha256(self.source)

        sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(sessions)
        reports = Reports(sessions)
        reports.apply(reports.preview(report)['preview_id'])
        session = sessions.open_root(photos)
        sessions.set_output(self.output)
        self.plan = self.pipeline.exports.prepare(session['session_id'], slots=['MAIN'])

        self.stage = self.output / ('.building-' + self.plan['job_id'])
        self.payload = self.stage / STAGE_PAYLOAD
        owner = {
            'job_id': self.plan['job_id'],
            'signature': self.plan['signature'],
        }
        self.pipeline.exports._create_stage(self.stage, owner)
        self.payload.mkdir()
        self.pipeline.task_path(self.plan['job_id']).mkdir()
        expected = self.pipeline.exports._stage_outputs(self.plan)

        def record_temporary(path, file_id):
            self.pipeline.exports._record_partial(self.plan, self.stage, owner, expected, path, file_id)

        self.scratch = self.payload / 'ME42_ASIN_01.zip.partial'
        archive = BytesIO()
        write_batch(AppendOnly(archive), self.plan['entries'], lambda entry: Path(entry['source']))
        member_header = 30 + len(self.plan['entries'][0]['target'].encode('utf-8'))
        with create_partial(self.scratch, preparation_root=self.output, record_temporary=record_temporary) as (stream, _):
            stream.write(archive.getvalue()[:member_header + 8])

    def test_cleanup_interruption_does_not_block_retry(self):
        stage_id = self.stage.stat().st_ino
        process = subprocess.run(
            [sys.executable, '-B', '-c', INTERRUPT_CLEANUP, str(SCRIPTS), str(self.workspace), self.plan['preview_id']],
            capture_output=True, text=True, encoding='utf-8', timeout=45,
        )
        self.assertEqual(process.returncode, 73, process.stderr)
        self.assertFalse(self.stage.exists())
        retired, = self.output.glob(self.stage.name + '-cleanup-*')
        self.assertEqual(retired.stat().st_ino, stage_id)
        self.assertEqual(list(retired.iterdir()), [])
        job_id = self.plan['job_id']
        self.assertEqual(self.pipeline.task(job_id)['status'], 'package-failed')

        plan_record = self.pipeline.task_path(job_id) / 'plan-v33.json'
        original_plan = plan_record.read_bytes()
        task = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        self.assertEqual(plan_record.read_bytes(), original_plan)
        self.assertEqual(len(task['zip_files']), 1)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
            self.assertEqual(hashlib.sha256(archive.read('SYNTH00001.MAIN.png')).hexdigest(), self.source_digest)
        self.assertEqual(sha256(self.source), self.source_digest)
        self.assertFalse(self.stage.exists())

    def test_cleanup_directory_lock_does_not_block_output(self):
        real_rmdir = Path.rmdir
        blocked = []

        def delay_retired_directory(path):
            if path.name.startswith(self.stage.name + '-cleanup-') and not blocked:
                self.assertEqual(list(path.iterdir()), [])
                blocked.append(path)
                raise PermissionError('synthetic transient sharing violation')
            return real_rmdir(path)

        with patch.object(Path, 'rmdir', delay_retired_directory):
            task = self.pipeline.start(self.plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        self.assertFalse(self.stage.exists())
        self.assertEqual(len(blocked), 1)
        self.assertEqual(list(blocked[0].iterdir()), [])

    def test_unrecognized_file_prevents_moving_the_stage(self):
        foreign = self.payload / 'unrelated.txt'
        foreign.write_bytes(b'keep this file')
        bad_partial = b'unrelated bytes under the expected partial filename'
        self.scratch.rename(self.output / 'previously-registered-partial')
        self.scratch.write_bytes(bad_partial)
        task = self.pipeline.start(self.plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed')
        self.assertIn('移出保留项', task['error'])
        self.assertIn(str(foreign), task['error'])
        self.assertIn(str(self.scratch), task['error'])
        self.assertEqual(foreign.read_bytes(), b'keep this file')
        self.assertEqual(self.scratch.read_bytes(), bad_partial)
        self.assertTrue((self.stage / STAGE_OWNER).is_file())
        self.assertEqual(list(self.output.glob(self.stage.name + '-cleanup-*')), [])


if __name__ == '__main__':
    unittest.main()
