"""Synthetic regressions for merge SKU conflicts and output provenance."""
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
from image_zip import InputError, load_json, sha256
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import identity, path_key
from session_v34 import Sessions


class MergeSkuReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-merge-review-')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(self.home / 'locks')}))
        self.workspace = self.home / 'workspace'
        self.output = self.home / 'out'
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        report = self.home / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\n'
                          'A1-Red-S\tB012345671\nB2-Red-S\tB012345672\n',
                          encoding='utf-8')
        catalog_data.update_catalog(report, self.workspace)

    def source(self, folder, color):
        path = self.home / folder / 'Red-1.png'
        path.parent.mkdir()
        self.write_image(path, color)
        return path.parent

    def write_image(self, path, color):
        Image.new('RGB', (4, 3), (color, 55, 115)).save(path)

    def choose(self, state, product):
        return self.sessions.update(state['session_id'],
            {'revision': state['revision'], 'layout': state['files'], 'product': product})

    def preview(self, *sources, session=None):
        return self.preparation.prepare('merge', sources=list(map(str, sources)),
                                        output_root=str(self.output), session_id=session)

    def merge(self, plan):
        task = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'merge-ready', task)
        return task, self.sessions.load(task['session_id'])

    def output_plan(self, state):
        return self.pipeline.exports.prepare(state['session_id'], 'package', colors=['Red'], slots=['MAIN'],
                                             output_root=self.output)

    def test_broken_report_allows_verifiable_file_preparation_and_refuses_unbound_output(self):
        first, other = self.source('A1 primary', 23), self.source('A1 additional', 27)
        draft = self.sessions.open_root(first)
        draft['files'][0].update(color='Verified Rose', position=3)
        self.sessions.persist(draft)
        pointer = self.workspace / 'catalog-current.json'
        contents = pointer.read_bytes()
        pointer.write_text('{broken report pointer', encoding='utf8')
        suffix = self.preparation.prepare('suffix', root=first, suffix='-', session_id=draft['session_id'])
        self.assertTrue(suffix['catalog_warning'])
        result = self.preparation.start(suffix['preview_id'], background=False)
        self.assertEqual(result['status'], 'renamed', result)
        row = self.sessions.load(draft['session_id'])['files'][0]
        self.assertEqual((Path(row['source_path']).name, row['color'], row['position']), ('Red-1-.png', 'Verified Rose', 3))
        self.assertEqual(self.preparation.undo(result['task_id'])['status'], 'undone')
        plan = self.preview(first, other)
        self.assertEqual((plan['merge_product'], plan['merge_catalog_version']), ('', None))
        self.assertIn('报告', plan['merge_product_warning'])
        task, state = self.merge(plan)
        self.assertEqual(state['product'], '')
        self.assertEqual({row['color'] for row in state['files']}, {'Verified Rose', 'Red'})
        self.assertEqual(sorted(sha256(path) for source in (first, other) for path in source.iterdir()),
                         sorted(sha256(path) for path in Path(task['destination']).iterdir()))
        with self.assertRaises(InputError):
            self.output_plan(state)
        pointer.write_bytes(contents)
        with self.assertRaises(InputError):
            self.output_plan(state)
        confirmed = self.sessions.confirm_product(state['session_id'], 'A1')
        self.assertEqual(self.output_plan(confirmed)['entries'][0]['asin'], 'B012345671')

    def test_draft_sku_does_not_hide_another_sources_inferred_sku(self):
        first = self.source('A1照片', 25)
        other = self.source('B2照片', 55)
        draft = self.sessions.open_root(first)
        plan = self.preview(first, other, session=draft['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(plan['merge_product'], '')
        _, state = self.merge(plan)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.output_plan(state)

        selected = self.choose(state, 'B2')
        job = self.pipeline.start(self.output_plan(selected)['preview_id'], background=False)
        self.assertEqual(job['status'], 'packaged', job)
        with ZipFile(job['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345672.MAIN.png'])

    def test_verified_draft_only_overrides_its_own_folder_inference(self):
        first = self.source('A1照片', 25)
        other = self.source('B2照片', 55)
        draft = self.choose(self.sessions.open_root(first), 'B2')
        plan = self.preview(first, other, session=draft['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['B2'])
        self.assertEqual(plan['merge_product'], 'B2')
        self.assertEqual(self.merge(plan)[1]['product'], 'B2')

    def test_parent_draft_cannot_override_a_child_sources_sku(self):
        parent = self.home / 'A1照片'
        parent.mkdir()
        child = self.source('A1照片/B2照片', 25)
        other = self.source('Unknown', 55)
        draft = self.sessions.open_root(parent)
        self.assertEqual(draft['product'], 'A1')

        plan = self.preview(child, other, session=draft['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['B2'])
        _, state = self.merge(plan)
        job = self.pipeline.start(self.output_plan(state)['preview_id'], background=False)
        self.assertEqual(job['status'], 'packaged', job)
        with ZipFile(job['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345672.MAIN.png'])

    def test_incomplete_child_confirmation_still_applies_to_its_original_photos(self):
        parent = self.home / 'A1 photographs'
        parent.mkdir()
        child = self.source('A1 photographs/nested', 25)
        original = child / 'Red-1.png'
        child_draft = self.sessions.confirm_product(self.sessions.open_root(child)['session_id'], 'B2')
        added = child / 'Red-2.png'
        self.write_image(added, 45)
        self.assertEqual(self.sessions.merge_source_product(child_draft, child), '')
        other = self.source('A1 alternate', 55)

        plan = self.preview(parent, other)
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(plan['merge_unresolved_sources'], [str(parent)])
        self.assertEqual(plan['merge_product'], '')
        claims = self.sessions.manual_source_claims(plan['rows'])
        self.assertEqual(claims[path_key(original)], {'product': 'B2', 'root': str(child), 'full_root': True})
        self.assertNotIn(path_key(added), claims)
        _, merged = self.merge(plan)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.output_plan(merged)

        # A later selection can update the original without assigning a product to the new photo.
        selected = self.sessions.open_root(child, paths=[original], session_id='sel-' + '8' * 32)
        self.sessions.confirm_product(selected['session_id'], 'A1')
        updated = self.preview(parent, other)
        self.assertEqual(updated['merge_product_candidates'], ['A1'])
        self.assertFalse(updated['merge_unresolved_sources'])
        self.assertEqual(updated['merge_product'], 'A1')

    def test_complete_nested_folder_keeps_its_whole_folder_product(self):
        parent = self.home / 'Unknown parent'
        parent.mkdir()
        child = self.source('Unknown parent/nested', 25)
        self.sessions.confirm_product(self.sessions.open_root(child)['session_id'], 'B2')
        other = self.source('Unknown alternate', 55)

        plan = self.preview(parent, other)
        self.assertEqual(plan['merge_product_candidates'], ['B2'])
        self.assertFalse(plan['merge_unresolved_sources'])
        self.assertEqual(plan['merge_product'], 'B2')
        self.assertEqual(self.merge(plan)[1]['product'], 'B2')

    def test_new_whole_confirmation_allows_older_inferred_draft_to_use_the_same_product(self):
        parent = self.home / 'A1 photographs'
        parent.mkdir()
        child = self.source('A1 photographs/nested', 25)
        original = child / 'Red-1.png'
        older = self.sessions.open_root(parent)
        self.assertNotIn('product_proof', older)
        self.sessions.confirm_product(self.sessions.open_root(child)['session_id'], 'B2')
        with self.assertRaisesRegex(InputError, '子目录.*B2'):
            self.output_plan(older)

        current = self.sessions.open_root(parent)
        self.sessions.confirm_product(current['session_id'], 'A1')
        plan = self.output_plan(older)
        result = self.pipeline.start(plan['preview_id'], background=False)
        with ZipFile(result['zip_files'][0]) as package:
            self.assertEqual(package.namelist(), ['B012345671.MAIN.png'])
            self.assertEqual(package.read('B012345671.MAIN.png'), original.read_bytes())

    def test_manual_claim_checks_every_link_against_the_proof_root(self):
        source = self.source('Proof root', 25)
        original = source / 'Red-1.png'
        inside = source / 'Red-2.png'
        outside = self.home / 'Red-3.png'
        self.sessions.confirm_product(self.sessions.open_root(source)['session_id'], 'B2')
        try:
            os.link(original, inside)
            os.link(original, outside)
        except OSError as exc:
            self.skipTest(f'Temporary filesystem does not support hard links: {exc}')
        rows = [{'source': str(photo), 'file_id': identity(photo), 'size': photo.stat().st_size, 'sha256': sha256(photo)}
                for photo in (original, inside, outside)]
        expected = {'product': 'B2', 'root': str(source), 'full_root': True}
        self.assertEqual(self.sessions.manual_source_claims(rows),
                         {path_key(original): expected, path_key(inside): expected})
        self.assertEqual(self.sessions.manual_source_claims(rows, include_full=False), {})

    def merge_confirmed_b2(self):
        first = self.source('A1照片', 25)
        other = self.source('Unknown', 55)
        draft = self.choose(self.sessions.open_root(first), 'B2')
        return self.merge(self.preview(first, other, session=draft['session_id']))

    def assert_sku_required(self, root):
        reopened = self.sessions.open_root(root)
        self.assertEqual(reopened['product'], '')
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.output_plan(reopened)
        return reopened

    def test_reopened_merge_compares_content_and_can_pick_a_new_sku(self):
        _, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        self.assertEqual(self.sessions.open_root(root)['product'], 'B2')
        path = root / 'Red-1.png'
        self.write_image(path, 98)
        reopened = self.assert_sku_required(root)
        selected = self.choose(reopened, 'A1')
        self.assertEqual(self.sessions.load(selected['session_id'])['product'], 'A1')
        self.assertEqual({row['asin'] for row in self.output_plan(selected)['entries']}, {'B012345671'})

    def test_byte_identical_replacement_still_requires_a_sku(self):
        task, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        path = root / 'Red-1.png'
        replacement = root / 'replacement.tmp'
        contents = path.read_bytes()
        original_id = identity(path)
        replacement.write_bytes(contents)
        replacement.replace(path)
        self.assertNotEqual(identity(path), original_id)
        self.assertEqual(path.read_bytes(), contents)
        self.assertTrue(task['merge_output_files'])
        self.assert_sku_required(root)

    def test_added_or_missing_photos_prevent_automatic_sku_on_reopen(self):
        _, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        added = root / 'Red-9.png'
        self.write_image(added, 90)
        with self.subTest(change='added'):
            self.assert_sku_required(root)
        added.unlink()
        (root / 'Red-1-2.png').unlink()
        with self.subTest(change='missing'):
            self.assert_sku_required(root)

    def test_legacy_merge_requires_original_draft_evidence(self):
        task, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        record = self.preparation.task_dir(task['task_id']) / 'task.json'
        legacy = load_json(record)
        del legacy['merge_output_files']
        durable_json(record, legacy)
        self.assertEqual(self.sessions.open_root(root)['product'], 'B2')
        self.sessions.file(state['session_id']).unlink()
        self.assert_sku_required(root)

    def test_legacy_conflicts_cannot_reuse_a_3_4_4_reduced_candidate_list(self):
        first = self.source('A1照片', 25)
        other = self.source('B2照片', 55)
        draft = self.sessions.open_root(first)
        task, state = self.merge(self.preview(first, other, session=draft['session_id']))
        job = self.preparation.task_dir(task['task_id'])
        legacy_task = load_json(job / 'task.json')
        del legacy_task['merge_output_files']
        durable_json(job / 'task.json', legacy_task)
        legacy_plan = load_json(job / 'plan.json')
        legacy_plan.update(version='3.4.4', merge_product='A1', merge_product_candidates=['A1'])
        durable_json(job / 'plan.json', legacy_plan)
        self.assert_sku_required(state['root'])

    def test_empty_legacy_candidates_do_not_become_a_stale_row_sku(self):
        first = self.source('Unknown source', 25)
        other = self.source('Other source', 55)
        draft = self.choose(self.sessions.open_root(first), 'B2')
        self.write_image(first / 'Red-1.png', 99)
        plan = self.preview(first, other, session=draft['session_id'])
        self.assertEqual(plan['merge_product_candidates'], [])
        self.assertEqual(plan['rows'][0]['product'], 'B2')
        task, state = self.merge(plan)
        task_path = self.preparation.task_dir(task['task_id']) / 'task.json'
        legacy = load_json(task_path)
        del legacy['merge_output_files']
        durable_json(task_path, legacy)
        plan_path = task_path.with_name('plan.json')
        plan['version'] = '3.4.4'
        durable_json(plan_path, plan)
        with self.subTest(version='3.4.4'):
            self.assert_sku_required(state['root'])
        del plan['merge_product_candidates']
        plan['version'] = '3.4.3'
        durable_json(plan_path, plan)
        with self.subTest(version='3.4.3'):
            self.assert_sku_required(state['root'])

    def test_unchanged_merged_directory_can_keep_sku_for_selected_files(self):
        _, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        path = root / 'Red-1.png'
        subset = self.sessions.open_root(root, paths=[path], session_id='sel-' + '1' * 32)
        self.assertEqual(subset['input_mode'], 'selected-files')
        self.assertEqual([row['source_path'] for row in subset['files']], [str(path)])
        self.assertEqual(subset['product'], 'B2')
        self.assertEqual({row['asin'] for row in self.output_plan(subset)['entries']}, {'B012345672'})

    def test_changed_unselected_merge_photo_prevents_inheritance(self):
        _, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        path = root / 'Red-1.png'
        self.write_image(root / 'Red-1-2.png', 98)
        subset = self.sessions.open_root(root, paths=[path], session_id='sel-' + '2' * 32)
        self.assertEqual([row['source_path'] for row in subset['files']], [str(path)])
        self.assertEqual(subset['product'], '')
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.output_plan(subset)

    def test_merge_again_does_not_inherit_from_a_stale_full_or_subset_draft(self):
        _, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        subset = self.sessions.open_root(root, paths=[root / 'Red-1.png'], session_id='sel-' + '3' * 32)
        self.assertEqual(subset['product'], 'B2')
        self.write_image(root / 'Red-1-2.png', 99)
        other = self.source('Another folder', 64)

        plan = self.preview(root, other, session=subset['session_id'])
        self.assertEqual(plan['merge_product_candidates'], [])
        self.assertEqual(plan['merge_product'], '')
        _, reopened = self.merge(plan)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.output_plan(reopened)

        confirmed = self.choose(self.sessions.open_root(root), 'A1')
        plan = self.preview(root, other, session=confirmed['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['A1'])
        self.assertEqual(plan['merge_product'], 'A1')

    def test_merge_again_can_reuse_provenance_of_unchanged_source_with_subset(self):
        _, state = self.merge_confirmed_b2()
        root = Path(state['root'])
        subset = self.sessions.open_root(root, paths=[root / 'Red-1.png'], session_id='sel-' + '4' * 32)
        self.sessions.file(state['session_id']).unlink()
        other = self.source('Another folder', 64)

        plan = self.preview(root, other, session=subset['session_id'])
        self.assertEqual(plan['merge_product_candidates'], ['B2'])
        self.assertEqual(plan['merge_product'], 'B2')


if __name__ == '__main__':
    unittest.main()
