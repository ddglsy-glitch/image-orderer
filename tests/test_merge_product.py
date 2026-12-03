"""Verify merge product precedence using synthetic sessions and ASIN mappings."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
sys.path.insert(0, str(Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()))

import catalog_data
from image_zip import InputError, sha256
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v34 import Sessions


class MergeProductTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-merge-product-')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.home / 'coordination')))
        self.workspace = self.home / 'workspace'
        self.output = self.home / 'out'
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        self.catalog()

    def catalog(self, b2_asin='B012345672'):
        report = self.home / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\n'
                          f'A1-Red-S\tB012345671\nB2-Red-S\t{b2_asin}\n',
                          encoding='utf-8')
        catalog_data.update_catalog(report, self.workspace)

    def source(self, folder, value):
        path = self.home / folder / 'Red-1.png'
        path.parent.mkdir(exist_ok=True)
        Image.new('RGB', (5, 4), (value, 95, 125)).save(path)
        return path.parent

    def choose(self, state, product):
        return self.sessions.update(state['session_id'],
            {'revision': state['revision'], 'layout': state['files'], 'product': product})

    def preview(self, *sources, session=None):
        return self.preparation.prepare('merge', sources=list(map(str, sources)),
                                        output_root=str(self.output), session_id=session)

    def merge(self, plan):
        result = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(result.get('status'), 'merge-ready', result)
        return self.sessions.load(result['session_id'])

    def assert_output_asins(self, state, expected):
        output = self.pipeline.exports.prepare(state['session_id'], 'package', colors=['Red'], slots=['MAIN'],
                                               output_root=self.output)
        self.assertEqual({entry['asin'] for entry in output['entries']}, {expected})
        return output

    def test_merge_uses_source_draft_instead_of_first_folder_name_on_create_and_reopen(self):
        first = self.source('A1照片', 25)
        second = self.source('Source unknown', 52)
        draft = self.sessions.open_root(first)
        self.assertEqual(draft['product'], 'A1')
        draft = self.choose(draft, 'B2')
        same_name = first / 'Red-1.png'
        self.sessions.remember_colors([{'destination': str(same_name), 'sha256': sha256(same_name),
                                        'color': 'Red', 'product': 'A1'}], 'unrelated-batch')

        plan = self.preview(first, second, session=draft['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['B2'])
        self.assertEqual(plan['merge_product'], 'B2')
        merged = self.merge(plan)
        self.assertEqual(merged['product'], 'B2')
        output = self.assert_output_asins(merged, 'B012345672')
        job = self.pipeline.start(output['preview_id'], background=False)
        self.assertEqual(job['status'], 'packaged', job)
        with ZipFile(job['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345672.MAIN.png'])
        self.assertEqual(merged['catalog_version'], plan['merge_catalog_version'])
        for row in plan['rows']:
            self.assertEqual(sha256(row['source']), row['sha256'])
            self.assertEqual(sha256(row['destination']), row['sha256'])

        # Rebuild from the generated folder name, which still starts with A1.
        reopened = self.sessions.open_root(merged['root'])
        self.assertEqual(reopened['product'], 'B2')
        self.assert_output_asins(reopened, 'B012345672')

    def test_distinct_source_drafts_require_product_choice_even_after_rebuild(self):
        first = self.source('A1照片', 25)
        second = self.source('Another source', 52)
        one = self.sessions.open_root(first)
        self.choose(self.sessions.open_root(second), 'B2')
        plan = self.preview(first, second, session=one['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(plan['merge_product'], '')
        merged = self.merge(plan)
        self.assertEqual(merged['product'], '')
        reopened = self.sessions.open_root(merged['root'])
        self.assertEqual(reopened['product'], '')
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.assert_output_asins(merged, 'B012345672')
        self.assert_output_asins(self.choose(merged, 'B2'), 'B012345672')

    def test_preview_is_rejected_when_report_switches_before_copy(self):
        first, second = self.source('A1照片', 25), self.source('Source unknown', 52)
        plan = self.preview(first, second)
        self.catalog('B012345673')
        with self.assertRaisesRegex(InputError, '商品报告已变化'):
            self.preparation.start(plan['preview_id'], background=False)
        self.assertFalse(Path(plan['destination']).exists())

    def test_replaced_file_does_not_inherit_old_draft_product(self):
        first = self.source('A1照片', 25)
        second = self.source('Source unknown', 52)
        draft = self.choose(self.sessions.open_root(first), 'B2')
        self.source(first.name, 99)
        plan = self.preview(first, second, session=draft['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['A1'])
        self.assert_output_asins(self.merge(plan), 'B012345671')


if __name__ == '__main__':
    unittest.main()
