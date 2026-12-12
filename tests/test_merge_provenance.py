"""Exercise SKU provenance with synthetic images and real ZIP output."""
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

import catalog_data
import archive_stage
from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import identity, path_key
from session_v34 import Sessions


class MergeProvenanceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-merge-proof-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(self.root / 'locks')}))
        self.output = self.root / 'output'
        self.output.mkdir()
        self.sessions = Sessions(self.root / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)
        self.drops = Drops(self.sessions)
        report = self.root / 'catalog.tsv'
        report.write_text('seller-sku\tasin1\nA1-Red-S\tB012345671\nB2-Red-S\tB012345672\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)

    def write_image(self, path, color):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', (6, 4), (color, 55, 115)).save(path)
        return path

    def merge_plan(self, *sources, state=None):
        return self.preparation.prepare(
            'merge', sources=[str(path) for path in sources], output_root=str(self.output),
            session_id=state['session_id'] if state else None)

    def merged(self):
        first = self.write_image(self.root / 'B2 photos' / 'Red-1.png', 30)
        other = self.write_image(self.root / 'Other photos' / 'Red-2.png', 80)
        plan = self.merge_plan(first.parent, other.parent)
        task = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'merge-ready', task)
        return self.sessions.load(task['session_id']), task

    def slot_plan(self, state, slot='MAIN'):
        return self.pipeline.exports.prepare(
            state['session_id'], 'package', colors=['Red'], slots=[slot], output_root=self.output)

    def start(self, plan):
        return self.pipeline.start(plan['preview_id'], background=False)

    def assert_zip(self, task, expected):
        self.assertEqual(task['status'], 'packaged', task)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), list(expected))
            for name, source in expected.items():
                self.assertEqual(archive.read(name), source.read_bytes())

    def test_merge_colors_follow_the_registered_copy_without_labeling_another_product(self):
        program = 'workflow_v34.py'
        original = self.write_image(self.root / 'A1 source' / '01.png', 18)
        alternate = self.write_image(self.root / 'A1 alternate' / 'Red-2.png', 41)
        foreign = self.root / 'B2 separate' / original.name
        foreign.parent.mkdir()
        copyfile(original, foreign)
        self.assertEqual(sha256(original), sha256(foreign))
        self.assertNotEqual(identity(original), identity(foreign))
        source = self.retained_cli(program, 'open', '--root', original.parent)
        row, = source['files']
        self.assertIsNone(row['color'])
        self.sessions.update(source['session_id'], {'revision': source['revision'], 'layout': [
            {**row, 'color': 'Red', 'position': 1},
        ]})

        approved = self.retained_cli(program, 'merge-preview', '--folder', original.parent,
                                     '--folder', alternate.parent, '--output-root', self.output)
        delivered = self.retained_cli(program, 'merge-run', '--preview-id', approved['preview_id'])
        self.assertEqual(delivered['status'], 'merge-ready')
        merged_root = Path(delivered['destination'])
        copy = merged_root / original.name
        self.assertEqual(copy.read_bytes(), original.read_bytes())
        self.assertNotEqual(identity(copy), identity(original))

        def row_for(state, path):
            return next(row for row in state['files'] if Path(row['source_path']) == path)

        real = self.retained_cli(program, 'open', '--root', merged_root)
        self.assertEqual(real['product'], 'A1')
        copy_row = row_for(real, copy)
        self.assertEqual((copy_row['color'], copy_row['position']), ('Red', 1))

        spare = self.write_image(self.root / 'B2 alternate' / 'Red-2.png', 71)
        preview = self.retained_cli(program, 'merge-preview', '--folder', foreign.parent,
                                    '--folder', spare.parent, '--output-root', self.output)
        outside = next(row for row in preview['rows'] if Path(row['source']) == foreign)
        self.assertIsNone(outside['color'])
        self.assertFalse(outside.get('color_candidates'))

        separate = self.retained_cli(program, 'open', '--root', foreign.parent)
        self.assertEqual(separate['product'], 'B2')
        other_row = row_for(separate, foreign)
        self.assertEqual((other_row['color'], other_row['position']), (None, None))
        self.assertFalse(other_row.get('color_candidates'))

        hints = self.sessions.hints()
        key = self.sessions.hint_key(copy.name, sha256(copy))
        hints[key] = {'colors': ['Red'], 'batches': [delivered['task_id']]}
        durable_json(self.sessions.hints_file, hints)
        legacy = row_for(self.retained_cli(program, 'open', '--root', foreign.parent), foreign)
        self.assertEqual((legacy['color'], legacy['position']), (None, None))
        self.assertFalse(legacy.get('color_candidates'))

        held = copy.rename(self.root / 'registered-copy.png')
        copyfile(held, copy)
        self.assertNotEqual(identity(held), identity(copy))
        pending = self.retained_cli(program, 'open', '--root', merged_root, expect=2)
        review = pending['reorder_review']
        self.assertEqual(review['changes'][0]['from_slots'], ['PT01'])
        self.assertEqual((review['previous_product'], review['product']), ('A1', ''))
        replaced = self.retained_cli(program, 'open', '--root', merged_root, '--confirm-reorder', review['review_id'])
        copy_row = row_for(replaced, copy)
        self.assertEqual((copy_row['color'], copy_row['position']), (None, None))
        self.assertFalse(copy_row.get('color_candidates'))
        self.assertEqual(sha256(copy), sha256(held))

    def test_later_merge_original_confirmation_blocks_live_reopened_and_approved_drafts(self):
        main = self.write_image(self.root / 'A1 source' / 'Red-1.png', 20)
        other = self.write_image(self.root / 'A1 alternate' / 'Red-2.png', 90)
        merged = self.start_merge(main.parent, other.parent)
        self.assertEqual(merged['product'], 'A1')
        main_copy = Path(merged['root']) / main.name
        published = self.start(self.slot_plan(merged))
        self.assert_zip(published, {'B012345671.MAIN.png': main})
        archive = Path(published['zip_files'][0])
        before = archive.read_bytes(), archive.stat().st_mtime_ns
        ordinary_retry = self.pipeline.prepare(merged['session_id'], 'package', output_root=self.output)
        with patch('archive_stage.write_batch', side_effect=OSError('synthetic ZIP failure')):
            failed = self.start(ordinary_retry)
        self.assertEqual(failed['status'], 'package-failed')
        merged = self.sessions.load(merged['session_id'])
        slot = self.slot_plan(merged)
        ordinary = self.pipeline.prepare(merged['session_id'], 'package', output_root=self.output)

        source = self.sessions.open_root(main.parent)
        self.sessions.confirm_product(source['session_id'], 'B2')

        reopened = self.sessions.open_root(merged['root'])
        drop = self.drops.preview([merged['root']])
        rebuilt = self.drops.apply(drop['preview_id'], 'new')['session']
        for state in (self.sessions.present_product(merged), reopened, rebuilt):
            self.assertEqual(state['product'], '')
            self.assertIn('合并原图已确认属于其他款号（B2）', state['product_warning'])
            with self.assertRaisesRegex(InputError, '合并原图已确认属于'):
                self.slot_plan(state)
            with self.assertRaisesRegex(InputError, '合并原图已确认属于'):
                self.pipeline.prepare(state['session_id'], 'package', output_root=self.output)
        for plan in (slot, ordinary):
            with self.assertRaisesRegex(InputError, '合并原图已确认属于'):
                self.start(plan)
            self.assertFalse(Path(plan['delivery_root']).exists())
        with self.assertRaisesRegex(InputError, '合并原图已确认属于'):
            self.pipeline.retry_package(failed['task_id'], background=False)
        self.assertFalse(Path(ordinary_retry['delivery_root']).exists())
        following = self.write_image(self.root / 'A1 follow up' / 'Red-8.png', 100)
        next_merge = self.merge_plan(merged['root'], following.parent)
        self.assertEqual(next_merge['merge_product'], '')
        self.assertIn('B2', next_merge['merge_product_candidates'])

        self.assertEqual(self.pipeline.task(published['task_id'])['status'], 'packaged')
        self.assertEqual((archive.read_bytes(), archive.stat().st_mtime_ns), before)
        explicit = self.sessions.confirm_product(rebuilt['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(explicit)), {'B012345671.MAIN.png': main_copy})

    def test_merge_source_claim_follows_registered_copy_rename_but_not_an_independent_file(self):
        main = self.write_image(self.root / 'A1 first' / 'Red-1.png', 10)
        other = self.write_image(self.root / 'A1 second' / 'Red-2.png', 20)
        merged = self.start_merge(main.parent, other.parent)
        unrelated = self.root / 'A1 separate' / main.name
        unrelated.parent.mkdir()
        unrelated.write_bytes(main.read_bytes())
        independent = self.sessions.open_root(unrelated.parent)
        rename = self.preparation.prepare('suffix', root=merged['root'], suffix='-7', session_id=merged['session_id'])
        self.assertEqual(self.preparation.start(rename['preview_id'], background=False)['status'], 'renamed')
        copy = Path(merged['root']) / 'Red-1-7.png'
        self.assertEqual(copy.read_bytes(), main.read_bytes())

        selected = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        self.sessions.confirm_product(selected['session_id'], 'B2')
        current = self.sessions.load(merged['session_id'])
        with self.assertRaisesRegex(InputError, '合并原图已确认属于'):
            self.slot_plan(current)
        self.assert_zip(self.start(self.slot_plan(independent)), {'B012345671.MAIN.png': unrelated})

    def start_merge(self, *sources):
        preview = self.merge_plan(*sources)
        task = self.preparation.start(preview['preview_id'], background=False)
        self.assertEqual(task['status'], 'merge-ready', task)
        return self.sessions.load(task['session_id'])

    def case_variant_sources(self, *, independent, confirm_upper=True):
        def activate(name, products):
            path = self.root / f'{name}.tsv'
            path.write_text('SKU\tASIN\n' + ''.join(f'{sku}-Red-S\t{asin}\n' for sku, asin in products), encoding='utf8')
            return catalog_data.update_catalog(path, self.sessions.workspace)[0]['version']

        upper, lower = ('A1', 'B012345671'), ('a1', 'B012345672')
        witnessed = activate('source-cases', [upper, lower] if independent else [upper])
        first = self.write_image(self.root / 'A1 confirmed' / 'Red-1.png', 15)
        upper_state = self.sessions.open_root(first.parent)
        if confirm_upper:
            upper_state = self.sessions.confirm_product(upper_state['session_id'], upper[0])
        if independent:
            reduced = activate('upper-only', [upper])
            upper_state = self.sessions.switch_catalog(upper_state['session_id'], reduced, upper_state['revision'])
            self.assertEqual(upper_state['exact_product_catalog_version'], witnessed)
        activate('lower-only', [lower])
        second = self.write_image(self.root / 'a1 other' / 'Red-2.png', 72)
        lower_state = self.sessions.open_root(second.parent)
        lower_state = self.sessions.confirm_product(lower_state['session_id'], lower[0])
        self.assertNotIn('exact_product_catalog_version', lower_state)
        activate('final-upper', [upper])
        return (first, upper_state), (second, lower_state)

    def test_drop_respects_split_case_evidence_on_either_side(self):
        (first, upper), (second, lower) = self.case_variant_sources(independent=True)
        for (target, own), (source, other) in (((upper, first), (second, 'a1')), ((lower, second), (first, 'A1'))):
            with self.subTest(target=target['product'], source=other):
                original = self.start(self.slot_plan(target))
                asin = 'B012345671' if target is upper else 'B012345672'
                self.assert_zip(original, {asin + '.MAIN.png': own})
                preview = self.drops.preview([str(source)], target['session_id'])
                self.assertEqual(preview['product_conflicts'], [{'source': str(source.parent), 'product': other}])
                applied = self.drops.apply(preview['preview_id'])['session']
                self.assertEqual(applied['product'], '')
                self.assertIn(other, applied['product_warning'])
                with self.assertRaisesRegex(InputError, '补图来源款号与当前款号不同'):
                    self.slot_plan(applied)
                self.assertEqual(self.pipeline.task(original['task_id'])['zip_files'], original['zip_files'])

    def test_existing_supplement_rechecks_earlier_source_claim_against_target_evidence(self):
        (first, upper), (second, _) = self.case_variant_sources(independent=True, confirm_upper=False)

        def source_only(state, candidate, version=None):
            if not candidate:
                return False
            return self.sessions.resolve_source_product(self.sessions.catalog(state['catalog_version']),
                                                        candidate, version) == state['product']

        with patch.object(self.sessions, 'same_product', side_effect=source_only):
            preview = self.drops.preview([str(second)], upper['session_id'])
            self.assertEqual(preview['product_conflicts'], [])
            applied = self.drops.apply(preview['preview_id'])['session']
            self.assertEqual(applied['product'], 'A1')
        refreshed = self.sessions.present_product(self.sessions.load(upper['session_id']))
        self.assertEqual(refreshed['product'], '')
        self.assertIn('补图来源已经确认', refreshed['product_warning'])
        with self.assertRaisesRegex(InputError, '补图来源已经确认.*a1'):
            self.slot_plan(refreshed)
        self.assertTrue(first.is_file() and second.is_file())
        self.assertFalse(list(self.output.iterdir()))

    def test_merge_combines_case_evidence_before_canonicalizing_individual_sources(self):
        (first, _), (second, _) = self.case_variant_sources(independent=True)
        for sources in ((first.parent, second.parent), (second.parent, first.parent)):
            with self.subTest(sources=sources):
                preview = self.merge_plan(*sources)
                self.assertEqual(preview['merge_product_candidates'], ['A1', 'a1'])
                self.assertEqual(preview['merge_unresolved_sources'], [str(second.parent)])
                self.assertEqual(preview['merge_product'], '')
                copied = self.preparation.start(preview['preview_id'], background=False)
                self.assertEqual(copied['status'], 'merge-ready', copied)
                state = self.sessions.load(copied['session_id'])
                self.assertEqual(state['product'], '')
                with self.assertRaisesRegex(InputError, '明确款号'):
                    self.slot_plan(state)

    def test_case_aliases_without_split_evidence_still_merge_and_supplement(self):
        (first, _), (second, _) = self.case_variant_sources(independent=False)
        preview = self.merge_plan(first.parent, second.parent)
        self.assertEqual(preview['merge_product_candidates'], ['A1'])
        self.assertEqual(preview['merge_unresolved_sources'], [])
        self.assertEqual(preview['merge_product'], 'A1')
        copied = self.preparation.start(preview['preview_id'], background=False)
        self.assertEqual(copied['status'], 'merge-ready', copied)
        merged = self.sessions.load(copied['session_id'])
        self.assert_zip(self.start(self.slot_plan(merged)), {'B012345671.MAIN.png': first})
        self.assert_zip(self.start(self.slot_plan(merged, 'PT01')), {'B012345671.PT01.png': second})
        target = self.write_image(self.root / 'A1 new target' / 'Red-1.png', 40)
        inferred = self.sessions.open_root(target.parent)
        preview = self.drops.preview([str(second)], inferred['session_id'])
        self.assertEqual(preview['product_conflicts'], [])
        dropped = self.drops.apply(preview['preview_id'])['session']
        self.assertEqual(dropped['product'], 'A1')
        layout = [{**row, 'position': 2} if row.get('drop_origin') else row for row in dropped['files']]
        dropped = self.sessions.update(dropped['session_id'], {'revision': dropped['revision'], 'layout': layout})
        self.assert_zip(self.start(self.slot_plan(dropped, 'PT01')), {'B012345671.PT01.png': second})

    def test_source_catalog_keeps_distinct_case_siblings_out_of_reopen_merge_and_drop(self):
        report = self.root / 'two-siblings.tsv'
        report.write_text('SKU\tASIN\nA1-Red-S\tB012345671\na1-Red-S\tB012345672\n', encoding='utf8')
        old, _ = catalog_data.update_catalog(report, self.sessions.workspace)
        main = self.write_image(self.root / 'A1 first source' / 'Red-1.png', 21)
        other = self.write_image(self.root / 'A1 second source' / 'Red-2.png', 31)
        for source in (main, other):
            original = self.sessions.open_root(source.parent)
            confirmed = self.sessions.confirm_product(original['session_id'], 'A1')
            self.assertEqual(confirmed['catalog_version'], old['version'])
        historical = self.start_merge(main.parent, other.parent)
        self.assertEqual(historical['product'], 'A1')
        published = self.start(self.slot_plan(historical))
        self.assert_zip(published, {'B012345671.MAIN.png': main})

        report = self.root / 'only-other-sibling.tsv'
        report.write_text('SKU\tASIN\na1-Red-S\tB012345672\n', encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)

        # An older merge could have incorrectly resolved the initial A1
        # evidence against the then-current a1 report before publishing copies.
        with patch.object(self.sessions, 'resolve_source_product',
                          side_effect=lambda catalog, product, version: catalog_data.resolve_product(catalog, product)):
            wrongly_inherited = self.start_merge(main.parent, other.parent)
        self.assertEqual(wrongly_inherited['product'], 'a1')
        self.assertIn('A1', self.sessions.present_product(wrongly_inherited)['product_warning'])
        with self.assertRaisesRegex(InputError, 'A1'):
            self.slot_plan(wrongly_inherited)

        for folder in (main.parent, Path(historical['root']), Path(wrongly_inherited['root'])):
            with self.subTest(reopened=folder):
                preview = self.drops.preview([str(folder)])
                reopened = self.drops.apply(preview['preview_id'], 'new')['session']
                self.assertEqual(reopened['product'], '')
                with self.assertRaisesRegex(InputError, '(?:明确|重新确认)款号'):
                    self.slot_plan(reopened)
        self.assert_zip(self.pipeline.task(published['task_id']), {'B012345671.MAIN.png': main})

        planned = self.merge_plan(main.parent, other.parent)
        self.assertEqual(planned['merge_product'], '')
        self.assertEqual(set(planned['merge_unresolved_sources']), {str(main.parent), str(other.parent)})
        copied = self.preparation.start(planned['preview_id'], background=False)
        self.assertEqual(copied['status'], 'merge-ready')
        with self.assertRaisesRegex(InputError, '明确款号'):
            self.slot_plan(self.sessions.load(copied['session_id']))

        destination = self.write_image(self.root / 'a1 target' / 'Red-8.png', 81)
        target = self.sessions.open_root(destination.parent)
        self.assertEqual(target['product'], 'a1')
        before = self.drops.preview([str(main)], target['session_id'])
        self.assertEqual(before['product_conflicts'], [{'source': str(main.parent), 'product': 'A1'}])
        received = self.drops.apply(before['preview_id'])['session']
        self.assertIn('A1', received['product_warning'])
        with self.assertRaisesRegex(InputError, 'A1'):
            self.slot_plan(received)

    def test_inherited_and_merged_drafts_retain_their_sources_exact_case_across_switches(self):
        report = self.root / 'independent-products.tsv'
        report.write_text('SKU\tASIN\nA1-Red-S\tB012345671\na1-Red-S\tB012345672\n', encoding='utf8')
        original, _ = catalog_data.update_catalog(report, self.sessions.workspace)
        main = self.write_image(self.root / 'A1 main source' / 'Red-1.png', 35)
        alternate = self.write_image(self.root / 'A1 alternate source' / 'Red-2.png', 55)
        for path in (main, alternate):
            draft = self.sessions.open_root(path.parent)
            self.sessions.confirm_product(draft['session_id'], 'A1')

        only_a1 = self.root / 'a1-exact-only.tsv'
        only_a1.write_text('SKU\tASIN\nA1-Red-S\tB012345673\n', encoding='utf8')
        intermediate, _ = catalog_data.update_catalog(only_a1, self.sessions.workspace)
        inherited = self.sessions.open_root(main.parent)
        plan = self.merge_plan(main.parent, alternate.parent)
        self.assertEqual(plan['merge_exact_catalog_version'], original['version'])
        job = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(job['status'], 'merge-ready', job)
        merged = self.sessions.load(job['session_id'])
        reopened = self.sessions.open_root(merged['root'])
        for draft in (inherited, merged, reopened):
            self.assertEqual(draft['product'], 'A1')
            self.assertEqual(draft['catalog_version'], intermediate['version'])

        only_other = self.root / 'other-only.tsv'
        only_other.write_text('SKU\tASIN\na1-Red-S\tB012345672\n', encoding='utf8')
        target, _ = catalog_data.update_catalog(only_other, self.sessions.workspace)
        for draft in (inherited, merged, reopened):
            with self.subTest(proof=draft['product_proof']['kind'], sid=draft['session_id']):
                sid = draft['session_id']
                with self.assertRaisesRegex(InputError, '精确款号 A1'):
                    self.sessions.switch_preview(sid, target['version'])
                with self.assertRaisesRegex(InputError, '精确款号 A1'):
                    self.sessions.switch_catalog(sid, target['version'], draft['revision'])
                self.assert_zip(self.start(self.slot_plan(draft)), {'B012345673.MAIN.png': main})

    def test_source_catalog_allows_an_unambiguous_product_spelling_change(self):
        source = self.write_image(self.root / 'A1 source' / 'Red-1.png', 22)
        old = self.sessions.open_root(source.parent)
        self.sessions.confirm_product(old['session_id'], 'A1')
        report = self.root / 'new-spelling.tsv'
        report.write_text('SKU\tASIN\na1-Red-S\tB012345679\n', encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        state = self.sessions.open_root(source.parent)
        self.assertEqual(state['product'], 'a1')
        self.assert_zip(self.start(self.slot_plan(state)), {'B012345679.MAIN.png': source})

    def test_resume_cannot_reauthorize_inherited_sku_after_adding_a_photo(self):
        state, _ = self.merged()
        root = Path(state['root'])
        added = self.write_image(root / 'Red-3.png', 100)
        resume = self.drops.preview([str(root)])
        self.assertEqual(resume['kind'], 'resume')
        resumed = self.drops.apply(resume['preview_id'], 'resume')['session']
        self.assertEqual(resumed['product'], '')
        self.assertIn('请先明确款号', resumed['product_warning'])
        self.assertTrue(any(row['source_path'] == str(added) for row in resumed['files']))
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.pipeline.prepare(resumed['session_id'], 'package', output_root=self.output)
        other = self.write_image(self.root / 'B2 later' / 'Red-1.png', 125)
        plan = self.merge_plan(root, other.parent, state=resumed)
        self.assertEqual(plan['merge_product'], '')

        confirmed = self.sessions.confirm_product(resumed['session_id'], 'A1', resumed['revision'])
        plan = self.merge_plan(root, other.parent, state=confirmed)
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(plan['merge_product'], '')
        package = self.pipeline.prepare(confirmed['session_id'], 'package', output_root=self.output)
        self.assert_zip(self.start(package), {
            'B012345671.MAIN.png': root / 'Red-1.png',
            'B012345671.PT01.png': root / 'Red-2.png',
        })

    def test_reset_layout_inherits_verified_manual_choice_but_not_stale_picture_evidence(self):
        main = self.write_image(self.root / 'A1 named' / 'Red-1.png', 25)
        self.write_image(main.with_name('Red-2.png'), 75)
        original = self.sessions.open_root(main.parent)
        self.sessions.confirm_product(original['session_id'], 'B2')
        single = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        self.sessions.confirm_product(single['session_id'], 'A1')

        rebuilt = self.drops.apply(self.drops.preview([str(main.parent)])['preview_id'], 'new')['session']
        self.assertNotEqual(rebuilt['session_id'], original['session_id'])
        self.assertEqual(rebuilt['product'], '')
        self.assertIn('同目录选图', rebuilt['product_warning'])
        with self.assertRaisesRegex(InputError, '同目录选图.*A1'):
            self.slot_plan(rebuilt)
        confirmed = self.sessions.confirm_product(rebuilt['session_id'], 'B2')
        self.assert_zip(self.start(self.slot_plan(confirmed)), {'B012345672.MAIN.png': main})

        self.write_image(main.with_name('Red-3.png'), 200)
        stale = self.drops.apply(self.drops.preview([str(main.parent)])['preview_id'], 'new')['session']
        self.assertEqual(stale['product'], '')
        self.assertIn('请先明确款号', stale['product_warning'])
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(stale)

    def test_supplement_requires_explicit_acceptance_of_known_conflicting_source(self):
        destination_image = self.write_image(self.root / 'A1 named' / 'Red-1.png', 25)
        source_image = self.write_image(self.root / 'Other source' / 'Red-2.png', 75)
        destination = self.sessions.open_root(destination_image.parent)
        source = self.sessions.open_root(source_image.parent)
        self.sessions.confirm_product(source['session_id'], 'B2')

        preview = self.drops.preview([str(source_image)], destination['session_id'])
        self.assertEqual(preview['product_conflicts'], [{'source': str(source_image.parent), 'product': 'B2'}])
        pending = self.drops.apply(preview['preview_id'])['session']
        self.assertEqual(pending['product'], '')
        self.assertIn('补图来源款号', pending['product_warning'])
        current = self.sessions.load(destination['session_id'])
        rows = [{**row, 'position': 2 if row.get('drop_origin') else 1} for row in current['files']]
        current = self.sessions.update(current['session_id'], {'revision': current['revision'], 'layout': rows})
        with self.assertRaisesRegex(InputError, '补图来源款号'):
            self.slot_plan(current, 'PT01')
        with self.assertRaisesRegex(InputError, '补图来源款号'):
            self.pipeline.prepare(current['session_id'], 'package', output_root=self.output)
        rebuilt = self.drops.apply(self.drops.preview([str(destination_image.parent)])['preview_id'], 'new')['session']
        self.assertIn('补图来源款号', rebuilt['product_warning'])
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(rebuilt)
        confirmed = self.sessions.confirm_product(current['session_id'], 'A1')
        self.assertNotIn('drop_product_conflicts', confirmed)
        self.assert_zip(self.start(self.slot_plan(confirmed, 'PT01')), {'B012345671.PT01.png': source_image})

    def test_unreadable_draft_allows_opening_and_arranging_another_folder_without_a_product(self):
        unreadable = self.sessions.file('a' * 32)
        unreadable.parent.mkdir()
        unreadable.write_text('{incomplete synthetic draft', encoding='utf8')
        photo = self.write_image(self.root / 'A1 fresh' / 'Red-1.png', 95)
        opened = self.sessions.open_root(photo.parent)
        self.assertEqual(opened['root'], str(photo.parent))
        self.assertEqual(opened['product'], '')
        self.assertIn(unreadable.parent.name, self.sessions.present_product(opened)['product_warning'])
        self.assertEqual(opened['files'][0]['position'], 1)
        self.assertEqual(self.start(self.pipeline.prepare(opened['session_id'], 'organize'))['status'], 'organized')

        verified = self.sessions.confirm_product(opened['session_id'], 'A1')
        self.assertEqual(self.sessions.present_product(verified)['product'], '')
        with self.assertRaisesRegex(InputError, unreadable.parent.name):
            self.slot_plan(verified)
        unreadable.unlink()
        self.assert_zip(self.start(self.slot_plan(verified)), {'B012345671.MAIN.png': photo})

    def test_opening_with_unreadable_history_preserves_known_same_folder_conflicts(self):
        source_image = self.write_image(self.root / 'B2 source' / 'Red-2.png', 75)
        main = self.write_image(self.root / 'A1 fresh' / 'Red-1.png', 25)
        target = self.sessions.open_root(main.parent)
        preview = self.drops.preview([str(source_image)], target['session_id'])
        self.assertTrue(preview['product_conflicts'])
        self.drops.apply(preview['preview_id'])
        unreadable = self.sessions.file('b' * 32)
        unreadable.parent.mkdir()
        unreadable.write_text('{incomplete synthetic draft', encoding='utf8')
        opened = self.sessions.open_root(main.parent)
        self.assertEqual(opened['product'], '')
        self.assertIn('B2', self.sessions.present_product(opened)['product_warning'])
        self.assertTrue(opened['product_proof']['drop_product_conflicts'])

    def test_supplement_rejects_preview_when_source_choice_changes_before_copy(self):
        first = self.write_image(self.root / 'A1 named' / 'Red-1.png', 25)
        second = self.write_image(self.root / 'Other source' / 'Red-2.png', 75)
        target = self.sessions.open_root(first.parent)
        source = self.sessions.open_root(second.parent)
        self.sessions.confirm_product(source['session_id'], 'A1')
        preview = self.drops.preview([str(second.parent)], target['session_id'])
        self.assertEqual(preview['product_conflicts'], [])
        self.sessions.confirm_product(source['session_id'], 'B2')
        with self.assertRaisesRegex(InputError, '补图来源款号依据已变化'):
            self.drops.apply(preview['preview_id'])
        self.assertFalse(Path(preview['copy_to']).exists())
        self.assertEqual(len(self.sessions.load(target['session_id'])['files']), 1)

    def test_direct_parent_scan_rechecks_the_sku_of_verified_nested_photos(self):
        parent = self.root / 'A1 photographs'
        photo = self.write_image(parent / 'child photographs' / 'Red-20.png', 131)
        draft = self.sessions.open_root(parent)
        self.assertEqual(draft['product'], 'A1')
        ordinary = self.pipeline.prepare(draft['session_id'], 'package', output_root=self.output)
        by_slot = self.slot_plan(draft)
        child = self.sessions.open_root(photo.parent)
        child = self.sessions.confirm_product(child['session_id'], 'B2')

        self.assertIn('子目录', self.sessions.present_product(draft)['product_warning'])
        for plan in (ordinary, by_slot):
            with self.assertRaisesRegex(InputError, '子目录.*B2'):
                self.start(plan)
        self.assertTrue(photo.is_file())
        self.assertFalse(any(self.output.iterdir()))
        self.assert_zip(self.start(self.slot_plan(child)), {'B012345672.MAIN.png': photo})

        organize = self.pipeline.prepare(draft['session_id'], 'organize')
        self.assertEqual(self.start(organize)['status'], 'organized')
        state = self.sessions.load(draft['session_id'])
        renamed = Path(state['files'][0]['source_path'])
        self.assertNotEqual(photo, renamed)
        with self.assertRaisesRegex(InputError, '子目录.*B2'):
            self.slot_plan(state)
        confirmed = self.sessions.confirm_product(draft['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(confirmed)), {'B012345671.MAIN.png': renamed})

    def test_selected_nested_draft_conflicts_only_for_its_confirmed_original(self):
        parent = self.root / 'A1 photographs'
        photo = self.write_image(parent / 'nested photos' / 'Red-1.png', 83)
        other = self.write_image(parent / 'nested photos' / 'Red-2.png', 84)
        child = self.drops.apply(self.drops.preview([str(photo)])['preview_id'])['session']
        child = self.sessions.confirm_product(child['session_id'], 'B2')
        self.assertEqual(child['input_mode'], 'selected-files')
        self.assertFalse(child['product_proof']['full_root'])
        parent_draft = self.sessions.open_root(parent)
        self.assertIn('B2', self.sessions.present_product(parent_draft)['product_warning'])
        with self.assertRaisesRegex(InputError, '子目录.*B2'):
            self.slot_plan(parent_draft)

        other_draft = self.sessions.open_root(parent, paths=[other], session_id='sel-' + 'f' * 32)
        self.assert_zip(self.start(self.slot_plan(other_draft)), {'B012345671.MAIN.png': other})

    def test_later_selected_confirmation_also_covers_an_appended_local_original(self):
        main = self.write_image(self.root / 'A1 photographs' / 'Red-1.png', 81)
        draft = self.sessions.open_root(main.parent)
        nested = self.write_image(main.parent / 'nested photos' / 'Red-2.png', 85)
        append = self.drops.preview([str(main.parent)], draft['session_id'])
        state = self.drops.apply(append['preview_id'])['session']
        self.assertTrue(any(row.get('drop_origin') for row in state['files']))
        whole_child = self.sessions.open_root(nested.parent)
        self.sessions.confirm_product(whole_child['session_id'], 'B2')
        selected = self.drops.apply(self.drops.preview([str(nested)])['preview_id'])['session']
        self.sessions.confirm_product(selected['session_id'], 'B2')
        with self.assertRaisesRegex(InputError, '子目录.*B2'):
            self.slot_plan(state)
        self.sessions.confirm_product(selected['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(state)), {'B012345671.MAIN.png': main})

    def test_external_copy_keeps_exact_manual_product_evidence_from_a_selected_draft(self):
        main = self.write_image(self.root / 'A1 photographs' / 'Red-1.png', 90)
        source = self.write_image(self.root / 'outside photos' / 'Red-2.png', 91)
        chosen = self.drops.apply(self.drops.preview([str(source)])['preview_id'])['session']
        draft = self.sessions.open_root(main.parent)
        append = self.drops.preview([str(source)], draft['session_id'])
        self.assertEqual(append['copy_count'], 1)
        result = self.drops.apply(append['preview_id'])['session']
        self.assertEqual(result['product'], 'A1')
        self.sessions.confirm_product(chosen['session_id'], 'B2')
        result = self.sessions.present_product(self.sessions.load(draft['session_id']))
        self.assertIn('补图来源已经确认其他款号（B2）', result['product_warning'])
        with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号.*B2'):
            self.slot_plan(self.sessions.load(draft['session_id']))
        self.assertFalse(any(self.output.iterdir()))

    def test_append_rechecks_new_single_photo_product_conflict_before_copying(self):
        main = self.write_image(self.root / 'A1 photographs' / 'Red-1.png', 92)
        source = self.write_image(self.root / 'outside photos' / 'Red-2.png', 93)
        chosen = self.drops.apply(self.drops.preview([str(source)])['preview_id'])['session']
        draft = self.sessions.open_root(main.parent)
        old = self.drops.preview([str(source)], draft['session_id'])
        self.sessions.confirm_product(chosen['session_id'], 'B2')
        with self.assertRaisesRegex(InputError, '补图来源款号依据已变化'):
            self.drops.apply(old['preview_id'])
        self.assertEqual(list(main.parent.iterdir()), [main])
        preview = self.drops.preview([str(source)], draft['session_id'])
        self.assertEqual(preview['product_conflicts'], [{'source': str(source), 'product': 'B2'}])

    def test_newer_single_photo_confirmation_overrides_only_that_photos_drop_claim(self):
        main = self.write_image(self.root / 'A1 photographs' / 'Red-1.png', 89)
        source = self.write_image(self.root / 'B2 source' / 'Red-2.png', 91)
        companion = self.write_image(source.with_name('Red-3.png'), 95)
        whole = self.sessions.open_root(source.parent)
        self.sessions.confirm_product(whole['session_id'], 'B2')
        chosen = self.drops.apply(self.drops.preview([str(source)])['preview_id'])['session']
        self.sessions.confirm_product(chosen['session_id'], 'A1')
        draft = self.sessions.open_root(main.parent)
        one = self.drops.preview([str(source)], draft['session_id'])
        self.assertEqual(one['product_conflicts'], [])
        both = self.drops.preview([str(source), str(companion)], draft['session_id'])
        self.assertEqual(both['product_conflicts'], [{'source': str(source.parent), 'product': 'B2'}])
        result = self.drops.apply(one['preview_id'])['session']
        self.assertEqual(result['product'], 'A1')

    def test_retained_outputs_verify_current_selected_drafts_without_exposing_them(self):
        original = self.write_image(self.root / 'A1 original' / 'Red-1.png', 45)
        selected = self.drops.apply(self.drops.preview([str(original)])['preview_id'])['session']
        selected_id = selected['session_id']
        self.retained_cli('workflow_v34.py', 'confirm-product', '--session', selected_id, '--sku', 'B2')
        record = self.sessions.file(selected_id)
        before = record.read_bytes()
        original_bytes = original.read_bytes()

        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py'):
            with self.subTest(entry=entry):
                opener = 'workflow_v33.py' if entry == 'workflow.py' else entry
                whole = self.retained_cli(opener, 'open', '--root', original.parent)
                arguments = self.retained_session_options(entry, whole['session_id'])
                commands = ('run', 'slot-run') if entry == 'workflow_v33.py' else ('run',)
                for command in commands:
                    refused = self.retained_cli(entry, command, *arguments, expect=2)
                    self.assertIn('同目录选图', refused['error'])
                    self.assertIn('B2', refused['error'])

                public = self.retained_cli(entry, 'status')
                self.assertNotIn(selected_id, {item['session_id'] for item in public['recent_sessions']})
                denied = self.retained_cli(entry, 'export', '--session', selected_id,
                                           '--output', self.output / 'selection.json', expect=2)
                self.assertIn('无效任务标识', denied['error'])
                self.assertFalse((self.output / 'selection.json').exists())

                own = self.write_image(self.root / Path(entry).stem / 'A1 unrelated' / 'Red-1.png', 51)
                clean = self.retained_cli(opener, 'open', '--root', own.parent)
                arguments = self.retained_session_options(entry, clean['session_id'])
                for command in commands:
                    packed = self.retained_cli(entry, command, *arguments)
                    self.assert_zip(packed, {'B012345671.MAIN.png': own})

        self.assertEqual((record.read_bytes(), original.read_bytes()), (before, original_bytes))

    def test_unreadable_selected_evidence_keeps_retained_organize_available_but_blocks_unproved_output(self):
        original = self.write_image(self.root / 'A1 affected' / 'Red-1.png', 45)
        other = self.write_image(self.root / 'A1 unrelated' / 'Red-1.png', 51)
        selected = self.drops.apply(self.drops.preview([str(original)])['preview_id'])['session']
        selected_id = selected['session_id']
        confirmed = self.sessions.confirm_product(selected_id, 'B2')
        self.assertEqual(confirmed['product'], 'B2')
        record = self.sessions.file(selected_id)
        before = record.read_bytes()

        record.write_text('{incomplete synthetic selected evidence', encoding='utf8')
        for photo in (original, other):
            with self.subTest(root=photo.parent.name):
                opened = self.retained_cli('workflow_v33.py', 'open', '--root', photo.parent)
                arguments = self.retained_session_options('workflow_v33.py', opened['session_id'])
                organized = self.retained_cli('workflow_v33.py', 'run', *arguments, '--only-organize')
                self.assertEqual(organized['status'], 'organized')
                self.retained_cli('workflow_v33.py', 'confirm-product', '--session', opened['session_id'], '--sku', 'A1')
                blocked = self.retained_cli('workflow_v33.py', 'slot-run', *arguments, expect=2)
                self.assertIn(selected_id, blocked['error'])
        self.assertEqual(record.read_text(encoding='utf8'), '{incomplete synthetic selected evidence')
        record.write_bytes(before)

    def test_newer_whole_folder_choice_supersedes_only_overlapping_selected_originals(self):
        folder = self.root / 'A1 originals'
        main = self.write_image(folder / 'Red-1.png', 43)
        extra = self.write_image(folder / 'Red-2.png', 43)
        self.assertEqual(sha256(main), sha256(extra))
        self.assertNotEqual(identity(main), identity(extra))
        chosen = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        chosen = self.sessions.confirm_product(chosen['session_id'], 'A1')
        old_slot = self.slot_plan(chosen)
        old_ordinary = self.pipeline.prepare(chosen['session_id'], 'package', output_root=self.output)
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic output failure')):
            failed = self.start(self.slot_plan(chosen))
        self.assertEqual(failed['status'], 'package-failed')
        whole = self.sessions.open_root(folder)
        whole = self.sessions.confirm_product(whole['session_id'], 'B2')
        for operation in (lambda: self.slot_plan(chosen), lambda: self.start(old_slot),
                          lambda: self.start(old_ordinary),
                          lambda: self.pipeline.retry_package(failed['task_id'], background=False)):
            with self.subTest(operation=operation), self.assertRaisesRegex(InputError, '同目录整夹.*B2'):
                operation()
        self.assertFalse(Path(old_slot['delivery_root']).exists())
        self.assertFalse(Path(old_ordinary['delivery_root']).exists())
        self.assert_zip(self.start(self.slot_plan(whole)), {'B012345672.MAIN.png': main})

        chosen = self.sessions.confirm_product(chosen['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(chosen)), {'B012345671.MAIN.png': main})
        with self.assertRaisesRegex(InputError, '同目录选图.*A1'):
            self.slot_plan(whole)
        # The second picture has the same bytes but a different physical identity.
        self.assert_zip(self.start(self.slot_plan(whole, 'PT01')), {'B012345672.PT01.png': extra})
        whole = self.sessions.confirm_product(whole['session_id'], 'B2')
        self.assert_zip(self.start(self.slot_plan(whole)), {'B012345672.MAIN.png': main})

    def test_source_lineage_validates_allowed_paths_once_per_draft_per_call(self):
        main = self.write_image(self.root / 'A1 main' / 'Red-1.png', 11)
        external = [self.write_image(self.root / 'A1 extras' / f'Red {i}.png', 80+i) for i in range(4)]
        state = self.sessions.open_root(main.parent)
        added = self.drops.preview(list(map(str, external)), state['session_id'])
        state = self.drops.apply(added['preview_id'])['session']
        rows = [row for row in state['files'] if row.get('drop_origin')]
        self.assertEqual(len(rows), len(external))
        sources = {self.sessions._source_identity(row['source_path'], row) for row in rows}
        with patch.object(self.sessions, 'allowed', wraps=self.sessions.allowed) as allowed:
            lineage = self.sessions._registered_source_lineage([state], sources)
            self.assertEqual(allowed.call_count, 1)
            for row in rows:
                origin = row['drop_origin']
                key = self.sessions._source_identity(row['source_path'], row)
                expected = tuple(origin['file_id']), origin['size'], origin['sha256']
                self.assertIn((Path(origin['source_path']), expected, '', None), lineage[key])
            # A later validation must not reuse an earlier successful ownership check.
            allowed.side_effect = InputError('synthetic invalid draft ownership')
            with self.assertRaisesRegex(InputError, 'ownership'):
                self.sessions._registered_source_lineage([state], sources)
            self.assertEqual(allowed.call_count, 2)

    def test_automatic_whole_folder_respects_exact_selected_photo_in_same_directory(self):
        photo = self.write_image(self.root / 'A1 photographs' / 'Red-1.png', 43)
        chosen = self.drops.apply(self.drops.preview([str(photo)])['preview_id'])['session']
        self.sessions.confirm_product(chosen['session_id'], 'B2')
        whole = self.sessions.open_root(photo.parent)
        self.assertIn('同目录选图', self.sessions.present_product(whole)['product_warning'])
        with self.assertRaisesRegex(InputError, '同目录选图.*B2'):
            self.slot_plan(whole)
        explicit = self.sessions.confirm_product(whole['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(explicit)), {'B012345671.MAIN.png': photo})

    def test_new_same_root_selection_supersedes_an_older_manual_whole_folder_for_the_same_photo(self):
        photo = self.write_image(self.root / 'A1 primary' / 'Red-1.png', 43)
        other = self.write_image(self.root / 'A1 alternate' / 'Red-1.png', 63)
        whole = self.sessions.open_root(photo.parent)
        whole = self.sessions.confirm_product(whole['session_id'], 'A1')
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic ZIP failure')):
            failed = self.start(self.slot_plan(whole))
        self.assertEqual(failed['status'], 'package-failed')
        chosen = self.drops.apply(self.drops.preview([str(photo)])['preview_id'])['session']
        chosen = self.sessions.confirm_product(chosen['session_id'], 'B2')

        with self.assertRaisesRegex(InputError, '同目录选图.*B2'):
            self.slot_plan(whole)
        with self.assertRaisesRegex(InputError, '同目录选图.*B2'):
            self.pipeline.retry_package(failed['task_id'], background=False)
        merged = self.merge_plan(photo.parent, other.parent, state=whole)
        self.assertEqual(merged['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(merged['merge_unresolved_sources'], [str(photo.parent)])
        self.assertEqual(merged['merge_product'], '')
        self.assert_zip(self.start(self.slot_plan(chosen)), {'B012345672.MAIN.png': photo})

    def test_merge_cannot_turn_an_exact_selected_subfolder_claim_into_the_inferred_sku(self):
        root = self.root / 'A1 unregistered'
        photo = self.write_image(root / 'nested photos' / 'Red-1.png', 58)
        other = self.write_image(self.root / 'A1 alternate' / 'Red-2.png', 59)
        chosen = self.drops.apply(self.drops.preview([str(photo)])['preview_id'])['session']
        self.sessions.confirm_product(chosen['session_id'], 'B2')
        plan = self.merge_plan(root, other.parent)
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(plan['merge_unresolved_sources'], [str(root)])
        self.assertEqual(plan['merge_product'], '')
        task = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(task['status'], 'merge-ready', task)
        self.assertEqual(task['merge_product'], '')
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(self.sessions.load(task['session_id']))

    def archive_confirmed_nested_photo(self):
        parent = self.root / 'A1 primary'
        self.write_image(parent / 'Red-1.png', 64)
        photo = self.write_image(parent / 'nested' / 'Red-20.png', 68)
        photo_id, digest = identity(photo), sha256(photo)
        chosen = self.drops.apply(self.drops.preview([str(photo)])['preview_id'])['session']
        self.sessions.confirm_product(chosen['session_id'], 'B2')
        owner = self.sessions.open_root(parent)
        sid = owner['session_id']
        rows = [{**row, 'position': None} if row['source_path'] == str(photo) else row for row in owner['files']]
        self.sessions.update(sid, {'revision': owner['revision'], 'layout': rows})
        task = self.start(self.pipeline.prepare(sid, 'organize'))
        self.assertEqual(task['status'], 'organized', task)
        state = self.sessions.load(sid)
        archived = next(Path(row['source_path']) for row in state['files'] if row['file_id'] == photo_id)
        batch = Path(state['archive_roots'][0])
        self.assertEqual(archived, batch / 'nested' / photo.name)
        self.assertFalse(photo.exists())
        self.assertEqual((identity(archived), sha256(archived)), (photo_id, digest))
        return photo, archived, batch.parent

    def test_archived_nested_confirmation_follows_the_registered_original_to_merge_and_drop(self):
        _, archived, archive_root = self.archive_confirmed_nested_photo()
        other = self.write_image(self.root / 'A1 alternate' / 'Red-99.png', 59)
        merged = self.merge_plan(archive_root, other.parent)
        self.assertEqual(merged['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(merged['merge_unresolved_sources'], [str(archive_root)])
        self.assertEqual(merged['merge_product'], '')
        task = self.preparation.start(merged['preview_id'], background=False)
        self.assertEqual(task['status'], 'merge-ready', task)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(self.sessions.load(task['session_id']))

        standalone = self.sessions.open_root(archive_root)
        with self.assertRaisesRegex(InputError, '备用图片.*B2'):
            self.slot_plan(standalone)

        target = self.sessions.open_root(other.parent)
        preview = self.drops.preview([str(archived)], target['session_id'])
        self.assertEqual(preview['product_conflicts'], [{'source': str(archived), 'product': 'B2'}])
        pending = self.drops.apply(preview['preview_id'])['session']
        self.assertIn('B2', pending['product_warning'])
        self.assertEqual(pending['product'], '')

    def test_archived_confirmation_does_not_follow_an_unregistered_copy_or_link(self):
        _, archived, _ = self.archive_confirmed_nested_photo()
        copied = archived.with_name('Red-21.png')
        linked = archived.with_name('Red-22.png')
        copyfile(archived, copied)
        try:
            os.link(archived, linked)
        except OSError as exc:
            self.skipTest(f'Temporary filesystem does not support hard links: {exc}')
        rows = [{'source': str(photo), 'file_id': identity(photo), 'size': photo.stat().st_size,
                 'sha256': sha256(photo)} for photo in (archived, copied, linked)]
        claims = self.sessions.manual_source_claims(rows)
        self.assertEqual(set(claims), {path_key(archived)})
        self.assertEqual(claims[path_key(archived)]['product'], 'B2')

    def test_existing_copy_with_legacy_approval_rechecks_archived_original_on_export(self):
        _, archived, _ = self.archive_confirmed_nested_photo()
        other = self.write_image(self.root / 'A1 alternate' / 'Red-99.png', 59)
        target = self.sessions.open_root(other.parent)
        with patch.object(self.sessions, 'manual_source_claims', return_value={}):
            preview = self.drops.preview([str(archived)], target['session_id'])
            self.assertFalse(preview['product_conflicts'])
            self.drops.apply(preview['preview_id'])
        stored = self.sessions.load(target['session_id'])
        self.assertFalse(stored.get('drop_product_conflicts'))
        added = next(row for row in stored['files'] if row.get('drop_origin'))
        layout = [{**row, 'position': 2 if row['id'] == added['id'] else 1} for row in stored['files']]
        state = self.sessions.update(stored['session_id'], {'revision': stored['revision'], 'layout': layout})
        with self.assertRaisesRegex(InputError, '补图来源已经确认.*B2'):
            self.slot_plan(state, 'PT01')

    def test_confirmation_survives_a_registered_drop_copy_followed_by_an_archive(self):
        source = self.write_image(self.root / 'Outside source' / 'Red-20.png', 43)
        main = self.write_image(self.root / 'A1 primary' / 'Red-1.png', 68)
        other = self.write_image(self.root / 'A1 alternate' / 'Red-99.png', 55)
        chosen = self.drops.apply(self.drops.preview([str(source)])['preview_id'])['session']
        self.sessions.confirm_product(chosen['session_id'], 'B2')
        owner = self.sessions.open_root(main.parent)
        sid = owner['session_id']
        preview = self.drops.preview([str(source)], sid)
        self.assertEqual(preview['product_conflicts'], [{'source': str(source), 'product': 'B2'}])
        self.drops.apply(preview['preview_id'])
        state = self.sessions.load(sid)
        layout = [{**row, 'position': None} if row.get('drop_origin') else row for row in state['files']]
        self.sessions.update(sid, {'revision': state['revision'], 'layout': layout})
        task = self.start(self.pipeline.prepare(sid, 'organize'))
        self.assertEqual(task['status'], 'organized', task)
        state = self.sessions.load(sid)
        archived = next(Path(row['source_path']) for row in state['files'] if row.get('drop_origin'))
        root = Path(state['archive_roots'][0]).parent
        self.assertNotEqual(identity(archived), identity(source))
        self.assertEqual(sha256(archived), sha256(source))

        direct = self.sessions.open_root(root)
        with self.assertRaisesRegex(InputError, '备用图片.*B2'):
            self.slot_plan(direct)
        plan = self.merge_plan(root, other.parent)
        self.assertEqual(plan['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(plan['merge_unresolved_sources'], [str(root)])
        self.assertEqual(plan['merge_product'], '')
        target = self.sessions.open_root(other.parent)
        new_drop = self.drops.preview([str(archived)], target['session_id'])
        self.assertEqual(new_drop['product_conflicts'], [{'source': str(archived), 'product': 'B2'}])

    def test_local_supplement_checks_a_separately_confirmed_subfolder(self):
        destination_image = self.write_image(self.root / 'A1 named' / 'Red-1.png', 25)
        target = self.sessions.open_root(destination_image.parent)
        source_image = self.write_image(destination_image.parent / 'Nested supplement' / 'Red-2.png', 75)
        source = self.sessions.open_root(source_image.parent)
        self.sessions.confirm_product(source['session_id'], 'B2')
        preview = self.drops.preview([str(destination_image.parent)], target['session_id'])
        self.assertEqual(preview['copy_count'], 0)
        self.assertEqual(preview['product_conflicts'], [{'source': str(source_image.parent), 'product': 'B2'}])
        pending = self.drops.apply(preview['preview_id'])['session']
        self.assertIn('补图来源款号', pending['product_warning'])
        current = self.sessions.load(target['session_id'])
        rows = [{**row, 'position': 2 if row.get('drop_origin') else 1} for row in current['files']]
        self.sessions.update(current['session_id'], {'revision': current['revision'], 'layout': rows})
        with self.assertRaisesRegex(InputError, '补图来源款号'):
            self.pipeline.prepare(current['session_id'], 'package', output_root=self.output)
        confirmed = self.sessions.confirm_product(current['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(confirmed, 'PT01')), {'B012345671.PT01.png': source_image})

    def test_recursive_supplement_checks_product_of_nested_source(self):
        destination = self.write_image(self.root / 'A1 named' / 'Red-1.png', 25)
        source = self.write_image(self.root / 'Assorted photos' / 'Unknown folder' / 'Red-2.png', 75)
        source_state = self.sessions.open_root(source.parent)
        self.sessions.confirm_product(source_state['session_id'], 'B2')
        target = self.sessions.open_root(destination.parent)

        preview = self.drops.preview([str(source.parent.parent)], target['session_id'])
        self.assertEqual(preview['product_conflicts'], [{'source': str(source.parent), 'product': 'B2'}])
        pending = self.drops.apply(preview['preview_id'])['session']
        self.assertIn('补图来源款号', pending['product_warning'])
        with self.assertRaisesRegex(InputError, '补图来源款号'):
            self.slot_plan(pending)
        self.assertFalse(list(self.output.iterdir()))

    def test_nested_file_or_subfolder_uses_verified_registered_parent_product(self):
        supplemental = self.write_image(self.root / 'B2 source' / 'Set-1' / 'Red-20.png', 70)
        main = self.write_image(self.root / 'A1 initial' / 'Red-1.png', 35)
        destination = self.sessions.open_root(main.parent)
        unregistered = self.drops.preview([str(supplemental)], destination['session_id'])
        self.assertEqual(unregistered['product_conflicts'], [])

        registered = self.sessions.open_root(supplemental.parent.parent)
        self.assertEqual(registered['product'], 'B2')
        self.assertNotIn('product_proof', registered)
        with self.assertRaisesRegex(InputError, '补图来源款号依据已变化'):
            self.drops.apply(unregistered['preview_id'])
        self.assertFalse(Path(unregistered['copy_to']).exists())

        for label, dropped in (('folder', supplemental.parent), ('file', supplemental)):
            with self.subTest(dropped=label):
                main = self.write_image(self.root / ('A1 ' + label) / 'Red-1.png', 42)
                destination = self.sessions.open_root(main.parent)
                sid = destination['session_id']
                preview = self.drops.preview([str(dropped)], sid)
                self.assertEqual(preview['product_conflicts'], [{'source': registered['root'], 'product': 'B2'}])
                pending = self.drops.apply(preview['preview_id'])['session']
                self.assertIn('补图来源款号', pending['product_warning'])
                current = self.sessions.load(sid)
                rows = [{**row, 'position': 2 if row.get('drop_origin') else 1} for row in current['files']]
                current = self.sessions.update(sid, {'revision': current['revision'], 'layout': rows})
                with self.assertRaisesRegex(InputError, '补图来源款号'):
                    self.pipeline.prepare(sid, 'package', output_root=self.output)
                confirmed = self.sessions.confirm_product(sid, 'A1')
                self.assert_zip(self.start(self.slot_plan(confirmed, 'PT01')), {'B012345671.PT01.png': supplemental})

    def test_child_only_drop_uses_nearest_verified_registered_root(self):
        supplemental = self.write_image(self.root / 'B2 broader' / 'A1 nearer' / 'Set-1' / 'Red-20.png', 73)
        main = self.write_image(self.root / 'A1 destination' / 'Red-1.png', 36)
        target = self.sessions.open_root(main.parent)
        self.assertEqual(self.sessions.open_root(supplemental.parents[2])['product'], 'B2')
        self.assertEqual(self.sessions.open_root(supplemental.parents[1])['product'], 'A1')
        preview = self.drops.preview([str(supplemental)], target['session_id'])
        self.assertEqual(preview['product_conflicts'], [])

    def supplement_without_source_product(self, tag=''):
        main = self.write_image(self.root / ('A1 target' + tag) / 'Red-1.png', 25)
        supplemental = self.write_image(self.root / ('Unclassified source' + tag) / 'Red-2.png', 75)
        source = self.sessions.open_root(supplemental.parent)
        target = self.sessions.open_root(main.parent)
        drop = self.drops.preview([str(supplemental.parent)], target['session_id'])
        self.assertEqual(drop['product_conflicts'], [])
        state = self.drops.apply(drop['preview_id'])['session']
        rows = [{**row, 'position': 2 if row.get('drop_origin') else 1} for row in state['files']]
        state = self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': rows})
        return state, source, main, supplemental

    def retained_cli(self, entry, command, *args, expect=0):
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / entry),
                                 command, '--workspace', str(self.sessions.workspace), *map(str, args)],
                                capture_output=True, text=True, encoding='utf8', timeout=20)
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def retained_session_options(self, entry, sid):
        options = ('--session', sid)
        return options if entry == 'workflow.py' else (*options, '--output-root', self.output)

    def test_retained_output_refuses_known_wrong_product_supplements_and_allows_organize(self):
        main = self.write_image(self.root / 'A1 target' / 'Red-1.png', 15)
        supplemental = self.write_image(self.root / 'B2 source' / 'Red-2.png', 70)
        source = self.sessions.open_root(supplemental.parent)
        self.sessions.confirm_product(source['session_id'], 'B2')
        target = self.sessions.open_root(main.parent)
        sid = target['session_id']
        drop = self.drops.preview([str(supplemental)], sid)
        self.assertTrue(drop['product_conflicts'])
        state = self.drops.apply(drop['preview_id'])['session']
        rows = [{**row, 'position': 2 if row.get('drop_origin') else 1} for row in state['files']]
        confirmed = self.sessions.update(sid, {'revision': state['revision'], 'layout': rows})
        before = self.sessions.file(sid).read_bytes()
        photos = {Path(row['source_path']): Path(row['source_path']).read_bytes() for row in confirmed['files']}
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(entry=entry):
                options = self.retained_session_options(entry, sid)
                for command in ('preview', 'run'):
                    rejected = self.retained_cli(entry, command, *options, expect=2)
                    self.assertIn('补图来源款号与当前款号不同（B2）', rejected['error'])
                allowed = self.retained_cli(entry, 'preview', *options, '--only-organize')
                self.assertEqual(allowed['action'], 'organize')
        self.assertEqual(self.sessions.file(sid).read_bytes(), before)
        self.assertEqual({path: path.read_bytes() for path in photos}, photos)
        self.assertFalse(list(self.sessions.workspace.rglob('*.zip')))
        self.assertFalse(list(self.output.iterdir()))

    def test_retained_frozen_outputs_recheck_a_later_source_confirmation_before_rename(self):
        target, source, _, supplemental = self.supplement_without_source_product()
        sid = target['session_id']
        entries = ('workflow.py', 'workflow_v31.py', 'workflow_v32.py')
        plans = {entry: self.retained_cli(entry, 'preview', *self.retained_session_options(entry, sid)) for entry in entries}
        self.sessions.confirm_product(source['session_id'], 'B2')
        draft = self.sessions.file(sid)
        before = draft.read_bytes()
        photos = {Path(row['source_path']): Path(row['source_path']).read_bytes() for row in target['files']}
        for entry in entries[1:]:
            with self.subTest(entry=entry):
                rejected = self.retained_cli(entry, 'run', '--preview-id', plans[entry]['preview_id'], expect=2)
                self.assertIn('补图来源已经确认其他款号（B2）', rejected['error'])
        code = '''
import sys
sys.path.insert(0, sys.argv[1])
from pipeline_v3 import Pipeline
from session_v3 import Sessions
from image_zip import InputError
try:
    Pipeline(Sessions(sys.argv[2])).start(sys.argv[3], background=False)
except InputError as exc:
    print(str(exc))
    raise SystemExit(2)
'''
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(SCRIPTS),
                                 str(self.sessions.workspace), plans['workflow.py']['preview_id']],
                                capture_output=True, text=True, encoding='utf8', timeout=20)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('补图来源已经确认其他款号（B2）', result.stdout)
        for entry in entries:
            with self.subTest(entry=entry):
                rejected = self.retained_cli(entry, 'run', *self.retained_session_options(entry, sid), expect=2)
                self.assertIn('补图来源已经确认其他款号（B2）', rejected['error'])
                self.assertFalse((self.pipeline.task_path(plans[entry]['job_id']) / 'task.json').exists())
        self.assertEqual(draft.read_bytes(), before)
        self.assertEqual({path: path.read_bytes() for path in photos}, photos)
        self.assertFalse(list(self.output.iterdir()))

        self.sessions.confirm_product(sid, 'A1')
        result = self.retained_cli('workflow_v32.py', 'run', '--session', sid, '--output-root', self.output)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.read('B012345671.PT01.png'), supplemental.read_bytes())

    def test_recursive_open_blocks_only_selected_photos_of_another_inferred_product(self):
        for child_first in (False, True):
            with self.subTest(child_first=child_first):
                root = self.root / str(child_first) / 'A1 parent'
                own = self.write_image(root / 'Red-1.png', 30)
                other = self.write_image(root / 'B2 angles' / 'Red-2.png', 80)
                if child_first:
                    child = self.retained_cli('workflow_v34.py', 'open', '--root', other.parent)
                    self.assertEqual(child['product'], 'B2')
                state = self.retained_cli('workflow_v34.py', 'open', '--root', root)
                self.assertEqual(state['product'], 'A1')
                sid = state['session_id']
                labels = {}
                for row in state['files']:
                    n = row['position']
                    self.assertIsNotNone(n)
                    labels[Path(row['source_path'])] = 'MAIN' if n == 1 else f'PT{n-1:02d}'
                options = ('--session', sid, '--output-root', self.output)
                for route, args in (('run', ()), ('slot-run', ('--slot', labels[other]))):
                    refused = self.retained_cli('workflow_v34.py', route, *options, *args, expect=2)
                    self.assertIn('子目录中有本次出包图片属于其他款号（B2）', refused['error'])
                result = self.retained_cli('workflow_v34.py', 'slot-run', *options, '--slot', labels[own])
                self.assert_zip(result, {f'B012345671.{labels[own]}.png': own})

                if child_first:
                    self.retained_cli('workflow_v34.py', 'confirm-product', '--session', sid, '--sku', 'A1')
                    result = self.retained_cli('workflow_v34.py', 'slot-run', *options, '--slot', labels[other])
                    self.assert_zip(result, {f'B012345671.{labels[other]}.png': other})
                else:
                    layout = [dict(row, position=None) if Path(row['source_path']) == other else row for row in state['files']]
                    self.sessions.update(sid, {'revision': state['revision'], 'layout': layout})
                    result = self.retained_cli('workflow_v34.py', 'run', *options)
                    with ZipFile(result['zip_files'][0]) as archive:
                        self.assertEqual(archive.namelist(), [f'B012345671.{labels[own]}.png'])

        folder = self.root / 'normal' / 'A1 parent'
        self.write_image(folder / 'Red-1.png', 30)
        detail = self.write_image(folder / 'detail images' / 'Red-2.png', 80)
        state = self.retained_cli('workflow_v34.py', 'open', '--root', folder)
        n = next(row['position'] for row in state['files'] if Path(row['source_path']) == detail)
        label = 'MAIN' if n == 1 else f'PT{n-1:02d}'
        result = self.retained_cli('workflow_v34.py', 'slot-run', '--session', state['session_id'],
                                   '--slot', label, '--output-root', self.output)
        self.assert_zip(result, {f'B012345671.{label}.png': detail})

    def test_previously_inferred_child_keeps_its_own_report_when_parent_opens_with_a_new_report(self):
        root = self.root / 'A1 changed catalog'
        other = self.write_image(root / 'B2 child' / 'Red-1.png', 80)
        child = self.retained_cli('workflow_v34.py', 'open', '--root', other.parent)
        self.assertEqual(child['product'], 'B2')
        changed_report = self.root / 'new-catalog.tsv'
        changed_report.write_text('seller-sku\tasin1\nA1-Red-S\tB012345671\n', encoding='utf8')
        corpus, _ = catalog_data.update_catalog(changed_report, self.sessions.workspace)
        draft = self.retained_cli('workflow_v34.py', 'open', '--root', root)
        self.assertEqual(draft['catalog_version'], corpus['version'])
        self.assertNotEqual(child['catalog_version'], draft['catalog_version'])
        for route in ('run', 'slot-run'):
            refused = self.retained_cli('workflow_v34.py', route, '--session', draft['session_id'],
                                         '--output-root', self.output, expect=2)
            self.assertIn('子目录中有本次出包图片属于其他款号（B2）', refused['error'])

    def test_nested_inferred_source_is_checked_again_for_saved_output_and_review(self):
        root = self.root / 'A1 booked'
        other = self.write_image(root / 'B2 angles' / 'Red-1.png', 80)
        state = self.retained_cli('workflow_v34.py', 'open', '--root', root)
        sid = state['session_id']
        self.assertEqual(state['product'], 'A1')
        with patch.object(self.sessions, '_nested_inferred_conflicts', return_value=set()):
            ordinary = self.pipeline.prepare(sid, 'package', output_root=self.output)
            slot = self.slot_plan(state)
            images = self.pipeline.exports.prepare(sid, 'images', output_root=self.output)
            staged = self.start(images)
            pending = self.pipeline.preview_output(staged['task_id'])
        original = other.read_bytes()
        paths = list(self.output.iterdir())
        for route, args in (('run', ('--preview-id', ordinary['preview_id'])),
                            ('slot-run', ('--preview-id', slot['preview_id'])),
                            ('output-preview', ('--task', staged['task_id'])),
                            ('output-package', ('--preview-id', pending['preview_id']))):
            refused = self.retained_cli('workflow_v34.py', route, *args, expect=2)
            self.assertIn('子目录中有本次出包图片属于其他款号（B2）', refused['error'])
        self.assertEqual(list(self.output.iterdir()), paths)
        self.assertEqual(other.read_bytes(), original)

    def test_nested_inferred_source_survives_flattening_and_explicit_original_review(self):
        first, second = self.root / 'A1 first', self.root / 'A1 second'
        own = self.write_image(first / 'Red-1.png', 30)
        other = self.write_image(first / 'B2 detail' / 'Red-2.png', 80)
        self.write_image(second / 'Red-3.png', 90)
        args = ('--folder', first, '--folder', second, '--output-root', self.output)

        pending = self.retained_cli('workflow_v34.py', 'merge-preview', *args)
        self.assertEqual(pending['merge_product_candidates'], ['A1', 'B2'])
        self.assertEqual(pending['merge_unresolved_sources'], [str(first)])
        fresh = self.retained_cli('workflow_v34.py', 'merge-run', '--preview-id', pending['preview_id'])
        self.assertEqual(fresh['status'], 'merge-ready')
        self.assertEqual(self.sessions.load(fresh['session_id'])['product'], '')

        # Create a genuine published copy with the former inference behavior.
        with patch.object(self.sessions, 'nested_source_products', return_value={}):
            legacy = self.merge_plan(first, second)
            copied = self.preparation.start(legacy['preview_id'], background=False)
        historical = self.sessions.load(copied['session_id'])
        self.assertEqual(historical['product'], 'A1')

        def label_for(state, source):
            row = next(row for row in state['files'] if Path(row['source_path']).read_bytes() == source.read_bytes())
            position = row['position']
            return 'MAIN' if position == 1 else f'PT{position-1:02d}'

        def package(state, source, expect=0):
            slot = label_for(state, source)
            task = self.retained_cli('workflow_v34.py', 'slot-run', '--session', state['session_id'],
                                     '--slot', slot, '--output-root', self.output, expect=expect)
            if expect == 0:
                self.assert_zip(task, {f'B012345671.{slot}.png': source})
            return task

        refused = package(historical, other, expect=2)
        self.assertIn('子目录中有本次出包图片属于其他款号（B2）', refused['error'])
        package(historical, own)

        # A whole-folder confirmation on the original root is exact evidence
        # for its photos, even when the finished copies have different paths.
        original = self.retained_cli('workflow_v34.py', 'open', '--root', first)
        self.retained_cli('workflow_v34.py', 'confirm-product', '--session', original['session_id'], '--sku', 'A1')
        pending = self.retained_cli('workflow_v34.py', 'merge-preview', *args)
        self.assertEqual(pending['merge_product_candidates'], ['A1'])
        self.assertEqual(pending['merge_unresolved_sources'], [])
        approved = self.retained_cli('workflow_v34.py', 'merge-run', '--preview-id', pending['preview_id'])
        package(self.sessions.load(approved['session_id']), other)

    def test_retained_output_preserves_a_plain_inferred_product(self):
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py'):
            with self.subTest(entry=entry):
                source = self.write_image(self.root / Path(entry).stem / 'A1 source' / 'Red.png', 65)
                content = source.read_bytes()
                state = self.sessions.open_root(source.parent)
                self.assertNotIn('product_proof', state)
                result = self.retained_cli(entry, 'run', *self.retained_session_options(entry, state['session_id']))
                self.assertEqual(result['status'], 'packaged', result)
                with ZipFile(result['zip_files'][0]) as archive:
                    self.assertEqual(archive.namelist(), ['B012345671.MAIN.png'])
                    self.assertEqual(archive.read(archive.namelist()[0]), content)

    def test_reviewed_slot_zip_rechecks_sources_and_preserves_historical_download(self):
        from http.client import HTTPConnection
        from threading import Thread

        from local_app_v34 import LocalServer

        target, source, _, original = self.supplement_without_source_product()
        cli = 'workflow_v34.py'
        task = self.retained_cli(cli, 'slot-run', '--session', target['session_id'], '--slot', 'PT01',
                                 '--action', 'images', '--output-root', self.output)
        published = self.retained_cli(cli, 'output-preview', '--task', task['task_id'])
        finished = self.retained_cli(cli, 'output-package', '--preview-id', published['preview_id'])
        path = Path(finished['zip_files'][0])
        historical = path.read_bytes()
        self.assert_zip(finished, {'B012345671.PT01.png': original})
        pending = self.retained_cli(cli, 'output-preview', '--task', task['task_id'])
        self.sessions.confirm_product(source['session_id'], 'B2')
        for command, arguments in (('output-preview', ('--task', task['task_id'])),
                                   ('output-package', ('--preview-id', pending['preview_id']))):
            denied = self.retained_cli(cli, command, *arguments, expect=2)
            self.assertIn('补图来源已经确认其他款号（B2）', denied['error'])

        replay = self.retained_cli(cli, 'output-package', '--preview-id', published['preview_id'])
        self.assertEqual(replay['zip_files'], [str(path)])
        self.assertEqual(path.read_bytes(), historical)
        self.assertEqual(list(Path(task['delivery_root']).glob('ZIP-*')), [path.parent])

        with LocalServer(self.sessions.workspace, runtime_directory=self.root / 'runtime') as server:
            worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            worker.start()
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                conn.request('GET', f"/api/download/{task['task_id']}/0", headers={'X-Glassbox-Token': server.token})
                response = conn.getresponse()
                self.assertEqual((response.status, response.read()), (200, historical))
            finally:
                conn.close()
                server.shutdown()
                worker.join(timeout=5)

    def test_older_slot_images_and_current_ordinary_images_check_sources_before_reviewed_publication(self):
        current, source, _, supplement = self.supplement_without_source_product()
        sid = current['session_id']
        old_plan = self.pipeline.exports.prepare(sid, 'images', colors=['Red'], slots=['PT01'], output_root=self.output)
        old_plan.pop('review_product_evidence')
        durable_json(self.pipeline.previews / (old_plan['preview_id'] + '.json'), old_plan)
        old_task = self.start(old_plan)
        old_review = self.pipeline.preview_output(old_task['task_id'])
        new_plan = self.pipeline.prepare(sid, 'images', output_root=self.output)
        task = self.start(new_plan)
        self.assertEqual(task['status'], 'images-ready', task)
        review = self.pipeline.preview_output(task['task_id'])
        build = archive_stage.ArchiveStage.build

        def confirm_after_build(stage):
            output = build(stage)
            self.sessions.confirm_product(source['session_id'], 'B2')
            return output

        with patch.object(archive_stage.ArchiveStage, 'build', confirm_after_build):
            stopped = self.pipeline.pack_output(review['preview_id'], background=False)
        self.assertEqual(stopped['status'], 'review-pack-failed')
        self.assertIn('补图来源已经确认其他款号（B2）', stopped['error'])
        for unsafe in (old_task, stopped):
            self.assertFalse(list(Path(unsafe['delivery_root']).glob('ZIP-*')))
            self.assertFalse(list(self.pipeline.task_path(unsafe['task_id']).glob('pack-*.json')))
        with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号'):
            self.pipeline.pack_output(old_review['preview_id'], background=False)
        self.assertEqual(supplement.read_bytes(), Path(task['images_dir'], 'B012345671.PT01.png').read_bytes())

    def test_confirming_source_during_final_verification_blocks_all_new_deliveries(self):
        import image_zip
        from pipeline_v3 import Pipeline as LegacyPipeline
        from pipeline_v31 import Pipeline as RetainedPipeline
        from session_v3 import Sessions as LegacySessions
        from session_v31 import Sessions as RetainedSessions

        for mode in ('ordinary', 'slot', 'reviewed', 'legacy31', 'legacy30'):
            with self.subTest(mode=mode):
                state, source, _, supplement = self.supplement_without_source_product(' ' + mode)
                sid, source_id = state['session_id'], source['session_id']
                pipeline = self.pipeline
                if mode == 'legacy31':
                    pipeline = RetainedPipeline(RetainedSessions(self.sessions.workspace))
                elif mode == 'legacy30':
                    pipeline = LegacyPipeline(LegacySessions(self.sessions.workspace))
                if mode == 'slot':
                    plan = self.slot_plan(state, 'PT01')
                elif mode == 'legacy30':
                    plan = pipeline.prepare(sid, 'package')
                else:
                    plan = pipeline.prepare(sid, 'images' if mode == 'reviewed' else 'package', output_root=self.output)
                if mode == 'legacy30':
                    destination = None
                elif mode == 'reviewed':
                    generated = self.start(plan)
                    preview = pipeline.preview_output(generated['task_id'])
                    destination = Path(plan['delivery_root']) / ('ZIP-' + preview['preview_id'][:12])
                else:
                    destination = Path(plan['delivery_root'])
                checked = []

                def confirm_before_publish():
                    if destination is not None:
                        self.assertFalse(destination.exists())
                    result = self.retained_cli('workflow_v34.py', 'confirm-product', '--session', source_id, '--sku', 'B2')
                    self.assertEqual(result['product'], 'B2')
                    checked.append(supplement.read_bytes())

                if mode == 'slot':
                    export = pipeline.exports
                    save_receipt = export._record_completion

                    def confirm_during_receipt(*args):
                        result = save_receipt(*args)
                        if not checked:
                            confirm_before_publish()
                        return result

                    with patch.object(export, '_record_completion', side_effect=confirm_during_receipt):
                        failed = self.start(plan)
                elif mode == 'legacy30':
                    write_archives = image_zip.write_archives

                    def confirm_before_legacy_receipt(*args, **kwargs):
                        packages = write_archives(*args, **kwargs)
                        confirm_before_publish()
                        return packages

                    with patch.object(image_zip, 'write_archives', confirm_before_legacy_receipt):
                        failed = pipeline.start(plan['preview_id'], background=False)
                else:
                    inspect = archive_stage.ArchiveStage._inspect

                    def confirm_during_inspection(stage, path):
                        result = inspect(stage, path)
                        if not checked:
                            confirm_before_publish()
                        return result

                    with patch.object(archive_stage.ArchiveStage, '_inspect', confirm_during_inspection):
                        if mode == 'reviewed':
                            failed = pipeline.pack_output(preview['preview_id'], background=False)
                        else:
                            failed = pipeline.start(plan['preview_id'], background=False)
                self.assertEqual(checked, [supplement.read_bytes()])
                self.assertEqual(failed['status'], 'review-pack-failed' if mode == 'reviewed' else 'package-failed')
                self.assertIn('补图来源已经确认其他款号（B2）', failed['error'])
                if destination is None:
                    self.assertFalse(list(pipeline.task_path(failed['task_id']).glob('packages/*/*.zip')))
                else:
                    self.assertFalse(destination.exists())
                if mode == 'reviewed':
                    self.assertFalse(list(pipeline.task_path(failed['task_id']).glob('pack-*.json')))

    def test_source_confirmation_waits_until_the_reviewed_zip_is_published(self):
        state, source, _, supplement = self.supplement_without_source_product()
        plan = self.pipeline.exports.prepare(state['session_id'], 'images', colors=['Red'], slots=['PT01'], output_root=self.output)
        generated = self.start(plan)
        review = self.pipeline.preview_output(generated['task_id'])
        destination = Path(plan['delivery_root']) / ('ZIP-' + review['preview_id'][:12])
        contention = self.root / 'source-confirmation-waiting'
        child = None
        new_confirmation = '''
from contextlib import contextmanager
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import task_journal
from workflow_v34 import main

waiting, workspace, source_id = sys.argv[2:]
proof_lock = Path(workspace) / 'sessions-v3' / '.task-journal.lock'
claim = task_journal.file_claim

@contextmanager
def observe_claim(path):
    with claim(path) as claimed:
        if path == proof_lock and not claimed and not Path(waiting).exists():
            Path(waiting).touch()
        yield claimed

task_journal.file_claim = observe_claim
sys.argv = ['workflow_v34.py', 'confirm-product', '--workspace', workspace, '--session', source_id, '--sku', 'B2']
raise SystemExit(main())
'''

        def confirm_after_receipt(path, payload):
            nonlocal child
            durable_json(path, payload)
            if Path(path).name != 'pack-' + review['preview_id'] + '.json':
                return
            self.assertFalse(destination.exists())
            child = subprocess.Popen([sys.executable, '-B', '-X', 'utf8', '-c', new_confirmation, str(SCRIPTS),
                                      str(contention), str(self.sessions.workspace), source['session_id']],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8')
            deadline = time.monotonic() + 8
            while not contention.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(contention.exists(), 'confirm-product must wait before the ZIP becomes visible')
            self.assertFalse(destination.exists())

        try:
            with patch('pipeline_v32.durable_json', side_effect=confirm_after_receipt):
                packaged = self.pipeline.pack_output(review['preview_id'], background=False)
        finally:
            if child is not None:
                with child:
                    stdout, stderr = child.communicate(timeout=15)
        self.assertIsNotNone(child)
        self.assertEqual(child.returncode, 0, stdout + stderr)
        self.assertEqual(json.loads(stdout)['product'], 'B2')
        self.assert_zip(packaged, {'B012345671.PT01.png': supplement})
        self.assertEqual(Path(packaged['zip_files'][0]).parent, destination)
        with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号（B2）'):
            self.pipeline.preview_output(generated['task_id'])

    def test_reviewed_zip_can_use_frozen_images_without_current_draft_or_original(self):
        photo = self.write_image(self.root / 'A1 plain' / 'Red-1.png', 84)
        original = photo.read_bytes()
        state = self.sessions.open_root(photo.parent)
        sid = state['session_id']
        plan = self.pipeline.exports.prepare(sid, 'images', colors=['Red'], slots=['MAIN'], output_root=self.output)
        task = self.start(plan)
        self.assertEqual(task['status'], 'images-ready', task)
        self.sessions.file(sid).unlink()
        photo.unlink()
        review = self.pipeline.preview_output(task['task_id'])
        finished = self.pipeline.pack_output(review['preview_id'], background=False)
        self.assertEqual(finished['status'], 'packaged', finished)
        with ZipFile(finished['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B012345671.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), original)

    def test_later_verified_supplement_source_stops_open_and_new_previews(self):
        target, source, main, supplemental = self.supplement_without_source_product()
        previous_slot = self.slot_plan(target, 'PT01')
        previous_whole = self.pipeline.prepare(target['session_id'], 'package', output_root=self.output)
        self.sessions.confirm_product(source['session_id'], 'B2')

        for plan in (previous_slot, previous_whole):
            with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号'):
                self.start(plan)
        with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号'):
            self.slot_plan(target, 'PT01')
        rebuilt = self.sessions.present_product(self.sessions.open_root(main.parent))
        self.assertIn('补图来源已经确认其他款号', rebuilt['product_warning'])
        self.assertFalse(list(self.output.iterdir()))

        accepted = self.sessions.confirm_product(target['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(accepted, 'PT01')), {'B012345671.PT01.png': supplemental})

    def test_later_verified_supplement_source_changes_only_affected_slot_retry(self):
        target, source, main, _ = self.supplement_without_source_product()
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic ZIP failure')):
            original = self.start(self.slot_plan(target, 'MAIN'))
            affected = self.start(self.slot_plan(target, 'PT01'))
        self.assertEqual(original['status'], 'package-failed')
        self.assertEqual(affected['status'], 'package-failed')
        self.sessions.confirm_product(source['session_id'], 'B2')
        self.assert_zip(self.pipeline.retry_package(original['task_id'], background=False),
                        {'B012345671.MAIN.png': main})
        with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号'):
            self.pipeline.retry_package(affected['task_id'], background=False)

    def test_ordinary_output_rechecks_supplement_source_after_zip_build(self):
        target, source, _, _ = self.supplement_without_source_product()
        plan = self.pipeline.prepare(target['session_id'], 'package', output_root=self.output)
        write = archive_stage.write_batch

        def confirm_source(*args, **kwargs):
            result = write(*args, **kwargs)
            self.sessions.confirm_product(source['session_id'], 'B2')
            return result

        with patch('archive_stage.write_batch', confirm_source):
            task = self.start(plan)
        self.assertEqual(task['status'], 'package-failed')
        self.assertIn('补图来源已经确认其他款号', task['error'])
        self.assertFalse(Path(plan['delivery_root']).exists())
        with self.assertRaisesRegex(InputError, '补图来源已经确认其他款号'):
            self.pipeline.retry_package(task['task_id'], background=False)

    def test_saved_selection_and_both_saved_previews_recheck_whole_merger(self):
        state, _ = self.merged()
        root = Path(state['root'])
        main = root / 'Red-1.png'
        selected = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        self.assertEqual(selected['product'], 'B2')
        slot = self.slot_plan(selected)
        manifest = self.pipeline.exports.manifest(slot)
        whole_plan = self.pipeline.prepare(selected['session_id'], 'package', output_root=self.output)
        old_order = self.sessions.export(selected, confirmed=True)
        draft = self.sessions.export(selected)

        self.write_image(root / 'Red-2.png', 90)
        saved = Sessions(self.sessions.workspace)
        self.assertEqual(saved.present_product(saved.load(selected['session_id']))['product'], '')
        for operation in (
            lambda: self.slot_plan(selected),
            lambda: self.start(slot),
            lambda: self.start(whole_plan),
            lambda: self.pipeline.exports.from_manifest(manifest),
            lambda: self.sessions.import_order(selected['session_id'], old_order),
        ):
            with self.subTest(operation=operation), self.assertRaisesRegex(InputError, '请先明确款号'):
                operation()
        imported = self.sessions.import_order(selected['session_id'], draft)
        self.assertEqual(self.sessions.present_product(imported)['product'], '')

        confirmed = self.sessions.confirm_product(selected['session_id'], 'B2', imported['revision'])
        self.write_image(root / 'Red-2.png', 91)
        self.assert_zip(self.start(self.slot_plan(confirmed)), {'B012345672.MAIN.png': main})

    def test_application_rename_and_archive_preserve_evidence_for_the_same_images(self):
        state, _ = self.merged()
        root = Path(state['root'])
        layout = [{**row, 'position': None} if row['position'] == 2 else row for row in state['files']]
        laid_out = self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': layout})
        initial_job = self.start(self.pipeline.prepare(laid_out['session_id'], 'package', output_root=self.output))
        self.assert_zip(initial_job, {'B012345672.MAIN.png': root / 'Red-1.png'})
        organized = self.sessions.load(laid_out['session_id'])
        self.assertFalse((root / 'Red-2.png').exists())
        self.assertTrue(organized['archive_roots'])
        suffix = self.preparation.prepare('suffix', root=str(root), suffix='-7')
        renamed = self.preparation.start(suffix['preview_id'], background=False)
        self.assertEqual(renamed['status'], 'renamed', renamed)
        self.assert_zip(self.start(self.slot_plan(organized)), {'B012345672.MAIN.png': root / 'Red-1-7.png'})

    def test_legacy_automatic_draft_and_incomplete_prep_records_are_checked(self):
        state, task = self.merged()
        root = Path(state['root'])
        state_path = self.sessions.file(state['session_id'])
        legacy = load_json(state_path)
        legacy.pop('product_proof')
        durable_json(state_path, legacy)
        self.assertEqual(self.sessions.present_product(self.sessions.load(state['session_id']))['product'], 'B2')
        durable_json(state_path, {**legacy, 'product': 'A1'})
        self.assertEqual(self.sessions.present_product(self.sessions.load(state['session_id']))['product'], '')
        self.assertEqual(self.sessions.open_root(root)['product'], '')
        durable_json(state_path, legacy)
        self.write_image(root / 'Red-2.png', 96)
        self.assertEqual(self.sessions.present_product(self.sessions.load(state['session_id']))['product'], '')

        task_path = self.preparation.task_dir(task['task_id']) / 'task.json'
        durable_json(task_path, {**task, 'status': 'running'})
        reopened = self.sessions.open_root(root)
        self.assertEqual(reopened['product'], '')
        task_path.unlink()
        self.assertEqual(self.sessions.open_root(root)['product'], '')

    def test_explicit_whole_root_correction_survives_new_layout_and_selection(self):
        state, _ = self.merged()
        root = Path(state['root'])
        confirmed = self.sessions.confirm_product(state['session_id'], 'A1')
        root_drop = self.drops.preview([str(root)])
        rebuilt = self.drops.apply(root_drop['preview_id'], 'new')['session']
        self.assertEqual(rebuilt['product'], 'A1')
        main = root / 'Red-1.png'
        subset = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        self.assert_zip(self.start(self.slot_plan(subset)), {'B012345671.MAIN.png': main})
        self.assertEqual(self.sessions.confirm_product(subset['session_id'], 'B2')['product'], 'B2')
        self.assertEqual(self.sessions.open_root(root)['product'], 'A1')

        # The original prep inventory would still match after cancelling a
        # user-added photo, but the latest explicit decision covered it.
        extra = self.write_image(root / 'Red-3.png', 109)
        resumed = self.drops.apply(self.drops.preview([str(root)], confirmed['session_id'])['preview_id'])['session']
        self.sessions.confirm_product(resumed['session_id'], 'A1')
        extra.unlink()
        other = self.write_image(self.root / 'Unknown later' / 'Red-4.png', 36)
        plan = self.merge_plan(root, other.parent)
        self.assertEqual(plan['merge_product'], '')
        self.assertIn(str(root), plan['merge_unresolved_sources'])
        self.assertEqual(self.sessions.open_root(root)['product'], '')

    def test_older_automatic_recent_draft_stops_after_separate_explicit_correction(self):
        original, _ = self.merged()
        root = Path(original['root'])
        main = root / 'Red-1.png'
        old_selection = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        correction = self.sessions.open_root(root)
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic output failure')):
            approved = self.start(self.slot_plan(old_selection))
        self.assertEqual(approved['status'], 'package-failed', approved)
        self.sessions.confirm_product(correction['session_id'], 'A1')

        for old in (original, old_selection):
            state = self.sessions.present_product(self.sessions.load(old['session_id']))
            self.assertEqual(state['product'], '')
            self.assertIn('其他草稿选择不同款号', state['product_warning'])
            with self.assertRaisesRegex(InputError, '其他草稿选择不同款号'):
                self.slot_plan(old)
        with self.assertRaisesRegex(InputError, '其他草稿选择不同款号'):
            self.pipeline.retry_package(approved['task_id'], background=False)

        added = self.write_image(root / 'Red-3.png', 108)
        corrected = self.drops.apply(self.drops.preview([str(root)], correction['session_id'])['preview_id'])
        self.sessions.confirm_product(corrected['session']['session_id'], 'A1')
        added.unlink()
        with self.assertRaisesRegex(InputError, '其他草稿选择不同款号'):
            self.slot_plan(old_selection)

        # A task-specific explicit selection stays bound to its selected image.
        explicit = self.sessions.confirm_product(old_selection['session_id'], 'B2')
        self.assert_zip(self.start(self.slot_plan(explicit)), {'B012345672.MAIN.png': main})

    def test_ordinary_retry_rejects_a_newer_verified_conflicting_whole_folder_choice(self):
        auto, _ = self.merged()
        plan = self.pipeline.prepare(auto['session_id'], 'package', output_root=self.output)
        with patch('archive_stage.write_batch', side_effect=OSError('synthetic ZIP failure')):
            failed = self.start(plan)
        self.assertEqual(failed['status'], 'package-failed')
        corrected = self.sessions.open_root(auto['root'])
        self.sessions.confirm_product(corrected['session_id'], 'A1')
        with self.assertRaisesRegex(InputError, '其他草稿选择不同款号'):
            self.pipeline.retry_package(failed['task_id'], background=False)
        self.assertFalse(Path(plan['delivery_root']).exists())

    def test_fixed_retry_preserves_an_unrelated_added_color_and_unselected_photo_choice(self):
        auto, _ = self.merged()
        root = Path(auto['root'])
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic ZIP failure')):
            failed = self.start(self.slot_plan(auto))
        self.assertEqual(failed['status'], 'package-failed')
        subset = self.drops.apply(self.drops.preview([str(root / 'Red-2.png')])['preview_id'])['session']
        self.sessions.confirm_product(subset['session_id'], 'A1')
        extra = self.write_image(root / 'Blue-1.png', 99)
        self.drops.apply(self.drops.preview([str(extra)], auto['session_id'])['preview_id'])
        self.assert_zip(self.pipeline.retry_package(failed['task_id'], background=False),
                        {'B012345672.MAIN.png': root / 'Red-1.png'})

    def test_new_source_confirmation_invalidates_an_already_open_merge_preview(self):
        original, _ = self.merged()
        root = Path(original['root'])
        other = self.write_image(self.root / 'Unknown later' / 'Red-4.png', 36)
        earlier = self.merge_plan(root, other.parent)
        self.assertEqual(earlier['merge_product'], 'B2')
        correction = self.sessions.open_root(root)
        self.sessions.confirm_product(correction['session_id'], 'A1')

        with self.assertRaisesRegex(InputError, '款号依据已变化'):
            self.preparation.start(earlier['preview_id'], background=False)
        self.assertFalse(Path(earlier['destination']).exists())
        self.assertEqual(self.merge_plan(root, other.parent)['merge_product'], 'A1')

    def test_report_switch_never_confirms_a_stale_sku_through_canonical_spelling(self):
        initial, _ = self.merged()
        root = Path(initial['root'])
        self.write_image(root / 'Red-3.png', 103)
        resumed = self.drops.apply(self.drops.preview([str(root)], initial['session_id'])['preview_id'])['session']
        self.assertEqual(resumed['product'], '')
        report = self.root / 'corrected.tsv'
        report.write_text('seller-sku\tasin1\nA1-Red-S\tB012345671\nb2-Red-S\tB012345673\n',
                          encoding='utf8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        change = self.sessions.switch_preview(initial['session_id'])
        switched = self.sessions.switch_catalog(initial['session_id'], change['version'], change['revision'])
        self.assertEqual(switched['product_proof']['kind'], 'merge')
        self.assertEqual(self.sessions.present_product(switched)['product'], '')
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(switched)
        confirmed = self.sessions.confirm_product(switched['session_id'], 'b2')
        self.assert_zip(self.start(self.slot_plan(confirmed)), {'B012345673.MAIN.png': root / 'Red-1.png'})

    def test_a_shared_photo_does_not_assign_another_folder_or_legacy_draft_sku(self):
        state, _ = self.merged()
        root = self.root / 'Unrelated listing'
        unique = self.write_image(root / 'Red-3.png', 120)
        copyfile(Path(state['root']) / 'Red-1.png', root / 'Red-1.png')
        fresh = self.sessions.open_root(root)
        self.assertEqual(fresh['product'], '')
        legacy = {**fresh, 'product': 'B2'}
        durable_json(self.sessions.file(fresh['session_id']), legacy)
        # Older releases saved product names alongside color hints.
        hints = self.sessions.hints()
        shared = next(row for row in fresh['files'] if Path(row['source_path']).name == 'Red-1.png')
        hints[self.sessions.hint_key('Red-1.png', shared['sha256'])]['products'] = ['B2']
        durable_json(self.sessions.hints_file, hints)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(legacy, 'PT01')
        confirmed = self.sessions.confirm_product(fresh['session_id'], 'A1')
        self.assert_zip(self.start(self.slot_plan(confirmed, 'PT01')), {'B012345671.PT01.png': unique})

    def test_cross_folder_copy_does_not_infer_first_directory_sku(self):
        first = self.write_image(self.root / 'A1 photos' / 'Red-1.png', 30)
        other = self.write_image(self.root / 'B2 photos' / 'Red-2.png', 60)
        mixed = self.drops.apply(self.drops.preview([str(first), str(other)])['preview_id'])['session']
        self.assertEqual(mixed['product'], '')
        self.assertEqual(self.sessions.open_root(mixed['root'])['product'], '')
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(mixed)

        for entry in ('workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py'):
            with self.subTest(entry=entry):
                reopened = self.retained_cli(entry, 'open', '--root', mixed['root'])
                self.assertEqual(reopened['product'], '')
                rejected = self.retained_cli(entry, 'run', *self.retained_session_options(entry, reopened['session_id']),
                                             expect=2)
                self.assertIn('款号或 seller SKU', rejected['error'])
                if entry == 'workflow_v33.py':
                    rejected = self.retained_cli(entry, 'slot-run', '--session', reopened['session_id'],
                                                 '--slot', 'PT01', '--output-root', self.output, expect=2)
                    self.assertIn('请先明确', rejected['error'])

                    # A draft written before the fix can still contain the inferred SKU.
                    stale = self.sessions.file(reopened['session_id'])
                    record = load_json(stale)
                    record.pop('product_proof', None)
                    durable_json(stale, {**record, 'product': 'A1'})
                    rejected = self.retained_cli(entry, 'slot-run', '--session', reopened['session_id'],
                                                 '--slot', 'PT01', '--output-root', self.output, expect=2)
                    self.assertIn('请先明确', rejected['error'])
                    self.assertFalse(list(self.output.iterdir()))
                    self.retained_cli(entry, 'confirm-product', '--session', reopened['session_id'], '--sku', 'B2')
                    task = self.retained_cli(entry, 'slot-run', '--session', reopened['session_id'],
                                             '--slot', 'PT01', '--output-root', self.output)
                    self.assert_zip(task, {'B012345672.PT01.png': other})

    def test_renaming_legacy_shared_photo_does_not_erase_its_sku_warning(self):
        for action in ('organize', 'rename-only'):
            with self.subTest(action=action):
                root = self.root / action
                source = self.write_image(root / 'Red.png', 50)
                initial = self.sessions.open_root(root)
                shared = initial['files'][0]
                hints = self.sessions.hints()
                hints[self.sessions.hint_key(source.name, shared['sha256'])] = {'colors': ['Red'], 'products': ['B2']}
                durable_json(self.sessions.hints_file, hints)
                durable_json(self.sessions.file(initial['session_id']), {**initial, 'product': 'B2'})
                with self.assertRaisesRegex(InputError, '请先明确款号'):
                    self.slot_plan(initial)

                targets = [{'id': shared['id'], 'name': 'Red-custom.png'}] if action == 'rename-only' else None
                job = self.start(self.pipeline.prepare(initial['session_id'], 'organize', operation=action, targets=targets))
                self.assertEqual(job['status'], 'organized', job)
                renamed = self.sessions.load(initial['session_id'])['files'][0]
                self.assertNotEqual(Path(renamed['source_path']).name, source.name)
                self.assertEqual(renamed['origin_relative'], source.name)
                with self.assertRaisesRegex(InputError, '请先明确款号'):
                    self.slot_plan(initial)

    def test_already_confirmed_slot_retry_keeps_frozen_product(self):
        state, _ = self.merged()
        root = Path(state['root'])
        main = root / 'Red-1.png'
        selected = self.drops.apply(self.drops.preview([str(main)])['preview_id'])['session']
        plan = self.slot_plan(selected)
        with patch('export_v33.SlotExport._write_archives', side_effect=OSError('synthetic output failure')):
            failed = self.start(plan)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.write_image(root / 'Red-2.png', 97)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(selected)
        self.assert_zip(self.pipeline.retry_package(failed['task_id'], background=False),
                        {'B012345672.MAIN.png': main})


if __name__ == '__main__':
    unittest.main()
