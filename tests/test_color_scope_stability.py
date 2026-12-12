"""Check that ambiguous photo labels and one-off batch choices stay explicit."""
import json
import os
from pathlib import Path
from shutil import copyfile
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

from catalog_v31 import Reports
from drops_v34 import Drops
from image_zip import InputError, load_json, sha256
from pipeline_v3 import transition
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import infer_color_match
from session_v34 import Sessions
from scope_v32 import ALL


def colors(*labels):
    return {'mode': 'colors', 'colors': list(labels)}


class ColorScopeStabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-color-scope-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.workspace, self.root, self.output = self.base / 'workspace', self.base / 'ME1', self.base / 'output'
        self.root.mkdir()
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.pipeline = Pipeline(self.sessions)

    def draft(self, labels, filenames):
        report = self.base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nME2-Black-S\tB999999999\n' + ''.join(
            f'ME1-{label}-S\tB{i:09d}\n' for i, label in enumerate(labels, 1)), encoding='utf8')
        reports = Reports(self.sessions)
        reports.apply(reports.preview(report)['preview_id'])
        for i, filename in enumerate(filenames):
            Image.new('RGB', (5, 4), (i, 100, 200)).save(self.root / filename)
        return self.sessions.open_root(self.root)

    def test_scoped_retry_verifies_frozen_slots_after_unselected_photo_is_replaced(self):
        state = self.draft(['Red', 'Blue'], ['Red-10.png', 'Red-20.png', 'Blue-10.png'])
        sid = state['session_id']
        plan = self.pipeline.prepare(sid, 'package', scope=colors('Red'), output_root=self.output)
        blue = self.root / 'Blue-10.png'
        held_blue = blue.rename(self.base / 'original-blue.png')
        blue.write_bytes(held_blue.read_bytes())
        with self.assertRaisesRegex(InputError, '缺失或已改动'):
            self.pipeline.start(plan['preview_id'], background=False)
        self.assertTrue((self.root / 'Red-10.png').exists())
        blue.rename(self.base / 'replacement-blue.png')
        held_blue.rename(blue)

        with patch('archive_stage.ArchiveStage.build', side_effect=OSError('synthetic output failure')):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        red = self.root / 'Red-1.png'
        second = self.root / 'Red-2.png'
        original = red.read_bytes()
        expected_second = second.read_bytes()
        draft = self.sessions.load(sid)
        self.sessions.update(sid, dict(revision=draft['revision'], layout=draft['files'], scope=colors('Blue')))
        held_blue = blue.rename(self.base / 'saved-blue.png')
        Image.new('RGB', (7, 6), 'blue').save(blue)
        blue_id, blue_bytes = blue.stat().st_ino, blue.read_bytes()
        held_red = red.rename(self.base / 'original-red.png')
        red.write_bytes(original)
        self.assertNotEqual(held_red.stat().st_ino, red.stat().st_ino)
        rejected = self.command('retry', '--task', failed['task_id'], expect=2)
        self.assertIn(red.name, rejected['error'])
        self.assertFalse(list(self.output.rglob('*.zip')))
        red.rename(self.base / 'replacement-red.png')
        held_red.rename(red)
        ready = self.command('retry', '--task', failed['task_id'])
        self.assertEqual(ready['status'], 'packaged', ready)
        path, = ready['zip_files']
        with ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {'B000000001.MAIN.png', 'B000000001.PT01.png'})
            self.assertEqual(archive.read('B000000001.MAIN.png'), original)
            self.assertEqual(archive.read('B000000001.PT01.png'), expected_second)
        self.assertEqual((blue.stat().st_ino, blue.read_bytes()), (blue_id, blue_bytes))
        self.assertEqual(self.sessions.load(sid)['scope'], colors('Blue'))

    def test_first_output_rechecks_full_inventory_after_organizing(self):
        draft = self.draft(['Red', 'Blue'], ['Red-10.png', 'Blue-10.png'])
        plan = self.pipeline.prepare(draft['session_id'], 'package', scope=colors('Red'), output_root=self.output)
        blue = self.root / 'Blue-10.png'
        package = self.pipeline._package
        def replace_after_organizing(plan, state, task):
            self.assertEqual(task['status'], 'organized')
            keep = blue.rename(self.base / 'old-blue.png')
            blue.write_bytes(keep.read_bytes())
            return package(plan, state, task)
        with patch.object(self.pipeline, '_package', side_effect=replace_after_organizing):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        self.assertIn(blue.name, failed['error'])
        self.assertFalse(list(self.output.rglob('*.zip')))
        retry = self.pipeline.retry_package(failed['task_id'], background=False)
        self.assertEqual(retry['status'], 'packaged', retry)
        with ZipFile(retry['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.MAIN.png'])
            self.assertEqual(archive.read('B000000001.MAIN.png'), (self.root / 'Red-1.png').read_bytes())

    def test_scoped_retry_worker_rechecks_a_selected_identity_after_admission(self):
        state = self.draft(['Red', 'Blue'], ['Red-10.png', 'Blue-10.png'])
        plan = self.pipeline.prepare(state['session_id'], 'package', scope=colors('Red'), output_root=self.output)
        with patch('archive_stage.ArchiveStage.build', side_effect=OSError('synthetic output failure')):
            failed = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'package-failed', failed)
        red = self.root / 'Red-1.png'
        start = self.pipeline._start_retry_worker
        def change_selected(*args, **kwargs):
            held = red.rename(self.base / 'approved.png')
            red.write_bytes(held.read_bytes())
            self.assertNotEqual(held.stat().st_ino, red.stat().st_ino)
            return start(*args, **kwargs)
        with patch.object(self.pipeline, '_start_retry_worker', side_effect=change_selected):
            result = self.pipeline.retry_package(failed['task_id'], background=False)
        self.assertEqual(result['status'], 'package-failed', result)
        self.assertIn(red.name, result['error'])
        self.assertFalse(list(self.output.rglob('*.zip')))

    def command(self, command, *args, expect=0):
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'workflow_v34.py'),
             command, '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf8', check=False,
        )
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def change_scope(self, state, scope):
        return self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': state['files'], 'scope': scope})

    def test_advanced_rename_counts_only_explicit_targets_including_old_previews(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png', 'Red-2.png', 'Blue-1.png'])
        by_name = {Path(row['source_path']).name: row for row in state['files']}
        chosen = by_name['Red-2.png']['id']
        plan = self.pipeline.prepare(state['session_id'], 'organize', operation='rename-only',
                                     targets=[{'id': chosen, 'name': 'corrected.png'}])
        self.assertEqual(plan['processed_ids'], [chosen])
        self.assertEqual(set(plan['untouched_ids']), {by_name['Blue-1.png']['id'], by_name['Red-1.png']['id']})
        self.assertEqual(plan['handled_colors'], ['Red'])
        self.assertEqual(plan['untouched_colors'], ['Blue'])
        # A previously saved preview retained the right targets but counted its whole color scope.
        from rename_files import durable_json
        plan.update(processed_ids=[row['id'] for row in state['files']], handled_colors=['Blue', 'Red'],
                    untouched_ids=[], untouched_colors=[])
        durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
        job = self.command('run', '--preview-id', plan['preview_id'])
        self.assertEqual((job['selected_images'], job['extra_images']), (1, 0))
        self.assertEqual(job['handled_colors'], ['Red'])
        self.assertEqual(job['untouched_colors'], ['Blue'])
        self.assertEqual({p.name for p in self.root.iterdir()}, {'Blue-1.png', 'Red-1.png', 'corrected.png'})

    def test_filename_keeps_punctuation_and_accepts_same_name_aliases(self):
        self.assertEqual(infer_color_match('Blue-Green 3.jpg', ['BlueGreen', 'Blue-Green']), ('Blue-Green', []))
        self.assertEqual(infer_color_match('ＢＬＵＥ Ｇｒｅｅｎ.1.jpg', ['BlueGreen', 'blue green']), ('BlueGreen', []))
        self.assertEqual(infer_color_match('Blue.Green.jpg', ['BlueGreen']), (None, ['BlueGreen']))
        self.assertEqual(infer_color_match('Navy (9） (1).png', ['Navy']), ('Navy', []))
        self.assertEqual(infer_color_match('other.png', ['Red']), (None, []))
        state = self.draft(['BlueGreen', 'Blue-Green'], ['BlueGreen 3.jpg', 'Blue-Green 3.jpg'])
        self.assertEqual({row['color']: row['position'] for row in state['files']}, {'BlueGreen': 1, 'Blue-Green': 1})
        batch = self.pipeline.prepare(state['session_id'], 'organize', scope=colors('blue-green'))
        self.assertEqual(batch['handled_colors'], ['Blue-Green'])
        self.assertEqual(batch['untouched_colors'], ['BlueGreen'])
        self.assertEqual(self.pipeline.start(batch['preview_id'], background=False)['status'], 'organized')
        self.assertTrue((self.root / 'BlueGreen 3.jpg').is_file())
        self.assertTrue((self.root / 'Blue-Green-1.jpg').is_file())

    def test_true_matches_require_confirmation_without_blocking_other_colors(self):
        state = self.draft(['Red', 'Red-1', 'Blue'], ['Red-1.jpg', 'Blue.jpg', 'other.jpg'])
        by_name = {Path(row['source_path']).name: row for row in state['files']}
        uncertain = by_name['Red-1.jpg']
        uid = uncertain['id']
        self.assertIsNone(uncertain['color'])
        self.assertIsNone(uncertain['position'])
        self.assertEqual(set(uncertain['color_candidates']), {'Red', 'Red-1'})
        self.assertNotIn('color_candidates', by_name['other.jpg'])
        sid = state['session_id']
        for action in ('organize', 'images', 'package'):
            with self.subTest(action=action), self.assertRaisesRegex(InputError, '确认图片颜色：Red-1.jpg'):
                self.pipeline.prepare(sid, action, output_root=self.output)
        with self.assertRaisesRegex(InputError, '确认图片颜色：Red-1.jpg'):
            self.pipeline.prepare(sid, 'organize', operation='rename-only', targets=[{'id': uid, 'name': 'chosen.jpg'}])
        blue = self.pipeline.prepare(sid, 'organize', scope=colors('Blue'))
        self.assertIn(uid, blue['untouched_ids'])
        self.assertTrue(all((self.root / name).is_file() for name in by_name))
        uncertain.update(color='Red-1', position=1)
        state = self.sessions.update(sid, {'revision': state['revision'], 'layout': state['files']})
        confirmed = self.pipeline.prepare(sid, 'organize')
        self.assertIn(by_name['other.jpg']['id'], {row['id'] for row in confirmed['summary'] if row['extra']})
        self.assertIn(uid, confirmed['processed_ids'])

    def test_new_merge_delivery_keeps_frozen_manual_colors_and_unassigned_rows(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png', 'Red-3.png'])
        main = self.root / 'Red-1.png'
        source = self.base / 'ME1 alternate'
        source.mkdir()
        Image.new('RGB', (5, 4), 'green').save(source / 'Red-2.png')
        layout = [{**row, 'color': 'Blue'} if Path(row['source_path']) == main
                  else {**row, 'color': None, 'position': None} for row in state['files']]
        self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': layout})

        # The exact plan's Blue must win even if an older matching-name hint says Red.
        self.sessions.remember_colors([{'destination': str(main), 'sha256': sha256(main), 'color': 'Red'}], 'older-hint')
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('merge', sources=[self.root, source], output_root=self.output, session_id=state['session_id'])
        self.assertEqual({Path(row['source']).name: row['color'] for row in plan['rows']},
                         {'Red-1.png': 'Blue', 'Red-2.png': 'Red', 'Red-3.png': None})
        merged = prep.start(plan['preview_id'], background=False)
        self.assertEqual(merged['status'], 'merge-ready', merged)
        delivered = self.sessions.load(merged['session_id'])
        by_name = {Path(row['source_path']).name: (row['color'], row['position']) for row in delivered['files']}
        self.assertEqual(by_name, {'Red-1.png': ('Blue', 1), 'Red-2.png': ('Red', 1), 'Red-3.png': (None, None)})
        package = self.pipeline.exports.prepare(delivered['session_id'], 'package', colors=['Blue'], slots=['MAIN'],
                                                output_root=self.output)
        result = self.pipeline.start(package['preview_id'], background=False)
        self.assertEqual(result['status'], 'packaged', result)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000002.MAIN.png'])
            self.assertEqual(archive.read('B000000002.MAIN.png'), main.read_bytes())

    def test_cli_open_recovers_verified_suffix_color_for_only_the_exact_photo(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png'])
        sid = state['session_id']
        original = self.root / 'Red-1.png'
        content = original.read_bytes()
        self.sessions.update(sid, {'revision': state['revision'],
                                   'layout': [{**state['files'][0], 'color': 'Blue'}]})
        suffix = self.command('suffix-preview', '--root', self.root, '--suffix=-', '--session', sid)
        self.assertEqual(self.command('suffix-run', '--preview-id', suffix['preview_id'])['status'], 'renamed')
        renamed = self.root / 'Red-1-.png'
        self.assertEqual(Path(suffix['rows'][0]['destination']), renamed)
        self.sessions.file(sid).unlink()  # The completed suffix has its own evidence.

        rebuilt = self.command('open', '--root', self.root)
        row, = rebuilt['files']
        self.assertEqual((row['color'], row['position']), ('Blue', 1))
        job = self.command('slot-run', '--session', rebuilt['session_id'], '--output-root', self.output)
        with ZipFile(job['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000002.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), content)

        unrelated = self.base / 'ME1 other'
        unrelated.mkdir()
        copyfile(renamed, unrelated / renamed.name)
        self.assertEqual(self.command('open', '--root', unrelated)['files'][0]['color'], 'Red')
        # The same path and bytes with a new file identity also lack the proven Blue history.
        held = renamed.rename(renamed.with_suffix('.held'))
        copyfile(held, renamed)
        self.assertEqual(sha256(held), sha256(renamed))
        review = self.command('open', '--root', self.root, expect=2)['reorder_review']
        self.assertEqual(review['changed_files'], [
            {'file': renamed.name, 'content_changed': False, 'identity_changed': True}])
        replacement = self.command('open', '--root', self.root, '--confirm-reorder', review['review_id'])
        self.assertEqual(replacement['files'][0]['color'], 'Red')

        # When the filename gives no color at all, an unrelated suffix hint is only a suggestion.
        held.replace(renamed)
        custom = self.command('suffix-preview', '--root', self.root, '--suffix=-custom',
                              '--session', rebuilt['session_id'])
        self.assertEqual(self.command('suffix-run', '--preview-id', custom['preview_id'])['status'], 'renamed')
        renamed = Path(custom['rows'][0]['destination'])
        (unrelated / 'Red-1-.png').unlink()
        copyfile(renamed, unrelated / renamed.name)
        review = self.command('open', '--root', unrelated, expect=2)['reorder_review']
        self.assertEqual(review['missing_files'], ['Red-1-.png'])
        unopened = self.command('open', '--root', unrelated, '--confirm-reorder', review['review_id'])
        row, = unopened['files']
        self.assertEqual((row['color'], row['position'], row['color_candidates']), (None, None, ['Blue']))
        self.assertEqual(unopened['color_hint_warnings'], [renamed.name])

    def test_merge_and_drop_restore_suffix_color_only_from_the_exact_source(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png'])
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'],
                                   'layout': [{**state['files'][0], 'color': 'Blue'}]})
        suffix = self.command('suffix-preview', '--root', self.root, '--suffix=-custom', '--session', sid)
        self.assertEqual(self.command('suffix-run', '--preview-id', suffix['preview_id'])['status'], 'renamed')
        exact = Path(suffix['rows'][0]['destination'])
        outside = self.base / 'ME1 other'
        outside.mkdir()
        foreign = outside / exact.name
        copyfile(exact, foreign)
        self.sessions.file(sid).unlink()  # Require the exact suffix record rather than the source draft.

        merge = self.command('merge-preview', '--folder', self.root, '--folder', outside, '--output-root', self.output)
        by_source = {row['source']: row for row in merge['rows']}
        self.assertEqual(by_source[str(exact)]['color'], 'Blue')
        self.assertIsNone(by_source[str(foreign)]['color'])
        self.assertEqual(by_source[str(foreign)]['color_candidates'], ['Blue'])
        joined = self.command('merge-run', '--preview-id', merge['preview_id'])
        joined_state = self.sessions.load(joined['session_id'])
        self.assertEqual({row['color'] for row in joined_state['files']}, {'Blue', None})
        merged_output = self.command('slot-run', '--session', joined['session_id'],
                                     '--color', 'Blue', '--output-root', self.output)
        with ZipFile(merged_output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000002.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), exact.read_bytes())

        target = self.base / 'ME1 target'
        target.mkdir()
        Image.new('RGB', (5, 4), 'red').save(target / 'Red-1.png')
        target_state = self.command('open', '--root', target)
        drops = Drops(self.sessions)
        supplement = drops.preview([str(exact), str(foreign)], target_state['session_id'])
        confirmed = drops.apply(supplement['preview_id'])['session']
        originals = {row['drop_origin']['source_path']: row for row in confirmed['files'] if row.get('drop_origin')}
        self.assertEqual(originals[str(exact)]['color'], 'Blue')
        self.assertIsNone(originals[str(foreign)]['color'])
        self.assertEqual(originals[str(foreign)]['color_candidates'], ['Blue'])
        layout = [{**row, 'position': 1} if row is originals[str(exact)] else row for row in confirmed['files']]
        target_id = confirmed['session_id']
        self.sessions.update(target_id, {'revision': confirmed['revision'], 'layout': layout})
        drop_output = self.command('slot-run', '--session', target_id, '--color', 'Blue', '--output-root', self.output)
        with ZipFile(drop_output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000002.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), exact.read_bytes())

    def test_cli_open_recovers_suffix_color_after_exit_before_terminal_task_write(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png'])
        sid = state['session_id']
        self.sessions.update(sid, {'revision': state['revision'],
                                   'layout': [{**state['files'][0], 'color': 'Blue'}]})
        suffix = self.command('suffix-preview', '--root', self.root, '--suffix=-', '--session', sid)
        code = '''
import os, sys
sys.path.insert(0, sys.argv[1])
import preparation_v33
from workflow_v34 import main
write = preparation_v33.durable_json
def stop_before_terminal_task(path, value):
    if path.name == 'task.json' and value.get('status') == 'renamed':
        os._exit(91)
    write(path, value)
preparation_v33.durable_json = stop_before_terminal_task
sys.argv = ['workflow_v34.py', 'suffix-run', '--workspace', sys.argv[2], '--preview-id', sys.argv[3]]
raise SystemExit(main())
'''
        interrupted = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code,
                                      str(SCRIPTS), str(self.workspace), suffix['preview_id']],
                                     capture_output=True, text=True, encoding='utf8', timeout=20)
        self.assertEqual(interrupted.returncode, 91, interrupted.stdout + interrupted.stderr)
        job_dir = self.workspace / 'prep-tasks-v33' / suffix['task_id']
        self.assertEqual(load_json(job_dir / 'task.json')['status'], 'running')
        self.assertEqual(load_json(job_dir / 'rename-record.json')['status'], 'applied')

        rebuilt = self.command('open', '--root', self.root)
        self.assertEqual(rebuilt['files'][0]['color'], 'Blue')
        result = self.command('slot-run', '--session', rebuilt['session_id'], '--output-root', self.output)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000002.MAIN.png'])
            self.assertEqual(archive.read(archive.namelist()[0]), Path(suffix['rows'][0]['destination']).read_bytes())

    def test_reopen_with_conflicting_verified_suffixes_requires_color_confirmation(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png'])
        sid = state['session_id']
        blue = self.sessions.update(sid, {'revision': state['revision'],
                                        'layout': [{**state['files'][0], 'color': 'Blue'}]})
        suffix = self.command('suffix-preview', '--root', self.root, '--suffix=-', '--session', sid)
        self.assertEqual(self.command('suffix-run', '--preview-id', suffix['preview_id'])['status'], 'renamed')
        rename = self.pipeline.prepare(sid, 'organize', operation='rename-only',
                                       targets=[{'id': blue['files'][0]['id'], 'name': 'Red-1.png'}])
        self.assertEqual(self.pipeline.start(rename['preview_id'], background=False)['status'], 'organized')
        current = self.sessions.load(sid)
        self.sessions.update(sid, {'revision': current['revision'],
                                   'layout': [{**current['files'][0], 'color': 'Red'}]})
        suffix = self.command('suffix-preview', '--root', self.root, '--suffix=-', '--session', sid)
        self.assertEqual(self.command('suffix-run', '--preview-id', suffix['preview_id'])['status'], 'renamed')

        review = self.command('open', '--root', self.root, expect=2)['reorder_review']
        self.assertEqual(review['unplaced'], ['Red-1-.png'])
        rebuilt = self.command('open', '--root', self.root, '--confirm-reorder', review['review_id'])
        row, = rebuilt['files']
        self.assertIsNone(row['color'])
        self.assertIsNone(row['position'])
        self.assertEqual(set(row['color_candidates']), {'Blue', 'Red'})
        self.assertEqual(rebuilt['color_hint_warnings'], ['Red-1-.png'])
        rejected = self.command('run', '--session', rebuilt['session_id'],
                                '--output-root', self.output, expect=2)
        self.assertIn('确认图片颜色：Red-1-.png', rejected['error'])
        self.assertFalse(list(self.output.iterdir()))

    def test_reopen_uses_reliable_name_and_later_manual_color_instead_of_old_suffix_hint(self):
        state = self.draft(['Red', 'Blue'], ['Red-1.png', 'Red-2.png'])
        sid = state['session_id']
        before = {Path(row['source_path']).name: Path(row['source_path']).read_bytes() for row in state['files']}

        def assign(current, label):
            return self.sessions.update(sid, {'revision': current['revision'], 'layout': [
                {**row, 'color': label, 'position': row['position'] if label else None}
                for row in current['files']
            ]})

        state = assign(state, 'Blue')
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('suffix', root=self.root, suffix='-2', session_id=sid)
        self.assertEqual(prep.start(plan['preview_id'], background=False)['status'], 'renamed')
        assign(self.sessions.load(sid), 'Red')
        rebuilt = self.sessions.open_root(self.root)
        self.assertEqual([row['color'] for row in rebuilt['files']], ['Red', 'Red'])
        plan = self.pipeline.exports.prepare(rebuilt['session_id'], 'package', slots=['MAIN', 'PT01'], output_root=self.output)
        output = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(output['status'], 'packaged', output)
        with ZipFile(output['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.MAIN.png', 'B000000001.PT01.png'])
            self.assertEqual(archive.read('B000000001.MAIN.png'), before['Red-1.png'])

        # An unrecognizable suffix still uses valid history until the user changes it.
        suffix = prep.prepare('suffix', root=self.root, suffix='-custom', session_id=sid)
        self.assertEqual(prep.start(suffix['preview_id'], background=False)['status'], 'renamed')
        self.assertEqual([row['color'] for row in self.sessions.open_root(self.root)['files']], ['Red', 'Red'])
        assign(self.sessions.load(sid), 'Blue')
        self.assertEqual([row['color'] for row in self.sessions.open_root(self.root)['files']], ['Blue', 'Blue'])
        assign(self.sessions.load(sid), None)
        rebuilt = self.sessions.open_root(self.root)
        self.assertEqual([(row['color'], row['position']) for row in rebuilt['files']], [(None, None), (None, None)])

    def test_conflicting_saved_color_hints_cannot_turn_into_an_archive_extra(self):
        state = self.draft(['Red', 'Blue'], ['Blue.jpg', 'decorated.jpg'])
        extra = next(row for row in state['files'] if not row['color'])
        hints = [{'destination': extra['source_path'], 'sha256': extra['sha256'], 'color': label}
                 for label in ('Red', 'Blue')]
        self.sessions.remember_colors(hints, 'synthetic-provenance')
        reopened = self.sessions.open_root(self.root)
        pending = next(row for row in reopened['files'] if not row['color'])
        self.assertEqual(pending['color_candidates'], ['Red', 'Blue'])
        with self.assertRaisesRegex(InputError, '确认图片颜色：decorated.jpg'):
            self.pipeline.prepare(reopened['session_id'], 'organize')
        self.assertTrue((self.root / 'decorated.jpg').is_file())

    def test_cross_root_suffix_rollback_keeps_other_process_color_hints(self):
        first = self.draft(['Red', 'Blue'], ['Red.png'])
        second_root = self.base / 'ME1 other'
        second_root.mkdir()
        original = self.root / 'Red.png'
        copyfile(original, second_root / original.name)
        second = self.sessions.open_root(second_root)
        second['files'][0]['color'] = 'Blue'
        self.sessions.update(second['session_id'], {'revision': second['revision'], 'layout': second['files']})
        destination_name, digest = 'Red-custom.png', sha256(original)
        key = self.sessions.hint_key(destination_name, digest)
        old_hint = {'colors': ['Black'], 'batches': ['legacy'], 'products': ['ME1']}
        durable_json(self.sessions.hints_file, {key: old_hint})
        prep = Preparation(self.sessions, self.pipeline)
        first_plan = prep.prepare('suffix', root=self.root, session_id=first['session_id'], suffix='-custom')
        second_plan = prep.prepare('suffix', root=second_root, session_id=second['session_id'], suffix='-custom')
        remember = self.sessions.remember_colors

        def fail_after_other_process_commits(rows, task_id):
            remember(rows, task_id)
            result = self.command('suffix-run', '--preview-id', second_plan['preview_id'])
            self.assertEqual(result['status'], 'renamed')
            raise OSError('synthetic failure after concurrent successful suffix')

        with patch.object(self.sessions, 'remember_colors', side_effect=fail_after_other_process_commits):
            result = prep.start(first_plan['preview_id'], background=False)
        self.assertEqual(result['status'], 'prepare-failed')
        self.assertIn('synthetic failure after concurrent successful suffix', result['error'])
        self.assertTrue(original.is_file())
        self.assertTrue((second_root / destination_name).is_file())
        hint = self.sessions.color_hint(destination_name, digest)
        self.assertEqual(hint['products'], ['ME1'])
        self.assertEqual(set(hint['color_candidates']), {'Black', 'Blue'})

    def test_suffix_keeps_unconfirmed_candidates_when_the_filename_no_longer_matches(self):
        state = self.draft(['Red', 'Red-1', 'Blue'], ['Red-1.png', 'Blue.png'])
        prep = Preparation(self.sessions, self.pipeline)
        plan = prep.prepare('suffix', root=self.root, session_id=state['session_id'], suffix='-custom')
        self.assertEqual(prep.start(plan['preview_id'], background=False)['status'], 'renamed')
        state = self.sessions.open_root(self.root)
        pending = next(row for row in state['files'] if not row['color'])
        self.assertEqual(Path(pending['source_path']).name, 'Red-1-custom.png')
        self.assertEqual(set(pending['color_candidates']), {'Red', 'Red-1'})
        with self.assertRaisesRegex(InputError, '确认图片颜色：Red-1-custom.png'):
            self.pipeline.prepare(state['session_id'], 'organize')

    def test_legacy_approved_scope_runs_exactly_and_undo_keeps_draft_scope(self):
        state = self.draft(['Red', 'Blue'], ['Red.jpg', 'Blue.jpg'])
        sid = state['session_id']
        draft_scope, batch_scope = colors('Red'), colors('Blue')
        state = self.change_scope(state, draft_scope)
        original_red = (self.root / 'Red.jpg').read_bytes()
        plan = self.command('preview', '--session', sid, '--color', 'Blue', '--output-root', self.output)
        self.assertEqual(plan['before']['scope'], draft_scope)
        self.assertEqual(plan['scope'], batch_scope)
        # An earlier release stored the batch scope in both fields.
        plan['before']['scope'] = batch_scope
        durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
        result = self.command('run', '--preview-id', plan['preview_id'])
        self.assertEqual(result['status'], 'packaged')
        self.assertEqual(result['scope'], batch_scope)
        with ZipFile(result['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000002.MAIN.jpg'])
        self.assertEqual((self.root / 'Red.jpg').read_bytes(), original_red)
        job = self.pipeline.task_path(result['task_id'])
        self.assertEqual(load_json(job / 'plan-v3.json')['before']['scope'], draft_scope)
        for name in ('input-order-v3.json', 'order-after-organize-v3.json'):
            with self.subTest(manifest=name):
                manifest = load_json(job / name)
                self.assertEqual(manifest['scope'], batch_scope)
                self.assertEqual([group['label'] for group in manifest['groups']], ['Blue'])
        updated = self.sessions.load(sid)
        self.assertEqual(updated['scope'], draft_scope)
        self.change_scope(updated, ALL)
        undone = self.command('undo', '--task', result['task_id'])
        self.assertEqual(undone['scope'], ALL)
        self.assertEqual(self.pipeline.task(result['task_id'])['naming_undo_status'], 'undone')
        self.assertEqual(self.sessions.load(sid)['scope'], ALL)
        self.assertTrue((self.root / 'Blue.jpg').is_file())

    def test_failed_naming_rolls_back_under_the_draft_scope(self):
        state = self.draft(['Red', 'Blue'], ['Red.jpg', 'Blue.jpg'])
        state = self.change_scope(state, colors('Red'))
        sid = state['session_id']
        plan = self.pipeline.prepare(sid, 'organize', scope=colors('Blue'))

        def fail_after_first_move(record, path, destination, **kwargs):
            if destination == 'new':
                kwargs['fault_after'] = 1
            return transition(record, path, destination, **kwargs)

        with patch('pipeline_v3.transition', side_effect=fail_after_first_move):
            result = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual((result['status'], result['recovery_status']), ('organize-failed', 'rolled-back'))
        self.assertEqual(self.sessions.load(sid)['scope'], colors('Red'))
        self.assertEqual({path.name for path in self.root.glob('*.jpg')}, {'Blue.jpg', 'Red.jpg'})

    def test_confirmed_order_scope_is_applied_to_one_run(self):
        state = self.draft(['Red', 'Blue'], ['Red.jpg', 'Blue.jpg'])
        state = self.change_scope(state, colors('Red'))
        sid = state['session_id']
        order = self.sessions.export({**state, 'scope': colors('Blue')}, confirmed=True)
        path = self.base / 'confirmed.json'
        durable_json(path, {**order, 'action': 'organize'})
        result = self.command('run', '--order', path)
        self.assertEqual(result['status'], 'organized')
        self.assertEqual(result['scope'], colors('Blue'))
        self.assertEqual(self.sessions.load(sid)['scope'], colors('Red'))
        self.assertTrue((self.root / 'Blue-1.jpg').is_file())
        self.assertTrue((self.root / 'Red.jpg').is_file())


if __name__ == '__main__':
    unittest.main()
