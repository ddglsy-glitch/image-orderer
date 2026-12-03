"""Retained commands use the same output checks as the desktop."""

from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

SCRIPTS = Path(os.environ.get('IMAGE_ORDERER_TEST_SCRIPTS', Path(__file__).resolve().parents[1] / 'app/scripts')).resolve()
sys.path.insert(0, str(SCRIPTS))

import catalog_data
from catalog_v31 import Reports
from image_zip import sha256
from local_app_v3 import LocalServer as LocalServerV30
from output_mapping import OUTPUT_PREVIEW_REVISION
from pipeline_v3 import Pipeline as PipelineV30, batch_is_running
from pipeline_v31 import Pipeline as PipelineV31
from pipeline_v32 import Pipeline as PipelineV32
from pipeline_v33 import Pipeline as PipelineV33
from rename_files import durable_json
from session_v34 import Sessions


class RetainedOutputGuardTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix='image-orderer-retained-guard-')
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(self.base / 'coordination')))
        self.workspace = self.base / 'workspace'
        self.output = self.base / 'deliveries'
        self.output.mkdir()
        self.sessions = Sessions(self.workspace)
        self.report = self.base / 'parent-child.csv'
        self.report.write_text('Seller SKU,ASIN,Child ASIN\nME42-Red-M,B000000081,B000000091\n', encoding='utf-8')

    def source(self, label):
        directory = self.base / label / 'ME42'
        directory.mkdir(parents=True)
        photo = directory / 'Red (7).png'
        Image.new('RGB', (5, 3), 'red').save(photo)
        return photo, self.sessions.open_root(directory)['session_id']

    def install_catalog(self, column, *, historic):
        reports = Reports(self.sessions)
        if historic:
            # Build the historical snapshot using the old scanner behavior,
            # including an explicitly selected parent column.
            with (patch.object(catalog_data, 'CLEANER_SCHEMA', 4),
                  patch.object(catalog_data, 'require_child_asin_header')):
                return reports.apply(reports.preview(self.report, sku_column=0, asin_column=column)['preview_id'])
        return reports.apply(reports.preview(self.report, sku_column=0, asin_column=column)['preview_id'])

    def test_ordinary_and_slot_output_stay_bound_to_the_previewed_directory(self):
        from pipeline_v34 import Pipeline

        self.install_catalog(2, historic=False)
        for engine, by_slot in ((PipelineV31, False), (PipelineV32, False), (Pipeline, False), (Pipeline, True)):
            label = engine.__module__ + ('-slot' if by_slot else '-ordinary')
            with self.subTest(route=label):
                photo, sid = self.source(label)
                data, inode = photo.read_bytes(), photo.stat().st_ino
                output = self.output / label
                output.mkdir()
                pipeline = engine(self.sessions)
                prepare = pipeline.exports.prepare if by_slot else pipeline.prepare
                approved = prepare(sid, 'package', output_root=output)
                original = output.rename(output.with_name(label + '-parked'))
                output.mkdir()
                with self.assertRaisesRegex(ValueError, '输出目录已变化'):
                    # The synchronous pipeline may journal the rejection as a failed task.
                    result = pipeline.start(approved['preview_id'], background=False)
                    if result['status'].endswith('failed'):
                        raise ValueError(result['error'])
                self.assertEqual((photo.read_bytes(), photo.stat().st_ino), (data, inode))
                self.assertEqual(list(output.iterdir()), [])
                self.assertEqual(list(original.iterdir()), [])
                fresh = prepare(sid, 'package', output_root=output)
                self.assert_archive(pipeline.start(fresh['preview_id'], background=False), 'B000000091', data)

    def test_failed_output_retries_only_in_the_original_directory(self):
        from pipeline_v34 import Pipeline

        self.install_catalog(2, historic=False)
        for by_slot in (False, True):
            with self.subTest(by_slot=by_slot):
                label = 'slot-retry' if by_slot else 'ordinary-retry'
                photo, sid = self.source(label)
                original = photo.read_bytes()
                output = self.output / label
                output.mkdir()
                pipeline = Pipeline(self.sessions)
                prepare = pipeline.exports.prepare if by_slot else pipeline.prepare
                approved = prepare(sid, 'package', output_root=output)
                method = 'export_v33.SlotExport._write_archives' if by_slot else 'archive_stage.ArchiveStage.build'
                with patch(method, side_effect=OSError('synthetic full output volume')):
                    failed = pipeline.start(approved['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
                parked = output.rename(self.base / ('parked-' + label))
                output.mkdir()
                with self.assertRaisesRegex(ValueError, '输出目录已变化'):
                    pipeline.retry_package(failed['task_id'], background=False)
                self.assertFalse(list(output.iterdir()))
                output.rmdir()
                parked.rename(output)
                completed = pipeline.retry_package(failed['task_id'], background=False)
                self.assertEqual(completed['status'], 'packaged', completed)
                self.assert_archive(completed, 'B000000091', original)

    def test_reviewed_package_tracks_same_byte_replacements_until_source_read(self):
        import archive_stage
        from pipeline_v34 import Pipeline

        self.install_catalog(2, historic=False)
        photo, sid = self.source('review-file')
        pipeline = Pipeline(self.sessions)
        plan = pipeline.exports.prepare(sid, 'images', output_root=self.output)
        task = pipeline.start(plan['preview_id'], background=False)
        image = next(Path(task['images_dir']).iterdir())
        name, data = image.name, image.read_bytes()
        reviewed = pipeline.preview_output(task['task_id'])
        original = image.rename(self.base / 'original-output.png')
        image.write_bytes(data)
        self.assertNotEqual(image.stat().st_ino, original.stat().st_ino)
        with self.assertRaisesRegex(ValueError, '成品在预览后发生变化'):
            pipeline.pack_output(reviewed['preview_id'], background=False)
        self.assertFalse(list(self.output.rglob('*.zip')))

        reviewed = pipeline.preview_output(task['task_id'])
        write_batch = archive_stage.write_batch
        def swap_only_during_read(stream, entries, resolve_source):
            parked = image.rename(self.base / 'parked.png')
            image.write_bytes(data)
            try:
                return write_batch(stream, entries, resolve_source)
            finally:
                image.unlink()
                parked.rename(image)
        with patch.object(archive_stage, 'write_batch', swap_only_during_read):
            failed = pipeline.pack_output(reviewed['preview_id'], background=False)
        self.assertEqual(failed['status'], 'review-pack-failed', failed)
        self.assertIn('身份已变化', failed['error'])
        fresh = pipeline.preview_output(task['task_id'])
        completed = pipeline.pack_output(fresh['preview_id'], background=False)
        self.assertEqual(completed['status'], 'packaged', completed)
        with ZipFile(completed['zip_files'][0]) as result:
            self.assertEqual(result.read(name), data)
        image.rename(self.base / 'moved-reviewed.png')
        self.assertEqual(pipeline.pack_output(fresh['preview_id'], background=False)['zip_files'], completed['zip_files'])

    def test_reviewed_package_rejects_a_replaced_delivery_with_identical_files(self):
        import shutil
        from pipeline_v34 import Pipeline

        self.install_catalog(2, historic=False)
        photo, sid = self.source('reviewed')
        data = photo.read_bytes()
        pipeline = Pipeline(self.sessions)
        plan = pipeline.exports.prepare(sid, 'images', output_root=self.output)
        task = pipeline.start(plan['preview_id'], background=False)
        reviewed = pipeline.preview_output(task['task_id'])
        delivery = Path(task['delivery_root'])
        original = delivery.rename(self.base / 'parked delivery')
        shutil.copytree(original, delivery)
        with self.assertRaisesRegex(ValueError, '目录已变化'):
            result = pipeline.pack_output(reviewed['preview_id'], background=False)
            if result['status'].endswith('failed'):
                raise ValueError(result['error'])
        self.assertFalse(list(delivery.rglob('*.zip')))
        delivery.rename(self.base / 'replacement delivery')
        original.rename(delivery)
        fresh = pipeline.preview_output(task['task_id'])
        self.assert_archive(pipeline.pack_output(fresh['preview_id'], background=False), 'B000000091', data)

    def test_output_excludes_the_archive_parent_and_unregistered_archives(self):
        import image_zip
        from pipeline_v34 import Pipeline
        from plan_v32 import package_order
        from session_v3 import archive_directory

        self.install_catalog(2, historic=False)
        photo, sid = self.source('archive-output')
        parent = archive_directory(photo.parent)
        historical = parent / 'previous-batch'
        historical.mkdir(parents=True)
        kept = historical / 'keep.png'
        kept.write_bytes(photo.read_bytes())
        original = (photo.stat().st_ino, photo.read_bytes())
        for handler in (PipelineV31(self.sessions).prepare, PipelineV32(self.sessions).prepare,
                        Pipeline(self.sessions).prepare, Pipeline(self.sessions).exports.prepare):
            for path in (parent, historical):
                with self.subTest(handler=handler, path=path):
                    with self.assertRaisesRegex(ValueError, '备用目录之外'):
                        handler(sid, 'images', output_root=path)
        self.assertEqual((photo.stat().st_ino, photo.read_bytes()), original)
        order = package_order(self.sessions.load(sid), {'mode': 'all', 'colors': []})
        with self.assertRaisesRegex(ValueError, '备用目录之外'):
            image_zip.build(photo.parent, order, {'Red': ['B000000091']}, historical)
        self.assertEqual(list(historical.iterdir()), [kept])
        following = parent.with_name(parent.name + '-成品')
        following.mkdir()
        engine = Pipeline(self.sessions)
        plan = engine.exports.prepare(sid, 'package', output_root=following)
        self.assert_archive(engine.start(plan['preview_id'], background=False), 'B000000091', original[1])

    def test_report_cache_reuses_current_versions_and_reloads_evicted_snapshots(self):
        versions = []
        for number in range(6):
            self.report.write_text(f'Seller SKU,Child ASIN\nME42-Red-M,B{number:09d}\n', encoding='utf-8')
            reports = Reports(self.sessions)
            versions.append(reports.apply(reports.preview(self.report)['preview_id'])['version'])
        sessions = Sessions(self.workspace)
        with patch.object(catalog_data, 'read_catalog_version', wraps=catalog_data.read_catalog_version) as read:
            for version in versions:
                sessions.catalog_public(version)
            with self.subTest('reuse most recent'):
                reads = read.call_count
                for version in reversed(versions[-2:]):
                    self.assertEqual(sessions.catalog_public(version)['version'], version)
                self.assertEqual(read.call_count, reads)
            self.assertEqual(sessions.catalog_public(versions[0])['version'], versions[0])
            self.assertEqual(read.call_count, reads + 1)

    def test_v30_rejects_equivalent_color_groups_before_returning_a_package_preview(self):
        from session_v3 import Sessions as V30Sessions

        self.install_catalog(2, historic=False)
        photo, _ = self.source('v30-similar-colors')
        photo.with_name('Red (8).png').write_bytes(photo.read_bytes())
        sessions = V30Sessions(self.workspace)
        state = sessions.open_root(photo.parent)
        rows = [dict(row, color=label, position=n) for n, (row, label)
                in enumerate(zip(state['files'], ('Red', 'red')), 1)]
        sid = state['session_id']
        state = sessions.update(sid, {'revision': state['revision'], 'layout': rows})
        engine = PipelineV30(sessions)
        before = set(engine.previews.iterdir())
        with self.assertRaisesRegex(ValueError, '颜色标准化后冲突'):
            engine.prepare(sid, 'package')
        self.assertEqual(set(engine.previews.iterdir()), before)
        sessions.update(sid, {'revision': state['revision'], 'layout': [dict(row, color='Red') for row in rows]})
        valid = engine.prepare(sid, 'package')
        self.assertEqual(valid['output_count'], 2)

    def test_catalog_directory_must_match_the_pinned_snapshot_after_restore(self):
        self.install_catalog(2, historic=False)
        source, sid = self.source('pinned-version')
        version = self.sessions.load(sid)['catalog_version']
        self.assertEqual(self.sessions.catalog(version)['version'], version)
        first = self.workspace / 'catalogs' / version / 'catalog.json'
        saved = first.read_bytes()
        self.report.write_text(self.report.read_text(encoding='utf-8').replace('B000000091', 'B000000092'),
                               encoding='utf-8')
        self.install_catalog(2, historic=False)
        second = self.sessions.catalog()['version']
        self.assertNotEqual(version, second)
        replacement = self.base / 'snapshot-in-wrong-directory.json'
        replacement.write_bytes((self.workspace / 'catalogs' / second / 'catalog.json').read_bytes())
        replacement.replace(first)

        for session_store in (self.sessions, Sessions(self.workspace)):
            with self.assertRaisesRegex(ValueError, '版本.*不一致'):
                session_store.catalog(version)
        args = ('slot-run', '--session', sid, '--color', 'Red', '--output-root', self.output)
        refused = self.run_cli('workflow_v34.py', *args, expected=2)
        self.assertIn('版本', refused['error'])
        self.assertEqual(list(self.output.iterdir()), [])
        first.write_bytes(saved)
        self.assertEqual(self.sessions.catalog(version)['version'], version)
        task = self.run_cli('workflow_v34.py', *args)
        self.assert_archive(task, 'B000000091', source.read_bytes())

    def test_images_can_exceed_single_zip_member_limit_across_entry_points(self):
        import io
        from contextlib import redirect_stdout
        import image_zip
        import workflow_v34

        self.install_catalog(2, historic=False)
        split = image_zip.split_entries

        def small_archive(entries):
            return split(entries, max_bytes=140)

        def run_current(command, *args):
            stream = io.StringIO()
            argv = ['图序CLI', command, '--workspace', str(self.workspace), *map(str, args)]
            with patch.object(sys, 'argv', argv), redirect_stdout(stream):
                code = workflow_v34.main()
            return code, json.loads(stream.getvalue())

        with patch.object(image_zip, 'split_entries', side_effect=small_archive):
            for engine in (PipelineV31, PipelineV32):
                with self.subTest(engine=engine.__module__):
                    photo, sid = self.source(engine.__module__)
                    original = photo.read_bytes()
                    pipeline = engine(self.sessions)
                    with self.assertRaisesRegex(ValueError, '单张图片超过每包容量'):
                        pipeline.prepare(sid, 'package', output_root=self.output)
                    plan = pipeline.prepare(sid, 'images', output_root=self.output)
                    result = pipeline.start(plan['preview_id'], background=False)
                    self.assertEqual(result['status'], 'images-ready', result)
                    self.assertEqual((Path(result['images_dir']) / 'B000000091.MAIN.png').read_bytes(), original)

            for preview, run in [('preview', 'run'), ('slot-preview', 'slot-run')]:
                with self.subTest(command=run):
                    photo, sid = self.source(run)
                    original = photo.read_bytes()
                    args = ('--session', sid, '--output-root', self.output)
                    code, refused = run_current(preview, *args, '--action', 'package')
                    self.assertEqual(code, 2)
                    self.assertIn('单张图片超过每包容量', refused['error'])
                    code, plan = run_current(preview, *args, '--action', 'images')
                    self.assertEqual(code, 0, plan)
                    code, result = run_current(run, '--preview-id', plan['preview_id'])
                    self.assertEqual(code, 0, result)
                    self.assertEqual(result['status'], 'images-ready', result)
                    self.assertFalse(result.get('zip_files'))
                    self.assertEqual((Path(result['images_dir']) / 'B000000091.MAIN.png').read_bytes(), original)
                    code, refused = run_current('output-preview', '--task', result['task_id'])
                    self.assertEqual(code, 2)
                    self.assertIn('单张图片超过每包容量', refused['error'])

    def test_ordinary_reads_bind_the_open_file_and_retry_with_the_original(self):
        import image_zip
        from pipeline_v32 import copy_verified
        from pipeline_v34 import Pipeline

        self.install_catalog(2, historic=False)
        for engine in (PipelineV30, PipelineV31, PipelineV32, Pipeline):
            for action in (('package',) if engine is PipelineV30 else ('images', 'package')):
                with self.subTest(engine=engine.__module__, action=action):
                    photo, sid = self.source(engine.__module__ + '-' + action)
                    received = photo.read_bytes()
                    equal_copy = photo.parent.parent / 'other.png'
                    equal_copy.write_bytes(received)
                    original = photo.stat()
                    self.assertNotEqual(original.st_ino, equal_copy.stat().st_ino)
                    pipeline = engine(self.sessions)
                    options = {} if engine is PipelineV30 else {'output_root': self.output}
                    prior = pipeline.prepare(sid, action, **options)
                    delivered = pipeline.start(prior['preview_id'], background=False)
                    earlier = ((Path(delivered['images_dir']) / 'B000000091.MAIN.png') if action == 'images'
                               else Path(delivered['zip_files'][0]))
                    earlier_bytes = earlier.read_bytes()
                    preview = pipeline.prepare(sid, action, **options)
                    if action == 'images':
                        def read_copy(source, destination, row):
                            self.assertEqual(row['file_id'], [original.st_dev, original.st_ino])
                            return copy_verified(equal_copy, destination, row)
                        check = patch('pipeline_v32.copy_verified', side_effect=read_copy)
                    else:
                        read = image_zip.open_source
                        def read_zip(source, row):
                            self.assertEqual(row['file_id'], [original.st_dev, original.st_ino])
                            return read(equal_copy, row)
                        check = patch('image_zip.open_source', side_effect=read_zip)
                    with check as at_reader:
                        failed = pipeline.start(preview['preview_id'], background=False)
                    self.assertTrue(at_reader.called)
                    self.assertEqual(failed['status'], 'package-failed', failed)
                    self.assertRegex(failed['error'], '身份已变化|已改动')
                    self.assertFalse(failed.get('zip_files') or failed.get('images_dir'))
                    result = pipeline.retry_package(failed['task_id'], background=False)
                    if action == 'images':
                        self.assertEqual(result['status'], 'images-ready', result)
                        self.assertEqual((Path(result['images_dir']) / 'B000000091.MAIN.png').read_bytes(), received)
                    else:
                        self.assertEqual(result['status'], 'packaged', result)
                        self.assert_archive(result, 'B000000091', received)
                    self.assertEqual(equal_copy.read_bytes(), received)
                    self.assertEqual(earlier.read_bytes(), earlier_bytes)

    def test_ordinary_archive_refuses_a_redirected_sibling_even_in_an_older_preview(self):
        from pipeline_v34 import Pipeline

        outside = self.base / 'other collection'
        outside.mkdir()
        for engine in (PipelineV30, Pipeline):
            with self.subTest(engine=engine.__module__):
                photo, _ = self.source(engine.__module__)
                extra = photo.with_name('Red (8).png')
                extra.write_bytes(photo.read_bytes())
                originals = {p.name: (p.stat().st_ino, p.read_bytes()) for p in (photo, extra)}
                draft = self.sessions.open_root(photo.parent)
                sid = draft['session_id']
                self.sessions.update(sid, {'revision': draft['revision'], 'layout': [
                    {**row, 'position': None} if row['source_path'] == str(extra) else row for row in draft['files']]})
                pipeline = engine(self.sessions)
                old = pipeline.prepare(sid, 'organize')
                archive = Path(old['archive_root'])
                if os.name == 'nt':
                    from _winapi import CreateJunction
                    CreateJunction(str(outside), str(archive.parent))
                else:
                    archive.parent.symlink_to(outside, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, '备用目录'):
                    pipeline.prepare(sid, 'organize')
                old['archive_location'] = str(archive.resolve())
                durable_json(pipeline.previews / (old['preview_id'] + '.json'), old)
                refused = pipeline.start(old['preview_id'], background=False)
                self.assertEqual(refused['status'], 'organize-failed', refused)
                self.assertIn('备用目录', refused['error'])
                self.assertEqual(list(outside.iterdir()), [])
                self.assertEqual({p.name: (p.stat().st_ino, p.read_bytes()) for p in photo.parent.iterdir()}, originals)

    def test_ordinary_archive_uses_the_previewed_location_and_allows_initial_creation(self):
        from pipeline_v34 import Pipeline

        pipeline = Pipeline(self.sessions)
        photo, _ = self.source('archive')
        extra = photo.with_name('Red (8).png')
        extra.write_bytes(photo.read_bytes())
        state = self.sessions.open_root(photo.parent)
        rows = [{**row, 'position': None} if row['source_path'] == str(extra) else row for row in state['files']]
        state = self.sessions.update(state['session_id'], {'revision': state['revision'], 'layout': rows})
        before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in (photo, extra)}
        plan = pipeline.prepare(state['session_id'], 'organize')
        archive = Path(plan['archive_root'])
        self.assertFalse(archive.parent.exists())
        self.assertEqual(Path(plan['archive_location']), archive)
        resolve = Path.resolve
        changed = self.base / 'changed resolution' / archive.name

        def changed_resolution(path, *args, **kwargs):
            return changed if path == archive else resolve(path, *args, **kwargs)

        with patch.object(Path, 'resolve', changed_resolution):
            failed = pipeline.start(plan['preview_id'], background=False)
        self.assertEqual(failed['status'], 'organize-failed')
        self.assertIn('备用目录位置已变化', failed['error'])
        self.assertFalse(changed.exists())
        self.assertEqual({p.name: (p.stat().st_ino, p.read_bytes()) for p in photo.parent.iterdir()}, before)
        fresh = pipeline.prepare(state['session_id'], 'organize')
        # Old previews stored the ordinary archive path without a separate resolved location.
        fresh.pop('archive_location')
        durable_json(pipeline.previews / (fresh['preview_id'] + '.json'), fresh)
        completed = pipeline.start(fresh['preview_id'], background=False)
        self.assertEqual(completed['status'], 'organized', completed)
        archived = Path(fresh['archive_root']) / extra.name
        self.assertEqual((archived.stat().st_ino, archived.read_bytes()), before[extra.name])

    def run_cli(self, script, command, *args, expected=0):
        process = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), command,
             '--workspace', str(self.workspace), *map(str, args)],
            capture_output=True, text=True, encoding='utf-8', check=False, timeout=30,
        )
        self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
        return json.loads(process.stdout)

    def assert_archive(self, task, asin, data):
        filename = asin + '.MAIN.png'
        archive, = map(Path, task['zip_files'])
        with ZipFile(archive) as packages:
            self.assertEqual(packages.namelist(), [filename])
            self.assertEqual(packages.read(filename), data)
        self.assertEqual(task['packages'][0]['sha256'], sha256(archive))
        return archive

    @contextmanager
    def desktop_v30(self):
        with LocalServerV30(self.workspace) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            worker.start()

            def request(path, data=None):
                connection = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
                try:
                    connection.request('POST' if data is not None else 'GET', path,
                                       body=None if data is None else json.dumps(data),
                                       headers={'X-Glassbox-Token': server.token, 'Content-Type': 'application/json'})
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            try:
                yield server, request
            finally:
                deadline = time.monotonic() + 10
                while server.sessions.busy and time.monotonic() < deadline:
                    time.sleep(.01)
                server.shutdown()
                worker.join(timeout=5)

    def test_v33_slot_run_rejects_stale_preview_and_replays_published_history(self):
        self.install_catalog(1, historic=True)
        photo, sid = self.source('old-v33-slots')
        original = photo.read_bytes()
        engine = PipelineV33(self.sessions)
        with (patch.object(PipelineV33, 'output_preview_revision', 4),
              patch.object(catalog_data, 'require_output_catalog')):
            pending = engine.exports.prepare(sid, 'package', colors=['Red'], slots=['MAIN'], output_root=self.output)
            published = engine.exports.prepare(sid, 'package', colors=['Red'], slots=['MAIN'], output_root=self.output)
            delivered = engine.start(published['preview_id'], background=False)
        archive = self.assert_archive(delivered, 'B000000081', original)
        task_file = engine.task_path(published['job_id']) / 'task.json'
        before = task_file.read_bytes(), archive.read_bytes()
        pending.pop('output_preview_revision')
        durable_json(engine.previews / (pending['preview_id'] + '.json'), pending)
        refused = self.run_cli('workflow_v33.py', 'slot-run', '--preview-id', pending['preview_id'], expected=2)
        self.assertIn('旧版本的输出预览尚未执行', refused['error'])
        self.assertFalse(Path(pending['delivery_root']).exists())
        self.assertFalse((engine.task_path(pending['job_id']) / 'task.json').exists())
        replay = self.run_cli('workflow_v33.py', 'slot-run', '--preview-id', published['preview_id'])
        self.assertEqual(replay['zip_files'], [str(archive)])
        self.assertEqual((task_file.read_bytes(), archive.read_bytes()), before)
        self.assertEqual(photo.read_bytes(), original)

        self.install_catalog(2, historic=False)
        opened = self.run_cli('workflow_v33.py', 'open', '--root', photo.parent)
        plan = self.run_cli('workflow_v33.py', 'slot-preview', '--session', opened['session_id'],
                            '--action', 'package', '--output-root', self.output, '--color', 'Red', '--slot', 'MAIN')
        self.assertEqual(plan['output_preview_revision'], OUTPUT_PREVIEW_REVISION)
        task = self.run_cli('workflow_v33.py', 'slot-run', '--preview-id', plan['preview_id'])
        self.assert_archive(task, 'B000000091', original)
        self.assertEqual(photo.read_bytes(), original)

    def test_v30_retry_checks_old_confirmed_asins_without_organizing_again(self):
        for column in (1, 2):
            with self.subTest(asin_column=column):
                self.install_catalog(column, historic=True)
                photo, sid = self.source(f'v30-retry-{column}')
                original = photo.read_bytes()
                engine = PipelineV30(self.sessions)
                with (patch.object(catalog_data, 'require_output_catalog'),
                      patch('image_zip.build', side_effect=OSError('historical interruption before ZIP'))):
                    plan = engine.prepare(sid, 'package')
                    failed = engine.start(plan['preview_id'], background=False)
                self.assertEqual(failed['status'], 'package-failed', failed)
                self.assertNotIn('scope', plan)
                organized = photo.with_name('Red-1.png')
                self.assertFalse(photo.exists())
                self.assertEqual(organized.read_bytes(), original)
                identity = organized.stat().st_ino
                job = engine.task_path(failed['task_id'])
                record = (job / 'organize-record.json').read_bytes()
                result = self.run_cli('workflow.py', 'retry', '--task', failed['task_id'],
                                      expected=2 if column == 1 else 0)
                if column == 1:
                    self.assertEqual(result['status'], 'package-failed')
                    self.assertIn('旧商品报告的子 ASIN 无法核验', result['error'])
                    self.assertFalse(list(job.glob('packages/*/*.zip')))
                else:
                    self.assertEqual(result['status'], 'packaged')
                    self.assert_archive(result, 'B000000091', original)
                self.assertEqual((job / 'organize-record.json').read_bytes(), record)
                self.assertEqual(organized.stat().st_ino, identity)
                self.assertEqual(organized.read_bytes(), original)

    def test_retained_entries_reject_unexecuted_parent_asin_preview_before_renaming(self):
        self.install_catalog(1, historic=True)
        rejected = []
        for engine, script in ((PipelineV31, 'workflow_v31.py'), (PipelineV32, 'workflow_v32.py')):
            with self.subTest(engine=script):
                photo, sid = self.source(script)
                original = photo.read_bytes()
                pipeline = engine(self.sessions)
                with patch.object(catalog_data, 'require_output_catalog'):
                    old = pipeline.prepare(sid, 'package', output_root=self.output)
                self.assertEqual(old['mapping'], {'Red': ['B000000081']})
                old.pop('output_preview_revision')
                durable_json(pipeline.previews / (old['preview_id'] + '.json'), old)
                failure = self.run_cli(script, 'run', '--preview-id', old['preview_id'], expected=2)
                self.assertIn('旧版本的输出预览尚未执行', failure['error'])
                self.assertFalse((pipeline.task_path(old['job_id']) / 'task.json').exists())
                self.assertFalse(Path(old['delivery_root']).exists())
                self.assertEqual(photo.read_bytes(), original)
                rejected.append((script, photo, original))
        self.install_catalog(2, historic=False)
        for script, photo, original in rejected:
            # A new session sees the corrected current catalog, and the same
            # retained CLI can create and execute an approved preview.
            opened = self.run_cli(script, 'open', '--root', photo.parent)
            plan = self.run_cli(script, 'preview', '--session', opened['session_id'],
                                '--action', 'package', '--output-root', self.output)
            self.assertIn('output_preview_revision', plan)
            task = self.run_cli(script, 'run', '--preview-id', plan['preview_id'])
            self.assert_archive(task, 'B000000091', original)

    def test_current_run_rejects_unexecuted_30_and_31_organize_previews(self):
        for script, version in (('workflow.py', '3.0.0'), ('workflow_v31.py', '3.1.0')):
            with self.subTest(version=version):
                photo, sid = self.source(version)
                digest = sha256(photo)
                draft = self.sessions.file(sid)
                saved = draft.read_bytes()
                plan = self.run_cli(script, 'preview', '--session', sid, '--only-organize')
                self.assertNotIn('processed_ids', plan)
                job = self.workspace / 'tasks' / plan['job_id']
                archive = Path(plan['archive_root'])
                denied = self.run_cli('workflow_v34.py', 'run', '--preview-id', plan['preview_id'], expected=2)
                self.assertIn('预览版本与当前命令不匹配', denied['error'])
                self.assertFalse(job.exists())
                self.assertFalse(archive.exists())
                self.assertEqual(draft.read_bytes(), saved)
                self.assertEqual(sha256(photo), digest)

                if script == 'workflow.py':
                    with self.desktop_v30() as (server, request):
                        status, accepted = request('/api/run', {'preview_id': plan['preview_id']})
                        self.assertEqual(status, 200, accepted)
                        deadline = time.monotonic() + 10
                        while server.sessions.busy and time.monotonic() < deadline:
                            time.sleep(.01)
                        task = server.pipeline.task(plan['job_id'])
                else:
                    task = self.run_cli(script, 'run', '--preview-id', plan['preview_id'])
                self.assertEqual((task['version'], task['status']), (version, 'organized'), task)
                self.assertEqual(sha256(photo.with_name('Red-1.png')), digest)
                saved_task = (job / 'task.json').read_bytes()
                replay = self.run_cli('workflow_v34.py', 'run', '--preview-id', plan['preview_id'])
                self.assertEqual(replay, task)
                self.assertEqual((job / 'task.json').read_bytes(), saved_task)

        photo, sid = self.source('scoped')
        plan = self.run_cli('workflow_v34.py', 'preview', '--session', sid, '--only-organize')
        self.assertEqual(len(plan['processed_ids']), 1)
        completed = self.run_cli('workflow_v34.py', 'run', '--preview-id', plan['preview_id'])
        self.assertEqual(completed['status'], 'organized')
        self.assertFalse(photo.exists())

    def test_v30_desktop_rechecks_old_pinned_mapping_before_renaming(self):
        self.install_catalog(1, historic=True)
        photo, sid = self.source('v30-old-pending')
        original = photo.read_bytes()
        with self.desktop_v30() as (server, request):
            with patch.object(catalog_data, 'require_output_catalog'):
                old = server.pipeline.prepare(sid, 'package')
            self.assertEqual(old['mapping'], {'Red': ['B000000081']})
            before = server.sessions.file(sid).read_bytes()
            status, refused = request('/api/run', {'preview_id': old['preview_id']})
            self.assertEqual(status, 400, refused)
            self.assertIn('旧商品报告的子 ASIN 无法核验', refused['error'])
            self.assertFalse((server.pipeline.task_path(old['job_id']) / 'task.json').exists())
            self.assertEqual(server.sessions.file(sid).read_bytes(), before)
            self.assertEqual(photo.read_bytes(), original)

            self.install_catalog(2, historic=False)
            state = server.sessions.open_root(photo.parent)
            status, approved = request('/api/preview', {'session_id': state['session_id'], 'action': 'package'})
            self.assertEqual(status, 200, approved)
            status, result = request('/api/run', {'preview_id': approved['preview_id']})
            self.assertEqual(status, 200, result)
            deadline = time.monotonic() + 10
            while batch_is_running(result) and time.monotonic() < deadline:
                time.sleep(.01)
                status, result = request('/api/task/' + approved['job_id'])
                self.assertEqual(status, 200, result)
            self.assertEqual(result['status'], 'packaged', result)
            self.assert_archive(result, 'B000000091', original)

    def test_v30_desktop_cannot_execute_a_newer_color_scoped_preview(self):
        with self.report.open('a', encoding='utf-8') as stream:
            stream.write('ME42-Blue-M,B000000082,B000000092\n')
        self.install_catalog(2, historic=False)
        source = self.base / 'ME42'
        source.mkdir()
        red, blue = source / 'Red (7).png', source / 'Blue (7).png'
        Image.new('RGB', (5, 3), 'red').save(red)
        Image.new('RGB', (5, 3), 'blue').save(blue)
        before_files = red.read_bytes(), blue.read_bytes()
        sid = self.sessions.open_root(source)['session_id']
        draft = self.sessions.file(sid)
        before_draft = draft.read_bytes()
        mapping = self.base / 'mapping.json'
        durable_json(mapping, {'Red': ['B000000091'], 'Blue': ['B000000092']})
        approved = self.run_cli('workflow_v34.py', 'preview', '--session', sid, '--mapping', mapping,
                                '--output-root', self.output, '--color', 'Red')
        self.assertEqual(approved['before']['scope']['mode'], 'all')
        self.assertEqual(approved['scope'], {'mode': 'colors', 'colors': ['Red']})
        with self.desktop_v30() as (server, request):
            status, refused = request('/api/run', {'preview_id': approved['preview_id']})
            self.assertEqual(status, 400, refused)
            self.assertIn('预览版本与当前命令不匹配', refused['error'])
            self.assertFalse((server.pipeline.task_path(approved['job_id']) / 'task.json').exists())
            self.assertEqual(draft.read_bytes(), before_draft)
            self.assertEqual((red.read_bytes(), blue.read_bytes()), before_files)

        correct = self.run_cli('workflow_v34.py', 'run', '--preview-id', approved['preview_id'])
        self.assert_archive(correct, 'B000000091', before_files[0])
        self.assertEqual(blue.read_bytes(), before_files[1])

    def test_retained_export_does_not_widen_a_modern_drafts_saved_color_scope(self):
        with self.report.open('a', encoding='utf-8') as stream:
            stream.write('ME42-Blue-M,B000000082,B000000092\n')
        self.install_catalog(2, historic=False)
        root = self.base / 'ME42'
        root.mkdir()
        red, blue = root / 'Red (7).png', root / 'Blue (7).png'
        Image.new('RGB', (5, 3), 'red').save(red)
        Image.new('RGB', (5, 3), 'blue').save(blue)
        contents = red.read_bytes(), blue.read_bytes()
        state = self.sessions.open_root(root)
        sid = state['session_id']
        target = self.base / 'draft.json'
        args = ('--session', sid, '--output', target)
        retained = ('workflow.py', 'workflow_v31.py')
        for entry in retained:
            self.run_cli(entry, 'export', *args)
            manifest = json.loads(target.read_bytes())
            self.assertEqual(manifest['format_version'], 3)
            self.assertEqual({group['label'] for group in manifest['groups']}, {'Red', 'Blue'})
        full = target.read_bytes()
        scope = {'mode': 'colors', 'colors': ['Red']}
        scoped = self.sessions.update(sid, {'revision': state['revision'], 'layout': state['files'], 'scope': scope})
        draft = self.sessions.file(sid)
        saved = draft.read_bytes()
        for entry in retained:
            refusal = self.run_cli(entry, 'export', *args, expected=2)
            self.assertIn('指定颜色草稿', refusal['error'])
            self.assertEqual((target.read_bytes(), draft.read_bytes()), (full, saved))
        for entry in ('workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
            self.run_cli(entry, 'export', *args)
            manifest = json.loads(target.read_bytes())
            self.assertEqual((manifest['format_version'], manifest['scope']), (4, scope))
            self.assertEqual([group['label'] for group in manifest['groups']], ['Red'])
            self.assertEqual(manifest['untouched_files'], [next(row['id'] for row in scoped['files'] if row['color'] == 'Blue')])
        restored = self.sessions.restore_order(sid, manifest, scoped['revision'])
        self.assertEqual(restored['scope'], scope)
        done = self.run_cli('workflow_v34.py', 'run', '--session', sid, '--only-organize')
        self.assertEqual(done['scope'], scope)
        self.assertEqual(((root / 'Red-1.png').read_bytes(), blue.read_bytes()), contents)
        self.assertFalse((root / 'Blue-1.png').exists())

    def test_retained_organize_requires_a_color_choice_before_archiving(self):
        with self.report.open('a', encoding='utf-8') as stream:
            stream.write('ME42-Red-1-M,B000000082,B000000092\nME42-Blue-M,B000000083,B000000093\n')
        self.install_catalog(2, historic=False)
        root = self.base / 'ME42'
        root.mkdir()
        red, blue = root / 'Red-1.png', root / 'Blue (1).png'
        Image.new('RGB', (5, 3), 'red').save(red)
        Image.new('RGB', (5, 3), 'blue').save(blue)
        with self.desktop_v30() as (server, request):
            state = server.sessions.open_root(root)
            sid = state['session_id']
            uncertain = next(row for row in state['files'] if row['source_path'] == str(red))
            self.assertEqual(set(uncertain['color_candidates']), {'Red', 'Red-1'})
            self.assertIsNone(uncertain['position'])
            draft = server.sessions.file(sid)
            before = draft.read_bytes()
            status, failed = request('/api/preview', {'session_id': sid, 'action': 'organize'})
            self.assertEqual(status, 400, failed)
            self.assertIn('请先确认图片颜色', failed['error'])
            version31 = self.run_cli('workflow_v31.py', 'preview', '--session', sid, '--only-organize', expected=2)
            self.assertIn('请先确认图片颜色', version31['error'])
            self.assertEqual(draft.read_bytes(), before)
            self.assertTrue(red.is_file())

            with patch('pipeline_v3.require_color_confirmation'):
                old = server.pipeline.prepare(sid, 'organize')
            status, failed = request('/api/run', {'preview_id': old['preview_id']})
            self.assertEqual(status, 400, failed)
            self.assertIn('请先确认图片颜色', failed['error'])
            self.assertEqual(draft.read_bytes(), before)
            self.assertTrue(red.is_file())

            layout = [{**row, 'color': 'Red', 'position': 2} if row['id'] == uncertain['id'] else row
                      for row in state['files']]
            status, saved = request('/api/save', {'session_id': sid, 'revision': state['revision'], 'layout': layout})
            self.assertEqual(status, 200, saved)
            status, approved = request('/api/preview', {'session_id': sid, 'action': 'organize'})
            self.assertEqual(status, 200, approved)

    def test_retained_outputs_decode_old_selected_images_before_renaming(self):
        self.install_catalog(2, historic=False)
        root = self.base / 'ME42'
        root.mkdir()
        photo = root / 'Red (7).jpg'
        Image.new('RGB', (5, 3), 'red').save(photo, format='JPEG')
        state = self.sessions.open_root(root)
        sid = state['session_id']
        Image.new('RGB', (5, 3), 'red').save(photo, format='PNG')
        row, = state['files']
        self.assertTrue(row['supported'])
        row.update(sha256=sha256(photo), size=photo.stat().st_size)
        self.sessions.persist(state)
        draft = self.sessions.file(sid)
        before = draft.read_bytes(), photo.read_bytes()

        for script, options in (('workflow.py', ()), ('workflow_v31.py', ('--output-root', self.output))):
            with self.subTest(script=script):
                result = self.run_cli(script, 'preview', '--session', sid, *options, expected=2)
                self.assertIn('扩展名与实际 PNG 图片格式不一致', result['error'])
                self.assertEqual((draft.read_bytes(), photo.read_bytes()), before)

        with self.desktop_v30() as (server, request):
            with patch('pipeline_v3.require_image'):
                old = server.pipeline.prepare(sid, 'package')
            status, refused = request('/api/run', {'preview_id': old['preview_id']})
            self.assertEqual(status, 400, refused)
            self.assertIn('扩展名与实际 PNG 图片格式不一致', refused['error'])
            self.assertFalse((server.pipeline.task_path(old['job_id']) / 'task.json').exists())
        self.assertEqual((draft.read_bytes(), photo.read_bytes()), before)
        self.assertFalse((root / 'Red-1.jpg').exists())
        self.assertFalse(list(self.output.iterdir()))

    def test_reviewed_zip_refuses_mistyped_slot_extensions_and_preserves_saved_packages(self):
        self.install_catalog(2, historic=False)
        for script, wrong_name in (('workflow_v31.py', 'B000000091.MAIN.jpe'),
                                   ('workflow_v32.py', 'b000000091.mAiN.JGP'),
                                   ('workflow_v34.py', 'B000000091.PT08.jpe')):
            with self.subTest(script=script):
                _, sid = self.source('reviewed-names-' + script)
                job = self.run_cli(script, 'run', '--session', sid, '--action', 'images', '--output-root', self.output)
                folder = Path(job['images_dir'])
                main, = folder.iterdir()
                contents = main.read_bytes()
                auxiliary = folder / 'B000000091.PT01.png'
                auxiliary.write_bytes(contents)
                for name in ('readme.txt', 'B000000091.notes.txt', 'B000000091.MAIN-notes.md'):
                    (folder / name).write_text('local notes', encoding='utf8')
                checked = self.run_cli(script, 'output-preview', '--task', job['task_id'])
                saved = self.run_cli(script, 'output-package', '--preview-id', checked['preview_id'])
                original_zip, = map(Path, saved['zip_files'])
                fingerprint = original_zip.stat().st_ino, sha256(original_zip)
                with ZipFile(original_zip) as archive:
                    self.assertEqual(set(archive.namelist()), {main.name, auxiliary.name})

                main.unlink()
                one_slot = self.run_cli(script, 'output-preview', '--task', job['task_id'])
                self.assertEqual(one_slot['image_count'], 1)
                invalid = folder / wrong_name
                invalid.write_bytes(contents)
                for cmd, flag, token in (('output-preview', '--task', job['task_id']),
                                         ('output-package', '--preview-id', one_slot['preview_id'])):
                    failed = self.run_cli(script, cmd, flag, token, expected=2)
                    self.assertIn(wrong_name, failed['error'])
                    self.assertIn('扩展名无效', failed['error'])
                replay = self.run_cli(script, 'output-package', '--preview-id', checked['preview_id'])
                self.assertEqual(replay['zip_files'], saved['zip_files'])
                self.assertEqual((original_zip.stat().st_ino, sha256(original_zip)), fingerprint)

                repaired = invalid.rename(invalid.with_suffix('.PnG'))
                fresh = self.run_cli(script, 'output-preview', '--task', job['task_id'])
                self.assertEqual(fresh['image_count'], 2)
                done = self.run_cli(script, 'output-package', '--preview-id', fresh['preview_id'])
                with ZipFile(done['zip_files'][0]) as archive:
                    normalized = repaired.stem.upper() + '.png'
                    self.assertEqual(set(archive.namelist()), {auxiliary.name, normalized})
                    self.assertEqual(archive.read(normalized), contents)

    def test_retained_reviewed_output_rechecks_old_images_and_preserves_historical_zip(self):
        for column in (1, 2):
            self.install_catalog(column, historic=True)
            for engine, script in ((PipelineV31, 'workflow_v31.py'), (PipelineV32, 'workflow_v32.py')):
                with self.subTest(engine=script, column=column):
                    photo, sid = self.source(f'archive-{column}-{script}')
                    original = photo.read_bytes()
                    pipeline = engine(self.sessions)
                    with (patch.object(engine, 'output_preview_revision', 4),
                          patch.object(catalog_data, 'require_output_catalog'),
                          patch.object(PipelineV32, '_validate_reviewed_mapping')):
                        plan = pipeline.prepare(sid, 'images', output_root=self.output)
                        task = pipeline.start(plan['preview_id'], background=False)
                        self.assertEqual(task['status'], 'images-ready', task)
                        job_id = task['task_id']
                        if column == 1:
                            historical = pipeline.preview_output(job_id)
                            old = pipeline.pack_output(historical['preview_id'], background=False)
                            archive = self.assert_archive(old, 'B000000081', original)
                            frozen_zip = archive.read_bytes()
                        pending = pipeline.preview_output(job_id)
                    # A reviewed delivery relies on the frozen plan, even when
                    # the original draft or original photo are gone.
                    self.sessions.file(sid).unlink()
                    (photo.parent / 'Red-1.png').unlink()
                    if column == 1:
                        for name, arg, value in (
                            ('output-preview', '--task', job_id),
                            ('output-package', '--preview-id', pending['preview_id']),
                        ):
                            refused = self.run_cli(script, name, arg, value, expected=2)
                            self.assertIn('旧商品报告的子 ASIN 无法核验', refused['error'])
                        replay = self.run_cli(script, 'output-package', '--preview-id', historical['preview_id'])
                        self.assertEqual(self.assert_archive(replay, 'B000000081', original), archive)
                        self.assertEqual(archive.read_bytes(), frozen_zip)
                    else:
                        fresh = self.run_cli(script, 'output-preview', '--task', job_id)
                        self.assertEqual(list(fresh['files']), ['B000000091.MAIN.png'])
                        packed = self.run_cli(script, 'output-package', '--preview-id', pending['preview_id'])
                        self.assert_archive(packed, 'B000000091', original)
