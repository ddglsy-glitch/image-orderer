"""Exercise SKU provenance with synthetic images and real ZIP output."""
import os
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
sys.path.insert(0, str(Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()))

import catalog_data
from drops_v34 import Drops
from image_zip import InputError, load_json
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v34 import Sessions


class MergeProvenanceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-merge-proof-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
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
        with patch('image_zip.write_archives', side_effect=OSError('synthetic output failure')):
            approved = self.start(self.slot_plan(old_selection))
        self.assertEqual(approved['status'], 'package-failed', approved)
        self.sessions.confirm_product(correction['session_id'], 'A1')

        for old in (original, old_selection):
            state = self.sessions.present_product(self.sessions.load(old['session_id']))
            self.assertEqual(state['product'], '')
            self.assertIn('其他草稿选择不同款号', state['product_warning'])
            with self.assertRaisesRegex(InputError, '其他草稿选择不同款号'):
                self.slot_plan(old)
        self.assert_zip(self.pipeline.retry_package(approved['task_id'], background=False),
                        {'B012345672.MAIN.png': main})

        added = self.write_image(root / 'Red-3.png', 108)
        corrected = self.drops.apply(self.drops.preview([str(root)], correction['session_id'])['preview_id'])
        self.sessions.confirm_product(corrected['session']['session_id'], 'A1')
        added.unlink()
        with self.assertRaisesRegex(InputError, '其他草稿选择不同款号'):
            self.slot_plan(old_selection)

        # A task-specific explicit selection stays bound to its selected image.
        explicit = self.sessions.confirm_product(old_selection['session_id'], 'B2')
        self.assert_zip(self.start(self.slot_plan(explicit)), {'B012345672.MAIN.png': main})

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
        with patch('image_zip.write_archives', side_effect=OSError('synthetic output failure')):
            failed = self.start(plan)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.write_image(root / 'Red-2.png', 97)
        with self.assertRaisesRegex(InputError, '请先明确款号'):
            self.slot_plan(selected)
        self.assert_zip(self.pipeline.retry_package(failed['task_id'], background=False),
                        {'B012345672.MAIN.png': main})


if __name__ == '__main__':
    unittest.main()
