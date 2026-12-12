"""Recovery of legacy CLI packages from frozen, previously published reports."""
import json
import os
from pathlib import Path
import shutil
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

from image_zip import load_json, sha256, write_archives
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

    def test_preflight_rejects_a_byte_identical_replacement_of_a_bound_photo(self):
        for version in (1, 2):
            photo, manifest, mapping = self.inputs(version)
            flags = ('--root', photo.parent, '--order', manifest, '--mapping', mapping)
            order = load_json(manifest)
            info = photo.stat()
            order['files'][0]['file_id'] = [info.st_dev, info.st_ino]
            durable_json(manifest, order)
            self.run_command('image_zip.py', 'check', *flags, '--workspace', self.workspace)
            held = photo.rename(self.base / f'held-{version}.png')
            photo.write_bytes(held.read_bytes())
            self.assertNotEqual(held.stat().st_ino, photo.stat().st_ino)
            for program, command in (('image_zip.py', 'check'), ('workflow_v34.py', 'package')):
                refused = self.run_command(program, command, *flags, '--workspace', self.workspace, expect=2)
                self.assertIn('身份已变化', refused['error'])
            self.assertFalse(list((self.workspace / 'tasks').glob('*/task.json')))
            order['files'][0].pop('file_id')
            durable_json(manifest, order)
            self.run_command('image_zip.py', 'check', *flags, '--workspace', self.workspace)

    def test_standalone_legacy_delivery_artifacts_are_ignored_inside_a_checkout(self):
        photo, order, mapping = self.inputs(2)
        checkout = self.base / 'checkout'
        checkout.mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / '.gitignore', checkout / '.gitignore')
        git_env = dict(os.environ)
        subprocess.run(['git', 'init', '-q', str(checkout)], check=True, env=git_env)
        output = checkout / 'delivery'
        output.mkdir()
        (output / 'image-zip-notes.md').write_text('ordinary notes', encoding='utf8')
        result = self.run_command('image_zip.py', 'build', '--workspace', self.workspace, '--root', photo.parent,
                                  '--order', order, '--mapping', mapping, '--output', output)
        job = Path(result['output'])
        self.assertTrue(job.is_relative_to(output))
        self.assertTrue({'order.json', 'mapping.json', 'plan.json'} <= {entry.name for entry in job.iterdir()})
        visible = subprocess.check_output(
            ['git', '-C', str(checkout), '-c', 'core.excludesFile=' + os.devnull, 'ls-files',
             '--others', '--exclude-standard', '--', 'delivery'],
            env=git_env, text=True, encoding='utf8')
        self.assertEqual(visible.splitlines(), ['delivery/image-zip-notes.md'])

    def test_legacy_package_records_the_selected_temporary_workbook_sheet(self):
        from image_zip import recover_legacy_package

        workbook = self.base / 'mapping.xlsx'
        book = Workbook()
        for sheet, asin in ((book.active, 'SYNTH00001'), (book.create_sheet('Chosen'), 'SYNTH00002')):
            sheet.append(('SKU', 'ASIN'))
            sheet.append(('ME42-Red-S', asin))
        book.save(workbook)
        book.close()
        for version in (1, 2):
            photo, order, fallback = self.inputs(version)
            cmd = ('package', '--workspace', self.workspace, '--root', photo.parent, '--order', order)
            for flags in (('--mapping', fallback, '--sheet', 'Chosen'), ('--sheet', 'Chosen'),
                          ('--mapping', workbook, '--sheet', 'Missing'), ('--mapping', workbook, '--sku-column', '0')):
                self.run_command('workflow_v34.py', *cmd, *flags, expect=2)
            task = self.run_command('workflow_v34.py', *cmd, '--mapping', workbook, '--sheet', 'Chosen')
            folder = Path(task['zip_output'])
            self.assertEqual(task['mapping_sheet'], 'Chosen')
            self.assertEqual(task['package_confirmation']['mapping_sheet'], 'Chosen')
            with ZipFile(folder / task['packages'][0]['name']) as archive:
                self.assertEqual(archive.namelist(), ['SYNTH00002.MAIN.png'])
                self.assertEqual(archive.read(archive.namelist()[0]), photo.read_bytes())
            self.assertIsNotNone(recover_legacy_package(Path(task['output']), task))
            self.assertIsNone(recover_legacy_package(Path(task['output']), dict(task, mapping_sheet='Other')))

    def test_legacy_bare_inventory_is_verified_and_never_selected_as_a_photo(self):
        from session_v34 import Sessions

        report = self.base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tSYNTH00001\n', encoding='utf8')
        self.run_command('workflow.py', 'catalog', '--workspace', self.workspace, '--source', report)
        for version in (1, 2):
            with self.subTest(version=version):
                photo, manifest, mapping = self.inputs(version)
                root = photo.parent
                extras = [root / 'jpg', root / '.PNG']
                order = json.loads(manifest.read_bytes())
                order['tool_version'] = f'{version}.0.0'
                for extra in extras:
                    extra.write_bytes(b'old non-photo')
                    stat = extra.stat()
                    order['files'].append({'path': extra.name, 'size': stat.st_size, 'sha256': sha256(extra),
                                           'file_id': [stat.st_dev, stat.st_ino]})
                retained = order['groups'][0]['excluded'] if version == 1 else order['untouched']
                retained.extend(f.name for f in extras)
                if version == 2:
                    order.update(operation='order-and-rename', renames=[{'source': photo.name, 'target': 'Red-1.png'}])
                    order['groups'][0]['slots'] = {photo.name: 'MAIN'}
                durable_json(manifest, order)
                common = ('--workspace', self.workspace, '--root', root, '--order', manifest)
                cmd = ('package', *common, '--mapping', mapping)
                task = self.run_command('workflow_v34.py', *cmd)
                with ZipFile(Path(task['zip_output']) / task['packages'][0]['name']) as archive:
                    self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
                sessions = Sessions(self.workspace)
                state = sessions.open_root(root)
                imported = sessions.import_order(state['session_id'], order, save=False)
                self.assertEqual([Path(f['source_path']).name for f in imported['files']], [photo.name])
                draft = json.loads(json.dumps(order))
                draft['kind'] = 'draft'
                for row in draft['files']:
                    row.pop('file_id', None)  # Old browser exports only include relative path, size and digest.
                if version == 1:
                    draft['unassigned'] = [extras[0].name]
                    draft['groups'][0]['excluded'].remove(extras[0].name)
                    draft['membership'] = {photo.name: 'red', extras[0].name: None, extras[1].name: 'red'}
                self.assertEqual(len(sessions.import_order(state['session_id'], draft, save=False)['files']), 1)
                for edit in ('selected', 'foreign', 'new-format', 'new-member', 'changed', 'identity'):
                    edited = json.loads(json.dumps(order))
                    extra = extras[0]
                    if edit == 'selected':
                        edited['groups'][0]['order'].append(extra.name)
                    elif edit == 'foreign':
                        outside = root.parent / 'jpg'
                        outside.write_bytes(extra.read_bytes())
                        edited['files'][1]['path'] = '../jpg'
                        target = edited['groups'][0]['excluded'] if version == 1 else edited['untouched']
                        target[0] = '../jpg'
                    elif edit == 'new-format':
                        edited['inventory_policy'] = 'photo-suffix'
                    elif edit == 'new-member':
                        (root / 'BMP').write_bytes(b'not previously present')
                    elif edit == 'changed':
                        extra.write_bytes(b'bad non-photo')
                    else:
                        edited['files'][1]['file_id'][1] += 1
                    durable_json(manifest, edited)
                    self.run_command('workflow_v34.py', *cmd, expect=2)
                    with self.assertRaises(ValueError):
                        sessions.import_order(state['session_id'], edited, save=False)
                    if version == 2:
                        self.run_command('workflow_v34.py', 'rename', *common, expect=2)
                        self.assertTrue(photo.exists())
                    if edit == 'new-member':
                        (root / 'BMP').unlink()
                    elif edit == 'changed':
                        extra.write_bytes(b'old non-photo')
                durable_json(manifest, order)
                if version == 2:
                    advanced = dict(order, operation='rename-only')
                    durable_json(manifest, advanced)
                    self.run_command('workflow_v34.py', 'check', *common)
                    advanced['renames'] = [{'source': extras[0].name, 'target': 'changed'}]
                    durable_json(manifest, advanced)
                    self.run_command('workflow_v34.py', 'rename', *common, expect=2)
                    durable_json(manifest, order)
                    self.run_command('workflow_v34.py', 'rename', *common)
                    self.assertTrue((root / 'Red-1.png').is_file())
                self.assertTrue(all(f.read_bytes() == b'old non-photo' for f in extras))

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

    def activate_product_report(self):
        report = self.base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tSYNTH00001\nME43-Red-S\tSYNTH00002\n', encoding='utf8')
        preview = self.run_command('workflow_v34.py', 'report-preview', '--workspace', self.workspace, '--source', report)
        return self.run_command('workflow_v34.py', 'report-apply', '--workspace', self.workspace,
                                '--preview-id', preview['preview_id'])['version']

    def test_rename_handoff_keeps_only_journal_identities_after_rename_and_undo(self):
        photo, path, mapping = self.inputs(2)
        retained = photo.parent / 'unselected.png'
        retained.write_bytes(photo.read_bytes())
        order = load_json(path)
        order['files'].append({'path': retained.name, 'sha256': sha256(retained), 'size': retained.stat().st_size})
        order['groups'][0]['slots'] = {photo.name: 'PT08'}
        order.update(untouched=[retained.name], operation='order-and-rename',
                     renames=[{'source': photo.name, 'target': 'Red-9.png', 'color': 'Red', 'slot': 'PT08'}])
        durable_json(path, order)
        stat = photo.stat()
        saved_id = [stat.st_dev, stat.st_ino]
        task = self.run_command('workflow_v34.py', 'rename', '--workspace', self.workspace, '--root', photo.parent, '--order', path)
        handoff = Path(task['order'])
        journal = Path(task['rename_record'])
        def check_handoff(manifest):
            rows = load_json(manifest)['files']
            self.assertEqual(rows[0]['file_id'], saved_id)
            self.assertNotIn('file_id', rows[1])
        check_handoff(handoff)
        # A real pre-upgrade handoff can be updated from this same verified journal.
        older = load_json(handoff)
        older['files'][0].pop('file_id')
        durable_json(handoff, older)
        self.run_command('workflow_v34.py', 'status', '--workspace', self.workspace)
        check_handoff(handoff)
        renamed = photo.with_name('Red-9.png')
        held = renamed.rename(self.base / 'held.png')
        renamed.write_bytes(held.read_bytes())
        options = ('--workspace', self.workspace, '--root', photo.parent, '--order', handoff, '--mapping', mapping)
        self.assertIn('身份已变化', self.run_command('workflow_v34.py', 'package', *options, expect=2)['error'])
        from session_v34 import Sessions
        sessions = Sessions(self.workspace)
        draft = sessions.open_root(photo.parent)
        with self.assertRaisesRegex(ValueError, '身份已变化'):
            sessions.restore_order(draft['session_id'], load_json(handoff), draft['revision'])
        renamed.rename(self.base / 'other.png')
        held.rename(renamed)
        packed = self.run_command('workflow_v34.py', 'package', *options)
        with ZipFile(Path(packed['zip_output']) / packed['packages'][0]['name']) as archive:
            self.assertEqual(archive.read('SYNTH00001.PT08.png'), renamed.read_bytes())
        undo = ('undo', '--workspace', self.workspace, '--record', journal)
        self.run_command('workflow_v34.py', *undo)
        restored = journal.with_name('order-restored.json')
        check_handoff(restored)
        old = load_json(restored)
        old['files'][0].pop('file_id')
        durable_json(restored, old)
        self.run_command('workflow_v34.py', *undo)
        check_handoff(restored)
        self.assertEqual(photo.stat().st_ino, saved_id[1])

    def test_standalone_package_uses_the_default_workspace_product_confirmation(self):
        from drops_v34 import Drops
        from session_v34 import Sessions

        stand_alone = self.base / 'isolated checkout' / 'app' / 'scripts'
        shutil.copytree(SCRIPTS, stand_alone, ignore=shutil.ignore_patterns('__pycache__'))
        self.workspace = stand_alone.parents[1] / '.local' / 'workspace'
        self.activate_product_report()
        primary, order, mapping = self.inputs(2)
        args = ('--root', primary.parent, '--order', order, '--mapping', mapping)
        output = self.base / 'output'
        entry = stand_alone / 'image_zip.py'
        original = self.run_command(entry, 'build', *args, '--output', output)
        previous = Path(original['output']) / original['packages'][0]['name']
        receipt = previous.read_bytes()
        drops = Drops(Sessions(self.workspace))
        state = drops.apply(drops.preview([str(primary)])['preview_id'])['session']
        self.run_command('workflow_v34.py', 'confirm-product', '--workspace', self.workspace,
                         '--session', state['session_id'], '--sku', 'ME43')
        for route in (('check',), ('build', '--output', output)):
            failure = self.run_command(entry, *route, *args, expect=2)
            self.assertIn('入包图片已确认属于其他款号（ME43）', failure['error'])
        self.assertEqual(list(output.rglob('*.zip')), [previous])
        self.assertEqual(previous.read_bytes(), receipt)

    def test_missing_v2_slots_can_only_fall_back_to_a_consistent_sequence(self):
        from session_v34 import Sessions

        photo, manifest, mapping = self.inputs(2)
        order = load_json(manifest)
        order.update(operation='order-and-rename', renames=[{
            'source': photo.name, 'target': 'Red-9.png', 'color': 'Red', 'slot': 'PT08'}])
        source = ('--workspace', self.workspace, '--root', photo.parent, '--order', manifest, '--mapping', mapping)
        explicit = self.base / 'slots.json'
        durable_json(explicit, {'Red': {photo.name: 'PT08'}})
        self.activate_product_report()
        sessions = Sessions(self.workspace)
        state = sessions.open_root(photo.parent)
        for evidence in ('rename-slot', 'target', 'ui'):
            with self.subTest(evidence=evidence):
                if evidence == 'target':
                    order['renames'][0].pop('slot')
                elif evidence == 'ui':
                    order.update(operation='pack-only', renames=[], ui={'marks': [
                        [photo.name, {'color': 'Red', 'position': 9, 'method': 'fixed'}]]})
                durable_json(manifest, order)
                refused = self.run_command('workflow_v34.py', 'package', *source, expect=2)
                self.assertIn('--slots', refused['error'])
                with self.assertRaisesRegex(ValueError, '顺排'):
                    sessions.restore_order(state['session_id'], order, state['revision'])
                packed = self.run_command('workflow_v34.py', 'package', *source, '--slots', explicit)
                with ZipFile(Path(packed['zip_output']) / packed['packages'][0]['name']) as archive:
                    self.assertEqual(archive.namelist(), ['SYNTH00001.PT08.png'])
        order['ui']['marks'][0][1]['position'] = 1
        durable_json(manifest, order)
        packed = self.run_command('workflow_v34.py', 'package', *source)
        with ZipFile(Path(packed['zip_output']) / packed['packages'][0]['name']) as archive:
            self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])

    def test_v2_confirmed_membership_must_agree_across_restore_rename_and_package(self):
        from copy import deepcopy
        import image_zip
        import rename_files
        from session_v34 import Sessions

        first, manifest, mapping = self.inputs(2)
        order = load_json(manifest)
        group = order['groups'][0]
        second, loose = first.with_name('two.png'), first.with_name('loose.png')
        for path in (second, loose):
            path.write_bytes(first.read_bytes())
            order['files'].append({'path': path.name, 'size': path.stat().st_size, 'sha256': sha256(path)})
        group['order'].append(second.name)
        group['slots'] = {first.name: 'MAIN', second.name: 'PT01'}
        order.update(operation='order-and-rename', untouched=[loose.name],
                     renames=[{'source': p.name, 'target': f'Red-{i}.png'} for i, p in enumerate((first, second), 1)],
                     ui={'marks': [[p.name, {'color': 'Red', 'position': i}] for i, p in enumerate((first, second), 1)]})
        self.activate_product_report()
        sessions = Sessions(self.workspace)
        sid = sessions.open_root(first.parent)['session_id']
        state = sessions.load(sid)
        draft = sessions.file(sid)
        before = draft.read_bytes()
        external = {'Red': {first.name: 'PT02', second.name: 'PT03'}}

        def drop_mark(data):
            data['groups'][0]['order'].remove(second.name)
            del data['groups'][0]['slots'][second.name]
            data['untouched'].append(second.name)

        def duplicate_slot(data):
            data['groups'][0]['slots'][second.name] = 'MAIN'
            data['renames'][1]['target'] = 'Red-1.png'
            data['ui']['marks'][1][1]['position'] = 1

        def duplicate_group(data):
            data['groups'].append(dict(data['groups'][0], id='other', order=[], excluded=[loose.name], slots={}))
            data['untouched'] = []

        changes = {
            'dropped confirmed photo': drop_mark,
            'missing rename': lambda data: data['renames'].pop(),
            'duplicate rename': lambda data: data['renames'].append(data['renames'][0]),
            'missing UI mark': lambda data: data['ui']['marks'].pop(),
            'extra UI mark': lambda data: data['ui']['marks'].append([loose.name, {'color': 'Red', 'position': 3}]),
            'unclassified photo': lambda data: data['untouched'].clear(),
            'selected and untouched': lambda data: data['untouched'].append(first.name),
            'selected and excluded': lambda data: data['groups'][0]['excluded'].append(second.name),
            'slot for unselected photo': lambda data: data['groups'][0]['slots'].update({loose.name: 'PT08'}),
            'duplicate color group': duplicate_group,
            'duplicate slot': duplicate_slot,
        }
        for label, change in changes.items():
            bad = deepcopy(order)
            change(bad)
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    sessions.restore_order(sid, bad, state['revision'])
                with self.assertRaises(ValueError):
                    image_zip.make_plan(first.parent, bad, load_json(mapping))
                with self.assertRaises(ValueError):
                    rename_files.check_plan(first.parent, bad)
                if change is not duplicate_slot:
                    with self.assertRaises(ValueError):
                        image_zip.make_plan(first.parent, bad, load_json(mapping), slots=external)
                self.assertEqual(draft.read_bytes(), before)
        del order['ui']
        restored = sessions.restore_order(sid, order, state['revision'])
        rows = {Path(row['source_path']).name: row['position'] for row in restored['files']}
        self.assertEqual(rows, {first.name: 1, second.name: 2, loose.name: None})
        override = image_zip.make_plan(first.parent, order, load_json(mapping), slots=external)
        self.assertEqual({row['slot'] for row in override['entries']}, {'PT02', 'PT03'})

    def test_explicit_v2_slots_must_match_marks_and_renames_before_legacy_packaging(self):
        from copy import deepcopy
        from session_v34 import Sessions

        red, manifest, mapping = self.inputs(2)
        order = load_json(manifest)
        blue = red.with_name('Blue.png')
        Image.new('RGB', (3, 2), 'blue').save(blue)
        order['files'].append({'path': blue.name, 'size': blue.stat().st_size, 'sha256': sha256(blue)})
        order['groups'][0]['slots'] = {red.name: 'PT01'}
        order['groups'].append({**order['groups'][0], 'id': 'blue', 'label': 'Blue', 'order': [blue.name]})
        del order['groups'][1]['slots']
        order.update(operation='order-and-rename', renames=[
            {'source': red.name, 'target': 'Red-2.png', 'slot': 'PT01', 'color': 'Red'},
            {'source': blue.name, 'target': 'Blue-1.png', 'slot': 'MAIN', 'color': 'Blue'}],
            ui={'marks': [[red.name, {'color': 'Red', 'position': 2}], [blue.name, {'color': 'Blue', 'position': 1}]]})
        sessions = Sessions(self.workspace)
        state = sessions.open_root(red.parent)
        self.activate_product_report()
        durable_json(mapping, {'Red': ['SYNTH00001'], 'Blue': ['SYNTH00003']})
        flags = ('--workspace', self.workspace, '--root', red.parent, '--order', manifest, '--mapping', mapping)
        override = self.base / 'override.json'
        durable_json(override, {'Red': {red.name: 'MAIN'}, 'Blue': {blue.name: 'PT03'}})
        for field, value in (('slot', 'MAIN'), ('target', 'Red-1.png'), ('color', 'Blue'), ('ui', 1)):
            with self.subTest(field=field):
                wrong = deepcopy(order)
                if field == 'ui':
                    wrong['ui']['marks'][0][1]['position'] = value
                else:
                    wrong['renames'][0][field] = value
                durable_json(manifest, wrong)
                self.assertIn('--slots', self.run_command('workflow_v34.py', 'package', *flags, expect=2)['error'])
                with self.assertRaisesRegex(ValueError, '槽位'):
                    sessions.restore_order(state['session_id'], wrong, state['revision'])
        for options, names in ((('--slots', override), {'SYNTH00001.MAIN.png', 'SYNTH00003.PT03.png'}),
                               ((), {'SYNTH00001.PT01.png', 'SYNTH00003.MAIN.png'})):
            if not options:
                durable_json(manifest, order)
            packed = self.run_command('workflow_v34.py', 'package', *flags, *options)
            with ZipFile(Path(packed['zip_output']) / packed['packages'][0]['name']) as archive:
                self.assertEqual(set(archive.namelist()), names)

    def test_compound_color_after_underscore_cannot_disappear_from_slot_output(self):
        report = self.base / 'products.tsv'
        report.write_text('seller-sku\tasin1\nME25-Dark-Blue-S\tSYNTH00001\n', encoding='utf8')

        def cli(*args, expect=0):
            return self.run_command('workflow_v34.py', *args, '--workspace', self.workspace, expect=expect)

        report_id = cli('report-preview', '--source', report)['preview_id']
        cli('report-apply', '--preview-id', report_id)
        root = self.base / 'ME25'
        root.mkdir()
        Image.new('RGB', (7, 5), 'navy').save(root / 'Dark-Blue-1.png')
        sid = cli('open', '--root', root)['session_id']
        book = Workbook()
        self.addCleanup(book.close)
        mapping = self.base / 'ambiguous.xlsx'
        for row in (('SKU', 'ASIN'), ('ME25-Dark-Blue-S', 'SYNTH00001'), ('ME25_Dark-Blue-M', 'SYNTH00002')):
            book.active.append(row)
        book.save(mapping)
        args = ('--session', sid, '--mapping', mapping, '--sku', 'ME25', '--output-root', self.base)
        for route in ('preview', 'slot-preview'):
            self.assertIn('ME25_Dark-Blue-M', cli(route, *args, expect=2)['error'])
        self.assertFalse(list(self.base.rglob('*.zip')))
        book.active['A3'] = 'ME25-Dark-Blue-M'
        book.save(mapping)
        task = cli('slot-run', *args)
        with ZipFile(task['zip_files'][0]) as archive:
            self.assertEqual(set(archive.namelist()), {'SYNTH00001.MAIN.png', 'SYNTH00002.MAIN.png'})

    def test_offline_normal_rename_decodes_selected_photos_and_preserves_advanced_rename(self):
        photo, manifest, _ = self.inputs(2)
        other = photo.parent / 'other.png'
        other.write_bytes(b'not an image')
        order = load_json(manifest)
        order['operation'] = 'order-and-rename'
        order['files'].append({'path': other.name, 'size': other.stat().st_size, 'sha256': sha256(other)})
        group = order['groups'][0]
        for chosen, extra in ((other, photo), (photo, other)):
            group.update(order=[chosen.name], slots={chosen.name: 'PT08'})
            order.update(untouched=[extra.name], renames=[{'source': chosen.name, 'target': 'Red-9.png'}])
            durable_json(manifest, order)
            for command in ('check', 'rename'):
                result = self.run_command('workflow_v34.py', command, '--root', photo.parent, '--order', manifest,
                                          '--workspace', self.workspace, expect=2 if chosen == other else 0)
                if chosen == other:
                    self.assertIn(other.name, result['error'])
                    self.assertFalse((photo.parent / 'Red-9.png').exists())
        self.assertTrue((photo.parent / 'Red-9.png').is_file())
        self.assertEqual(other.read_bytes(), b'not an image')
        self.run_command('workflow_v34.py', 'undo', '--record', result['rename_record'], '--workspace', self.workspace)
        order.update(operation='rename-only', renames=[{'source': other.name, 'target': 'renamed.png'}])
        durable_json(manifest, order)
        self.run_command('workflow_v34.py', 'rename', '--root', photo.parent, '--order', manifest, '--workspace', self.workspace)
        self.assertEqual((photo.parent / 'renamed.png').read_bytes(), b'not an image')

    def test_legacy_package_checks_only_published_photos_against_saved_product_evidence(self):
        from drops_v34 import Drops
        from session_v34 import Sessions

        revision = self.activate_product_report()
        drops = Drops(Sessions(self.workspace))
        for version, entry in ((1, 'workflow.py'), (2, 'workflow_v34.py')):
            with self.subTest(version=version):
                primary, order_path, mapping_path = self.inputs(version)
                root = primary.parent
                foreign = (root / 'images' if version == 1 else root) / 'Red-2.png'
                foreign.parent.mkdir(exist_ok=True)
                Image.new('RGB', (9, 6), 'blue').save(foreign)
                relative = foreign.relative_to(root).as_posix()
                order = load_json(order_path)
                order['catalog_version'] = revision
                order['files'].append({'path': relative, 'size': foreign.stat().st_size, 'sha256': sha256(foreign)})
                group = order['groups'][0]
                group['order'].append(relative)
                durable_json(order_path, order)

                args = ('package', '--workspace', self.workspace, '--root', root, '--order', order_path)
                earlier = self.run_command(entry, *args)
                previous = Path(earlier['zip_output']) / earlier['packages'][0]['name']
                receipt = sha256(previous), previous.stat().st_ino, previous.stat().st_mtime_ns
                selected = drops.apply(drops.preview([str(foreign)])['preview_id'])['session']
                self.run_command('workflow_v34.py', 'confirm-product', '--workspace', self.workspace,
                                 '--session', selected['session_id'], '--sku', 'ME43')
                workbook = Workbook()
                workbook.active.append(['SKU', 'asin1'])
                workbook.active.append(['ME42-Red-S', 'SYNTH00001'])
                excel = mapping_path.with_suffix('.xlsx')
                workbook.save(excel)
                for mapping in ((), ('--mapping', mapping_path), ('--mapping', excel)):
                    failed = self.run_command(entry, *args, *mapping, expect=2)
                    self.assertIn('入包图片已确认属于其他款号（ME43）', failed['error'])
                    self.assertIn('当前图序草稿', failed['error'])
                self.assertEqual(self.status(earlier['task_id'], 'workflow_v34.py')['zip_output'], str(previous.parent))
                self.assertEqual((sha256(previous), previous.stat().st_ino, previous.stat().st_mtime_ns), receipt)

                group['order'].remove(relative)
                if version == 1:
                    group['excluded'].append(relative)
                else:
                    order['untouched'].append(relative)
                durable_json(order_path, order)
                clean = self.run_command(entry, *args, '--mapping', mapping_path)
                with ZipFile(Path(clean['zip_output']) / clean['packages'][0]['name']) as archive:
                    self.assertEqual(archive.namelist(), ['SYNTH00001.MAIN.png'])
                    self.assertEqual(archive.read('SYNTH00001.MAIN.png'), primary.read_bytes())
                self.assertEqual(sha256(foreign), order['files'][-1]['sha256'])
                if version == 2:
                    order.pop('product')
                    order.pop('catalog_version')
                    durable_json(order_path, order)
                    unbound = self.run_command(entry, *args, '--mapping', mapping_path)
                    self.assertEqual(unbound['status'], 'packaged')

    def test_legacy_package_rechecks_external_source_confirmation_before_publishing(self):
        from drops_v34 import Drops
        from session_v34 import Sessions

        self.activate_product_report()
        primary, order_path, mapping = self.inputs(2)
        source = self.base / 'ME42 source' / 'Red-2.png'
        source.parent.mkdir()
        Image.new('RGB', (9, 6), 'blue').save(source)
        sessions = Sessions(self.workspace)
        source_state = sessions.open_root(source.parent)
        target = sessions.open_root(primary.parent)
        drops = Drops(sessions)
        uploaded = drops.apply(drops.preview([str(source)], target['session_id'])['preview_id'])['session']
        copied = next(Path(row['source_path']) for row in uploaded['files'] if row.get('drop_origin'))
        order = load_json(order_path)
        relative = copied.relative_to(primary.parent).as_posix()
        order['files'].append({'path': relative, 'size': copied.stat().st_size, 'sha256': sha256(copied)})
        order['groups'][0]['order'].append(relative)
        durable_json(order_path, order)
        script = '''
import subprocess
import sys
from pathlib import Path
scripts, workspace, source_session, *args = sys.argv[1:]
sys.path.insert(0, scripts)
import image_zip
from workflow import main
write_archives = image_zip.write_archives

def confirm_during_build(*args, **kwargs):
    packages = write_archives(*args, **kwargs)
    subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(scripts) / 'workflow_v34.py'),
                    'confirm-product', '--workspace', workspace, '--session', source_session,
                    '--sku', 'ME43'], check=True, capture_output=True)
    return packages

image_zip.write_archives = confirm_during_build
raise SystemExit(main(args))
'''
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script, str(SCRIPTS), str(self.workspace),
                                source_state['session_id'], 'package', '--workspace', str(self.workspace),
                                '--root', str(primary.parent), '--order', str(order_path), '--mapping', str(mapping)],
                               capture_output=True, encoding='utf8', check=False, timeout=15)
        self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
        self.assertIn('入包图片已确认属于其他款号（ME43）', json.loads(child.stdout)['error'])
        report, = (self.workspace / 'tasks').glob('*/packages/*/report.json')
        self.assertEqual(load_json(report)['status'], 'failed')
        self.assertEqual(list(report.parent.glob('*.zip')), [])
        self.assertEqual(copied.read_bytes(), source.read_bytes())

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

    def test_legacy_package_failure_preserves_unrelated_partial_file(self):
        photo, order, mapping = self.inputs(version=2)
        script = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import image_zip
from workflow import main

write_archives = image_zip.write_archives
def write_and_change_input(entries, folder, *args, **kwargs):
    packages = write_archives(entries, folder, *args, **kwargs)
    (Path(folder) / 'unrelated.partial').write_bytes(b'outside this task')
    Path(sys.argv[2]).write_text('{"Red": ["SYNTH00002"]}', encoding='utf-8')
    return packages

image_zip.write_archives = write_and_change_input
raise SystemExit(main(sys.argv[3:]))
'''
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script, str(SCRIPTS), str(mapping),
                                'package', '--root', str(photo.parent), '--order', str(order),
                                '--mapping', str(mapping), '--workspace', str(self.workspace)],
                               capture_output=True, encoding='utf8', timeout=15)
        self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
        self.assertIn('打包输入文件发生变化', json.loads(child.stdout)['error'])
        report_path, = (self.workspace / 'tasks').glob('*/packages/*/report.json')
        self.assertEqual(load_json(report_path)['status'], 'failed')
        self.assertEqual((report_path.parent / 'unrelated.partial').read_bytes(), b'outside this task')
        self.assertEqual(list(report_path.parent.glob('*.zip')), [])
        self.assertTrue(photo.is_file())

    def test_failed_multi_zip_retains_only_changed_or_replaced_completed_archives(self):
        import image_zip

        photo, order_path, mapping_path = self.inputs(version=2)
        second = photo.parent / 'Red-2.png'
        Image.new('RGB', (6, 7), 'blue').save(second)
        order = load_json(order_path)
        order['files'].append({'path': second.name, 'size': second.stat().st_size, 'sha256': sha256(second)})
        order['groups'][0]['order'].append(second.name)
        mapping = load_json(mapping_path)
        for change in ('unchanged', 'edited', 'replaced', 'after-build'):
            with self.subTest(change=change):
                destination = self.base / ('packages-' + change)
                observed = {}
                original_open = image_zip.open_source
                original_write = image_zip.write_archives
                def alter_completed_part():
                    first, = destination.glob('*/images-001.zip')
                    if change in {'edited', 'after-build'}:
                        identity = first.stat().st_ino
                        with first.open('r+b') as stream:
                            stream.write(b'XX')  # Same file identity and size as the verified ZIP.
                        self.assertEqual(first.stat().st_ino, identity)
                    elif change == 'replaced':
                        held = first.rename(self.base / 'parked.zip')
                        first.write_bytes(held.read_bytes())  # Same bytes, different file identity.
                        self.assertNotEqual(first.stat().st_ino, held.stat().st_ino)
                    observed.update(path=first, identity=first.stat().st_ino, content=first.read_bytes())

                def fail_second(path, row):
                    if change != 'after-build' and row.get('slot') == 'PT01':
                        alter_completed_part()
                        raise OSError('second archive failed')
                    return original_open(path, row)

                def fail_after_return(*args, **kwargs):
                    result = original_write(*args, **kwargs)
                    if change == 'after-build':
                        alter_completed_part()
                        raise OSError('final publication failed')
                    return result

                with patch.object(image_zip, 'open_source', side_effect=fail_second), patch.object(
                        image_zip, 'write_archives', side_effect=fail_after_return):
                    with self.assertRaises((image_zip.InputError, OSError)) as caught:
                        image_zip.build(photo.parent, order, mapping, destination, max_files=1)
                first = observed['path']
                report = load_json(first.parent / 'report.json')
                self.assertEqual(report['status'], 'failed')
                self.assertFalse(list(first.parent.glob('*.partial')))
                self.assertFalse((first.parent / 'images-002.zip').exists())
                if change == 'unchanged':
                    self.assertIn('second archive failed', str(caught.exception))
                    self.assertFalse(first.exists())
                else:
                    self.assertIn(str(first), str(caught.exception))
                    self.assertIn(str(first), report['error'])
                    self.assertEqual((first.stat().st_ino, first.read_bytes()), (observed['identity'], observed['content']))

    def test_legacy_zip_exclusive_creation_preserves_a_late_occupant(self):
        photo, _, _ = self.inputs(version=2)
        output = self.base / 'zip output'
        output.mkdir()
        partial = output / 'images-001.zip.partial'
        exists = Path.exists

        def occupy_after_check(path):
            result = exists(path)
            if path == partial and not result:
                path.write_bytes(b'created by a different task')
            return result

        entry = {'source': photo.name, 'target': 'SYNTH00001.MAIN.png',
                 'size': photo.stat().st_size, 'sha256': sha256(photo)}
        with patch.object(Path, 'exists', occupy_after_check):
            with self.assertRaises(FileExistsError):
                write_archives([entry], output, lambda _: photo)
        self.assertEqual(partial.read_bytes(), b'created by a different task')
        self.assertEqual(list(output.glob('*.zip')), [])

    def test_standalone_excel_mapping_uses_the_confirmed_product(self):
        photo, order, _ = self.inputs(version=2)
        workbook = Workbook()
        workbook.active.append(['sku', 'asin'])
        workbook.active.append(['ME42-Red-M', 'SYNTH00001'])
        workbook.active.append(['ME43-Red-M', 'SYNTH00002'])
        mapping = self.base / 'mapping.xlsx'
        workbook.save(mapping)
        workbook.close()
        args = ('check', '--workspace', self.workspace, '--root', photo.parent, '--order', order, '--mapping', mapping)
        self.assertEqual(self.run_command('image_zip.py', *args)['entries'][0]['asin'], 'SYNTH00001')
        self.assertEqual(self.run_command('image_zip.py', *args, '--spu', 'ME42')['entries'][0]['asin'], 'SYNTH00001')
        error = self.run_command('image_zip.py', *args, '--spu', 'ME43', expect=2)
        self.assertIn('指定款号与确认清单不同', error['error'])


if __name__ == '__main__':
    unittest.main()
