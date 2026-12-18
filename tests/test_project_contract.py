"""Check the standalone checkout without a local workspace or a remote."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/scripts'))
from local_app_v34 import LocalServer
from pipeline_v34 import Pipeline
from session_v34 import Sessions, VERSION


class ProjectContractTests(unittest.TestCase):
    def test_current_version_agrees_across_desktop_cli_and_source_distribution(self):
        self.assertEqual(json.loads((ROOT / 'provenance.json').read_bytes())['version'], VERSION)
        self.assertEqual(LocalServer.version, VERSION)
        self.assertEqual(Sessions.version, VERSION)
        self.assertEqual(Pipeline.version, VERSION)
        self.assertIn(VERSION, Pipeline.supported_versions)
        self.assertIn('3.4.9', Pipeline.supported_versions)
        self.assertIn('3.5.0', Pipeline.supported_versions)
        for file, prefix in [('docs/usage.md', '# 图序 '),
                             ('host/ImageOrderer.cs', 'Text = "图序 '),
                             ('app/assets/image-orderer-v34.html', '<title>图序 ')]:
            with self.subTest(file=file):
                self.assertIn(prefix + VERSION + ' ', (ROOT / file).read_text(encoding='utf-8'))

    def test_downloads_and_private_state_are_ignored_without_hiding_source_files(self):
        checkout = Path(self.enterContext(TemporaryDirectory()))
        shutil.copyfile(ROOT / '.gitignore', checkout / '.gitignore')
        private = {
            '.local/workspace/item.json', '.local/templates/amazon_white_1244x1610_v02.jpg',
            '.venv/pyvenv.cfg', 'work/tasks/v3-123/task.json',
            'work/sessions-v3/123/session.json', 'work/prep-tasks-v33/123/task.json',
            'work/sessions-selected-v34/123/session.json', 'work/desktop-resume/3.5.json',
            'work/liquidation-previews/preview.json', 'out/清算图包-123/record.json',
            '本机/款号-已确认排序-2000-01-01.json', '款号-排序草稿-2000-01-01.json',
            '款号-已确认清单-2000-01-01.json', '款号-标记草稿-2000-01-01.json',
            '下载/款号-草稿.json.crdownload', '样图.png', '报告.xlsx', '图片.zip', '.env.local',
            'app/assets/custom.jpg', 'other/liquidation-white-1244x1610.jpg',
        }
        for stem in ('款号-草稿', '款号-确认清单', '款号-按位置确认单-v5', '款号-未保存排图-查看备份',
                     'order', 'a.image-orderer-draft', 'b.image-orderer-runtime'):
            private.update('下载/' + stem + suffix for suffix in ('.json', ' (10).json'))
        visible = {'host/sdk.json', 'provenance.json', 'requirements.txt', 'rules.json',
                   'app/assets/liquidation-white-1244x1610.jpg',
                   'docs/确认清单格式.md', 'app/assets/reorder-review.js', 'tests/test_project_contract.py'}
        env = dict(os.environ)
        subprocess.run(['git', 'init', '-q', str(checkout)], check=True, env=env)
        output = subprocess.check_output(
            ['git', '-C', str(checkout), '-c', 'core.excludesFile=' + os.devnull,
             'check-ignore', '--no-index', '-z', '--stdin'],
            input=('\0'.join(sorted(private | visible)) + '\0').encode(), env=env)
        self.assertEqual(set(output.decode().rstrip('\0').split('\0')), private)
