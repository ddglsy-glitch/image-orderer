"""Recovery of legacy CLI packages from frozen, previously published reports."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image
from openpyxl import Workbook

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

from image_zip import load_json, sha256
from rename_files import durable_json


AFTER_BUILD = r"""
from pathlib import Path
import os
import sys
import time
from unittest.mock import patch
scripts, barrier, *args = sys.argv[1:]
sys.path.insert(0, scripts)
import image_zip
from workflow import main

build = image_zip.build

def stop_after_report(*args, **kwargs):
    folder, report = build(*args, **kwargs)
    assert report['status'] == 'passed'
    if barrier:
        gate = Path(barrier)
        gate.touch()
        deadline = time.monotonic() + 20
        while not gate.with_suffix('.release').exists():
            assert time.monotonic() < deadline, 'fixture wait timed out'
            time.sleep(.01)
    os._exit(73)

with patch.object(image_zip, 'build', side_effect=stop_after_report):
    raise SystemExit(main(args))
"""


class LegacyPackageStatusTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='image-orderer-legacy-package-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.workspace = self.base / 'workspace'

    def inputs(self, version):
        folder = self.base / ('ME42 pictures v' + str(version))
        folder.mkdir()
        photo = folder / 'Red.png'
        Image.new('RGB', (9, 6), 'red').save(photo)
        order = {
            'format': 'glassbox-image-order', 'format_version': version, 'kind': 'confirmed',
            'folder_name': folder.name, 'product': 'ME42',
            'files': [{'path': photo.name, 'size': photo.stat().st_size, 'sha256': sha256(photo)}],
            'groups': [{'id': 'red', 'label': 'Red', 'order': [photo.name], 'excluded': [],
                        'confirmed': True, 'confirmed_at': '2025-01-01T00:00:00Z'}],
        }
        order.update({'unassigned': []} if version == 1 else {'unmarked_policy': 'keep', 'untouched': []})
        order_path = self.base / ('order-' + str(version) + '.json')
        mapping = self.base / ('mapping-' + str(version) + '.json')
        durable_json(order_path, order)
        durable_json(mapping, {'Red': ['SYNTH00001']})
        return photo, order_path, mapping

    def stop_child_command(self, photo, order, mapping, gate=None):
        return [sys.executable, '-B', '-X', 'utf8', '-c', AFTER_BUILD, str(SCRIPTS),
                str(gate) if gate else '', 'package', '--root', str(photo.parent),
                '--order', str(order), '--mapping', str(mapping), '--workspace', str(self.workspace)]

    def run_command(self, script, *args, expect=0):
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *map(str, args)],
                                encoding='utf8', capture_output=True, check=False, timeout=15)
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def status(self, job_id, script='workflow.py'):
        records = self.run_command(script, 'status', '--workspace', self.workspace)['recent_tasks']
        return next(row for row in records if row['task_id'] == job_id)

    def test_completed_v1_and_v2_reports_are_adopted_after_hard_exit(self):
        for version in (1, 2):
            with self.subTest(version=version):
                previous = set((self.workspace / 'tasks').glob('*/task.json'))
                photo, order, mapping = self.inputs(version)
                gate = self.base / ('report-ready-' + str(version))
                command = self.stop_child_command(photo, order, mapping, gate)
                with subprocess.Popen(command, encoding='utf8', stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    try:
                        deadline = time.monotonic() + 10
                        while not gate.exists():
                            self.assertIsNone(child.poll(), 'child exited before writing the report')
                            self.assertLess(time.monotonic(), deadline, 'child did not write the report')
                            time.sleep(.01)
                        journal, = set((self.workspace / 'tasks').glob('*/task.json')) - previous
                        prepared = journal.read_bytes()
                        self.assertEqual(self.status(journal.parent.name, 'workflow_v34.py')['status'], 'prepared')
                        self.assertEqual(journal.read_bytes(), prepared)
                    finally:
                        gate.with_suffix('.release').touch()
                    stdout, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 73, stdout + stderr)
                stale = load_json(journal)
                self.assertEqual(stale['status'], 'prepared')
                if version == 2:
                    # Earlier releases did not store the outer admission digest.
                    stale.pop('package_confirmation')
                    durable_json(journal, stale)
                report_file, = (journal.parent / 'packages').glob('*/report.json')
                archive, = report_file.parent.glob('*.zip')
                before = archive.stat().st_ino, archive.stat().st_mtime_ns, sha256(archive)
                original = photo.read_bytes()
                photo.unlink()
                photo.parent.rmdir()
                order.unlink()
                mapping.unlink()
                cli = 'workflow.py' if version == 1 else 'workflow_v31.py'
                recovered = self.status(stale['task_id'], cli)
                self.assertEqual(recovered['status'], 'packaged', recovered)
                self.assertEqual(recovered['zip_output'], str(archive.parent))
                self.assertEqual(recovered['packages'], load_json(report_file)['packages'])
                self.assertEqual(recovered['order'], str(journal.with_name('input-order.json')))
                self.assertEqual((archive.stat().st_ino, archive.stat().st_mtime_ns, sha256(archive)), before)
                with ZipFile(archive) as verified:
                    self.assertEqual(verified.read('SYNTH00001.MAIN.png'), original)
                self.assertEqual(self.status(stale['task_id'], 'workflow_v32.py'), recovered)

    def test_unknown_or_different_legacy_results_are_not_adopted(self):
        photo, order, mapping = self.inputs(version=2)
        child = subprocess.run(self.stop_child_command(photo, order, mapping),
                               encoding='utf8', capture_output=True, check=False, timeout=15)
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        journal, = (self.workspace / 'tasks').glob('*/task.json')
        report, = (journal.parent / 'packages').glob('*/report.json')
        archive, = report.parent.glob('*.zip')
        approved = {path: path.read_bytes() for path in (report, archive, report.with_name('plan.json'),
                                                         report.with_name('mapping.json'))}
        unknown = report.parent / 'unrelated.txt'
        unknown.write_text('outside this task', encoding='utf8')
        failed = self.status(journal.parent.name)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn('成果无法核验', failed['error'])
        state = journal.read_bytes()
        self.assertEqual(unknown.read_text(encoding='utf8'), 'outside this task')
        unknown.unlink()

        with ZipFile(archive, 'w') as modified:
            modified.writestr('SYNTH00001.MAIN.png', b'unrelated image contents')
        report_value = load_json(report)
        report_value['packages'][0].update(bytes=archive.stat().st_size, sha256=sha256(archive))
        durable_json(report, report_value)
        self.assertEqual(self.status(journal.parent.name)['status'], 'package-failed')
        self.assertEqual(journal.read_bytes(), state)

        # Even a self-consistent replacement plan and ZIP must match the outer confirmation.
        plan_path = report.with_name('plan.json')
        plan = load_json(plan_path)
        plan['entries'][0].update(asin='SYNTH00009', target='SYNTH00009.MAIN.png')
        plan['mapping']['red'] = ['SYNTH00009']
        durable_json(plan_path, plan)
        durable_json(report.with_name('mapping.json'), {'Red': ['SYNTH00009']})
        with ZipFile(archive, 'w') as modified:
            modified.writestr('SYNTH00009.MAIN.png', photo.read_bytes())
        report_value['packages'][0].update(bytes=archive.stat().st_size, sha256=sha256(archive))
        durable_json(report, report_value)
        self.assertEqual(self.status(journal.parent.name)['status'], 'package-failed')
        self.assertEqual(journal.read_bytes(), state)

        for path, content in approved.items():
            path.write_bytes(content)
        self.assertEqual(self.status(journal.parent.name)['status'], 'packaged')

    def test_partial_legacy_package_is_reported_as_interrupted_without_removing_files(self):
        photo, order, mapping = self.inputs(version=2)
        script = '''
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import image_zip
import workflow
def interrupt(entries, folder, *args, **kwargs):
    (Path(folder) / 'images-001.zip.partial').write_bytes(b'synthetic interrupted package')
    os._exit(73)
image_zip.write_archives = interrupt
raise SystemExit(workflow.main(sys.argv[2:]))
'''
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script, str(SCRIPTS), 'package',
                                '--root', str(photo.parent), '--order', str(order), '--mapping', str(mapping),
                                '--workspace', str(self.workspace)], capture_output=True, encoding='utf8', timeout=15)
        self.assertEqual(child.returncode, 73, child.stdout + child.stderr)
        journal, = (self.workspace / 'tasks').glob('*/task.json')
        partial, = journal.parent.glob('packages/*/*.partial')
        before = partial.read_bytes(), partial.stat().st_ino, partial.stat().st_mtime_ns
        self.assertEqual(load_json(journal)['status'], 'prepared')
        failed = self.status(journal.parent.name, 'workflow_v34.py')
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn('上次打包中断', failed['error'])
        self.assertEqual(self.status(journal.parent.name), failed)
        self.assertEqual((partial.read_bytes(), partial.stat().st_ino, partial.stat().st_mtime_ns), before)
        self.assertTrue(photo.is_file())

    def test_standalone_excel_mapping_uses_the_confirmed_product(self):
        photo, order, _ = self.inputs(version=2)
        workbook = Workbook()
        workbook.active.append(['sku', 'asin'])
        workbook.active.append(['ME42-Red-M', 'SYNTH00001'])
        workbook.active.append(['ME43-Red-M', 'SYNTH00002'])
        mapping = self.base / 'mapping.xlsx'
        workbook.save(mapping)
        workbook.close()
        args = ('check', '--root', photo.parent, '--order', order, '--mapping', mapping)
        self.assertEqual(self.run_command('image_zip.py', *args)['entries'][0]['asin'], 'SYNTH00001')
        self.assertEqual(self.run_command('image_zip.py', *args, '--spu', 'ME42')['entries'][0]['asin'], 'SYNTH00001')
        error = self.run_command('image_zip.py', *args, '--spu', 'ME43', expect=2)
        self.assertIn('指定款号与确认清单不同', error['error'])


if __name__ == '__main__':
    unittest.main()
