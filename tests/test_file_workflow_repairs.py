"""Regression tests for source inventory, path lengths and copy color evidence."""

import errno
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[1] / 'app/scripts'
SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', DEFAULT_SCRIPTS)).resolve()
sys.path.insert(0, str(SCRIPTS))

import catalog_data
from drops_v34 import Drops
from image_zip import sha256
from pipeline_v34 import Pipeline
from preparation_v33 import Preparation
from session_v3 import archive_directory
from session_v34 import Sessions


class FileWorkflowRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='image-orderer-file-workflows-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.root / 'locks')))
        self.output = self.root / 'output'
        self.output.mkdir()
        self.sessions = Sessions(self.root / 'workspace')
        self.pipeline = Pipeline(self.sessions)
        self.drops = Drops(self.sessions)
        self.preparation = Preparation(self.sessions, self.pipeline)

    def image(self, folder, filename, color='red'):
        folder.mkdir(exist_ok=True, parents=True)
        file = folder / filename
        Image.new('RGB', (5, 4), color).save(file)
        return file

    def test_unreadable_descendant_cannot_yield_an_incomplete_preview_or_open(self):
        source = self.root / 'photos'
        blocked = source / 'nested material'
        visible = self.image(source, 'Red-1.png')
        hidden = self.image(blocked, 'Red-2.png', 'green')
        state = self.sessions.open_root(source)
        plan = self.preparation.prepare('suffix', root=source)
        scandir = os.scandir

        def inaccessible(path):
            if Path(path) == blocked:
                raise PermissionError(errno.EACCES, 'synthetic access denied', str(path))
            return scandir(path)

        with patch('source_scan.os.scandir', side_effect=inaccessible):
            for operation in (
                lambda: self.drops.preview([str(source)]),
                lambda: self.preparation.prepare('suffix', root=source),
                lambda: self.sessions.open_root(source),
                lambda: self.sessions.verify(state),
            ):
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(OSError, '无法完整读取图片目录') as raised:
                        operation()
                    self.assertIn(str(blocked), str(raised.exception))
            with self.assertRaisesRegex(OSError, '无法完整读取图片目录'):
                self.preparation.start(plan['preview_id'], background=False)
        self.assertTrue(visible.is_file() and hidden.is_file())

    def test_vanished_nonphoto_temporary_is_ignored_but_a_vanished_photo_is_reported(self):
        source = self.root / 'photos'
        image = self.image(source, 'Red-1.png')
        (source / 'notes.txt').write_text('still present', encoding='utf-8')
        temporary = source / '.__GLASSBOX_V3_synthetic_0.TMP.tmp'
        temporary.write_text('retired during scan', encoding='utf-8')
        missing = {temporary}
        inaccessible = []
        stat = Path.stat

        def vanished(path, **kwargs):
            if path in missing:
                inaccessible.append(path)
                raise FileNotFoundError(errno.ENOENT, 'synthetic file disappeared after directory listing', str(path))
            return stat(path, **kwargs)

        with patch.object(Path, 'stat', vanished):
            state = self.sessions.open_root(source)
            self.sessions.verify(state)
            self.assertEqual(self.drops.preview([str(source)])['added_count'], 1)
            self.assertEqual(inaccessible, [])
            preparation = self.preparation.prepare('suffix', root=source)
            self.assertEqual(preparation['skipped_non_images'], 1)
            self.assertIn(temporary, inaccessible)
            missing.add(image)
            for operation in (
                lambda: self.sessions.open_root(source),
                lambda: self.drops.preview([str(source)]),
                lambda: self.preparation.prepare('suffix', root=source),
            ):
                with self.assertRaisesRegex(OSError, '无法完整读取图片目录') as raised:
                    operation()
                self.assertIn(str(image), str(raised.exception))

    def test_long_source_component_supports_merge_selection_and_archive(self):
        folder = self.root / ('A' * 251 + '1')
        alternate = self.root / ('A' * 251 + '2')
        red = self.image(folder, 'Red-1.png')
        blue = self.image(alternate, 'Blue-1.png', 'blue')
        old_digest = sha256(red)
        plan = self.preparation.prepare('merge', sources=[folder, alternate], output_root=self.output)
        prepared = self.preparation.start(plan['preview_id'], background=False)
        self.assertEqual(prepared['status'], 'merge-ready', prepared)
        self.assertEqual(sha256(Path(prepared['destination']) / red.name), old_digest)

        selected = self.drops.preview([str(red), str(blue)])
        copied = self.drops.apply(selected['preview_id'])['session']
        self.assertEqual({Path(row['source_path']).name for row in copied['files']}, {red.name, blue.name})
        self.assertEqual(archive_directory(alternate.parent / 'ordinary').name, 'ordinary-未选用图片')
        self.assertNotEqual(archive_directory(folder), archive_directory(alternate))

        extra = self.image(folder, 'extra.png', 'green')
        extra_digest = sha256(extra)
        state = self.sessions.open_root(folder)
        plan = self.pipeline.prepare(state['session_id'], 'organize')
        organized = self.pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(organized['status'], 'organized', organized)
        archived = Path(plan['archive_root']) / extra.name
        self.assertEqual(archived.parent.parent, archive_directory(folder))
        self.assertEqual(sha256(archived), extra_digest)
        self.assertEqual(sha256(red), old_digest)
        self.sessions.verify(self.sessions.load(state['session_id']))

    def test_external_supplement_uses_reliable_and_recent_manually_confirmed_colors(self):
        report = self.root / 'report.tsv'
        report.write_text('seller-sku\tasin1\nME42-Red-S\tB000000001\nME42-Blue-S\tB000000002\n', encoding='utf-8')
        catalog_data.update_catalog(report, self.sessions.workspace)
        root = self.root / 'ME42 photos'
        self.image(root, 'Red-1.png')
        target = self.sessions.open_root(root)
        source = self.root / 'supplement'
        reliable = self.image(source, 'Red-2-7.png', 'green')
        manual = self.image(source, 'Red-3-custom.png', 'gold')
        self.sessions.remember_colors(
            [{'destination': str(path), 'sha256': sha256(path), 'color': 'Blue'} for path in (reliable, manual)],
            'historical-suffix',
        )
        prior = self.sessions.open_root(source)
        by_name = {Path(row['source_path']).name: row for row in prior['files']}
        self.assertEqual(by_name[manual.name]['color'], 'Blue')
        layout = [{**row, 'color': 'Red', 'position': None} if row['id'] == by_name[manual.name]['id']
                  else row for row in prior['files']]
        self.sessions.update(prior['session_id'], {'revision': prior['revision'], 'layout': layout})

        plan = self.drops.preview([str(source)], target['session_id'])
        state = self.drops.apply(plan['preview_id'])['session']
        by_name = {Path(row['source_path']).name: row for row in state['files']}
        self.assertEqual([by_name[path.name]['color'] for path in (reliable, manual)], ['Red', 'Red'])
        positions = {reliable.name: 2, manual.name: 3}
        layout = [{**row, 'position': positions.get(name, row['position'])} for name, row in by_name.items()]
        self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': layout})
        slot_plan = self.pipeline.exports.prepare(
            state['session_id'], colors=['Red'], slots=['PT01', 'PT02'], output_root=self.output)
        exported = self.pipeline.start(slot_plan['preview_id'], background=False)
        self.assertEqual(exported['status'], 'packaged', exported)
        with ZipFile(exported['zip_files'][0]) as archive:
            self.assertEqual(archive.namelist(), ['B000000001.PT01.png', 'B000000001.PT02.png'])
            self.assertEqual(archive.read('B000000001.PT01.png'), reliable.read_bytes())
            self.assertEqual(archive.read('B000000001.PT02.png'), manual.read_bytes())
