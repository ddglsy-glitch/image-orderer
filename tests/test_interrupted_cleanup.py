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

real_remove = export_v33.remove_file_verified

def stop_after_removing_owner(path, receipt):
    result = real_remove(path, receipt)
    if path.name == export_v33.STAGE_OWNER and path.parent.name.startswith('.building-' + plan['job_id'] + '-cleanup-'):
        assert path.parent.parent == output
        assert path.resolve() == path
        assert not list(path.parent.iterdir())
        os._exit(73)
    return result

with patch.object(export_v33, 'remove_file_verified', stop_after_removing_owner):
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
        from picture_move import remove_empty_directory_verified
        blocked = []

        def delay_retired_directory(path, directory_id):
            if path.name.startswith(self.stage.name + '-cleanup-') and not blocked:
                self.assertEqual(list(path.iterdir()), [])
                blocked.append(path)
                raise PermissionError('synthetic transient sharing violation')
            return remove_empty_directory_verified(path, directory_id)

        with patch('export_v33.remove_empty_directory_verified', delay_retired_directory):
            task = self.pipeline.start(self.plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'packaged', task.get('error'))
        self.assertFalse(self.stage.exists())
        self.assertEqual(len(blocked), 1)
        self.assertEqual(list(blocked[0].iterdir()), [])

    def completed_zip_bytes(self):
        archive = BytesIO()
        write_batch(AppendOnly(archive), self.plan['entries'], lambda entry: Path(entry['source']))
        return archive.getvalue()

    def test_complete_zip_comment_is_preserved_and_the_original_range_can_be_retried(self):
        completed = self.scratch.with_suffix('')
        self.scratch.rename(self.output / 'saved-prefix')
        completed.write_bytes(self.completed_zip_bytes())
        with ZipFile(completed, 'a') as archive:
            archive.comment = b'added after the output was written'
        modified = completed.read_bytes()

        failed = self.pipeline.start(self.plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertEqual(completed.read_bytes(), modified)
        kept = completed.rename(self.output / 'saved-with-comment.zip')
        retried = self.pipeline.retry_package(self.plan['job_id'], background=False)
        self.assertEqual(retried['status'], 'packaged', retried)
        self.assertEqual(kept.read_bytes(), modified)
        with ZipFile(retried['zip_files'][0]) as archive:
            self.assertEqual(archive.read('SYNTH00001.MAIN.png'), self.source.read_bytes())

    def test_expected_archive_name_outside_the_stage_payload_remains_untouched(self):
        self.scratch.rename(self.output / 'saved-prefix')
        self.payload.rmdir()
        unrelated = self.stage / self.scratch.with_suffix('').name
        contents = self.completed_zip_bytes()
        unrelated.write_bytes(contents)
        failed = self.pipeline.start(self.plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn(str(unrelated), failed['error'])
        self.assertEqual(unrelated.read_bytes(), contents)
        self.assertTrue((self.stage / STAGE_OWNER).exists())

    def test_matching_image_outside_the_stage_payload_is_preserved(self):
        plan = self.pipeline.exports.prepare(self.plan['session_id'], 'images', slots=['MAIN'])
        stage = self.output / ('.building-' + plan['job_id'])
        self.pipeline.exports._create_stage(stage, {'job_id': plan['job_id'], 'signature': plan['signature']})
        unrelated = stage / 'ASIN图片' / plan['entries'][0]['target']
        unrelated.parent.mkdir()
        unrelated.write_bytes(self.source.read_bytes())
        task = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'package-failed', task)
        self.assertEqual(unrelated.read_bytes(), self.source.read_bytes())
        self.assertIn(str(unrelated.parent), task['error'])

    def test_slot_cleanup_refuses_a_receipt_with_another_file_id_or_digest(self):
        from picture_move import remove_file_verified
        original = self.scratch.read_bytes()
        other = self.output / 'independent-file'
        other.write_bytes(original)
        other_info = other.stat()
        plan_id = self.plan['preview_id']
        job_id = self.plan['job_id']

        for field, stale_value in [('file_id', [other_info.st_dev, other_info.st_ino]),
                                   ('sha256', hashlib.sha256(b'outdated bytes').hexdigest())]:
            with self.subTest(field=field):
                def check_stale_receipt(path, receipt):
                    if path == self.scratch:
                        self.assertEqual(receipt['sha256'], hashlib.sha256(original).hexdigest())
                        receipt = {**receipt, field: stale_value}
                    return remove_file_verified(path, receipt)

                with patch('export_v33.remove_file_verified', check_stale_receipt):
                    if field == 'file_id':
                        failed = self.pipeline.start(plan_id, background=False)
                    else:
                        failed = self.pipeline.retry_package(job_id, background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
                self.assertEqual(self.scratch.read_bytes(), original)
                self.assertTrue((self.stage / STAGE_OWNER).is_file())
        completed = self.pipeline.retry_package(job_id, background=False)
        self.assertEqual(completed['status'], 'packaged', completed)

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
