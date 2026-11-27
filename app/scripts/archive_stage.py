"""Verified ZIP publication and restartable cleanup on the output volume."""

from contextlib import contextmanager
import hashlib
import json
from functools import cached_property
from os import fstat, fsync, link, name as os_name
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
import uuid
import zipfile

import image_zip
from image_zip import load_json, require, sha256
from rename_files import durable_json
from task_journal import file_claim as cleanup_claim


OWNER = '.stage-owner.json'
PAYLOAD = 'payload'
DESCRIPTOR_BYTES = 16  # ZIP32 signature, CRC and compressed/uncompressed sizes.


def cleanup_candidates(output_root, token, *, prefix='.building-zip-'):
    stage = Path(output_root) / (prefix + token)
    candidates = [stage] if stage.exists() or stage.is_symlink() else []
    return candidates + [path for suffix in ('-retired-*', '-init-*')
                         for path in stage.parent.glob(stage.name + suffix) if (path / OWNER).is_file()]


def archive_names(product, count):
    return [f'{product}_ASIN_{index:02d}.zip' for index in range(1, count + 1)]


def split_entries(entries):
    # An append-only ZIP has a deterministic prefix even in the middle of a
    # member. Account for the data descriptor added to every ZIP entry.
    sized = [{**row, 'size': row['size'] + DESCRIPTOR_BYTES, 'row': row} for row in entries]
    return [[item['row'] for item in batch] for batch in image_zip.split_entries(sized)]


def verify_zip(path, entries):
    require(path.resolve() == path and path.is_file() and path.stat().st_size < image_zip.MAX_BYTES,
            'ZIP 不存在、已越界或超过大小限制：' + str(path))
    try:
        with zipfile.ZipFile(path) as archive:
            require(archive.namelist() == [row['target'] for row in entries], '已有 ZIP 清单与本批不同')
            for row in entries:
                info = archive.getinfo(row['target'])
                require(info.compress_type == zipfile.ZIP_STORED, '已有 ZIP 使用与本批不同的压缩方式')
                require(info.file_size == row['size'], '已有 ZIP 图片大小已变化')
                with archive.open(info) as stream:
                    require(hashlib.file_digest(stream, 'sha256').hexdigest() == row['sha256'], '已有 ZIP 图片已变化')
    except (zipfile.BadZipFile, EOFError, RuntimeError) as exc:
        raise image_zip.InputError('已有 ZIP 无法核验：' + str(path)) from exc


class AppendOnly:
    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        return self.stream.write(data)

    def tell(self):
        return self.stream.tell()

    def flush(self):
        self.stream.flush()


class EndOfArchivePrefix(Exception):
    pass


class ArchivePrefix(AppendOnly):
    mismatch = False

    def write(self, expected):
        actual = self.stream.read(len(expected))
        self.mismatch = self.mismatch or actual != expected[:len(actual)]
        require(not self.mismatch, '未完成的 ZIP 内容已变化，已保留')
        if len(actual) < len(expected):
            raise EndOfArchivePrefix
        return len(actual)

    def flush(self):
        pass


def write_batch(stream, entries, resolve_source):
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
        for row in entries:
            digest, size = hashlib.sha256(), 0
            with Path(resolve_source(row)).open('rb') as source, archive.open(row['target'], 'w') as member:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    member.write(chunk)
            require(size == row['size'] and digest.hexdigest() == row['sha256'], '打包期间图片变化：' + row['source'])


def verify_partial(path, entries, resolve_source):
    if path.stat().st_size == 0:
        return  # A marked stage may own an empty file created immediately before an exit.
    for row in entries:
        source = Path(resolve_source(row))
        require(source.stat().st_size == row['size'] and sha256(source) == row['sha256'],
                '原确认图片变化，未完成的 ZIP 内容无法核验，已保留：' + str(path))
    with path.open('rb') as existing:
        try:
            write_batch(ArchivePrefix(existing), entries, resolve_source)
        except EndOfArchivePrefix:
            return
        require(not existing.read(1), '未完成的 ZIP 包含额外数据，已保留：' + str(path))



def partial_file_identity(stat):
    # On Windows creation time distinguishes a replaced file even if its ID is reused.
    return [stat.st_dev, stat.st_ino, getattr(stat, 'st_birthtime_ns', None)]


def require_partial_identity(path, expected):
    require(path.is_file() and not path.is_symlink() and path.resolve() == path
            and partial_file_identity(path.lstat()) == expected,
            '临时输出文件身份已变化，已保留：' + str(path))


@contextmanager
def create_partial(path, *, preparation_root=None, record_temporary=None):
    if record_temporary is None:
        with path.open('xb') as stream:
            yield stream, None
        return

    # The canonical path is populated only after its owner is durably recorded.
    with TemporaryDirectory(prefix='.slot-partial-init-', dir=preparation_root) as folder:
        private = Path(folder) / 'unpublished'
        with private.open('xb') as stream:
            owned = partial_file_identity(fstat(stream.fileno()))
        record_temporary(path, owned)
        require_partial_identity(private, owned)
        require(not path.exists() and not path.is_symlink(), '临时输出名已存在：' + str(path))
        if os_name == 'nt':
            private.rename(path)  # Windows rename does not replace an existing file.
        else:
            link(private, path)
            private.unlink()
    require_partial_identity(path, owned)
    with path.open('r+b') as stream:
        require(partial_file_identity(fstat(stream.fileno())) == owned, '临时输出文件身份已变化：' + str(path))
        yield stream, owned


def write_zip(path, entries, resolve_source, *, preparation_root=None, record_temporary=None):
    partial = path.with_suffix('.zip.partial')
    with create_partial(partial, preparation_root=preparation_root, record_temporary=record_temporary) as (output, owned):
        write_batch(AppendOnly(output), entries, resolve_source)
        output.flush()
        fsync(output.fileno())
    verify_zip(partial, entries)
    if owned is not None:
        require_partial_identity(partial, owned)
    require(not path.exists() and not path.is_symlink(), 'ZIP 输出名已存在：' + str(path))
    partial.rename(path)


def verify_image(path, row):
    require(path.stat().st_size == row['size'] and sha256(path) == row['sha256'],
            '已有 ASIN 图片与本批不同，已保留：' + str(path))


def verify_image_partial(path, row, resolve_source):
    source = Path(resolve_source(row))
    verify_image(source, row)
    require(path.stat().st_size <= row['size'], '未完成的 ASIN 图片大小已变化，已保留：' + str(path))
    with path.open('rb') as partial, source.open('rb') as original:
        while chunk := partial.read(1024 * 1024):
            require(chunk == original.read(len(chunk)), '未完成的 ASIN 图片内容已变化，已保留：' + str(path))


def write_image(path, row, resolve_source, *, preparation_root, record_temporary):
    partial = path.with_name(path.name + '.partial')
    with Path(resolve_source(row)).open('rb') as source:
        with create_partial(partial, preparation_root=preparation_root, record_temporary=record_temporary) as (output, owned):
            copyfileobj(source, output, length=1024 * 1024)
            output.flush()
            fsync(output.fileno())
    verify_image(partial, row)
    require_partial_identity(partial, owned)
    require(not path.exists() and not path.is_symlink(), 'ASIN 图片输出名已存在：' + str(path))
    partial.rename(path)


def file_fingerprint(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def direct_children(folder):
    require(folder.is_dir() and folder.resolve() == folder, '目录不是本批的实际目录：' + str(folder))
    children = list(folder.iterdir())
    require(all(path.resolve() == path for path in children), '目录包含外部链接：' + str(folder))
    return children


def verified_delivery(folder, expected):
    actual = {path.name for path in direct_children(folder)}
    require(actual, '已有空目录无法确认归属，不能移动或覆盖')
    require(actual == set(expected), '已有 ZIP 清单与本批不同')
    for name, entries in expected.items():
        verify_zip(folder / name, entries)
    return archive_report(folder, expected)


def archive_report(folder, expected):
    return [{'name': name, 'images': len(entries), 'bytes': (folder / name).stat().st_size,
             'sha256': sha256(folder / name)} for name, entries in expected.items()]


class VerifiedStage:
    payload_directory = None

    def __init__(self, output_root, token, product, entries, resolve_source):
        self.output_root = Path(output_root)
        self.stage = self.output_root / (self.stage_prefix + token)
        self.payload = self.stage / PAYLOAD
        self.resolve_source = resolve_source
        self.token, self.product, self.entries = token, product, entries

    @cached_property
    def owner(self):
        return {'kind': self.stage_kind, 'token': self.token,
                'entries_sha256': hashlib.sha256(json.dumps(self.expected, sort_keys=True).encode()).hexdigest()}

    def _content_path(self, stage):
        payload = stage / PAYLOAD
        return payload / self.payload_directory if self.payload_directory else payload

    def _payload_files(self, stage, children):
        if PAYLOAD not in children:
            return []
        files = direct_children(children[PAYLOAD])
        if self.payload_directory:
            require(not files or [path.name for path in files] == [self.payload_directory],
                    '临时输出目录包含其他文件，已保留：' + str(stage))
            return direct_children(files[0]) if files else []
        return files

    def _inspect(self, stage):
        children = {path.name: path for path in direct_children(stage)}
        marker = children.get(OWNER)
        require(marker and marker.is_file() and load_json(marker) == self.owner,
                '临时输出目录归属无法核验，已保留：' + str(stage))
        require(children.keys() <= {OWNER, PAYLOAD}, '临时输出目录包含其他文件，已保留：' + str(stage))
        inventory = {}
        for path in self._payload_files(stage, children):
            require(path.is_file(), '临时输出目录包含其他文件，已保留：' + str(path))
            fingerprint = file_fingerprint(path)
            if path.name in self.expected:
                self._verify_complete(path, self.expected[path.name])
            else:
                name = path.name.removesuffix('.partial')
                require(name != path.name and name in self.expected,
                        '临时输出目录包含其他文件，已保留：' + str(path))
                self._verify_unfinished(path, self.expected[name])
            require(file_fingerprint(path) == fingerprint, '核验期间临时输出已变化，已保留：' + str(path))
            inventory[path.name] = fingerprint
        return inventory

    def _remove_retired(self, retired, contents):
        paths = {path.name: path for path in direct_children(retired)}
        marker = paths.get(OWNER)
        require(marker and marker.is_file() and load_json(marker) == self.owner,
                '临时输出目录归属无法核验，已保留：' + str(retired))
        payload = retired / PAYLOAD
        content = self._content_path(retired)
        found = {path.name: file_fingerprint(path) for path in self._payload_files(retired, paths)}
        require(paths.keys() <= {OWNER, PAYLOAD} and found == contents,
                '核验期间临时输出目录已变化，已保留：' + str(retired))
        for name in contents:
            (content / name).unlink()
        if self.payload_directory and content.exists():
            content.rmdir()
        if payload.exists():
            payload.rmdir()
        # Keep the owner marker until all potentially large payloads are gone.
        (retired / OWNER).unlink()
        retired.rmdir()

    def reclaim_retired(self):
        for path in cleanup_candidates(self.output_root, self.token, prefix=self.stage_prefix):
            if path != self.stage:
                self._remove_retired(path, self._inspect(path))

    def _retire(self, contents):
        retired = self.stage.with_name(self.stage.name + '-retired-' + uuid.uuid4().hex)
        require(retired.resolve() == retired and not retired.exists(), '清理目录已被占用：' + str(retired))
        self.stage.rename(retired)
        self._remove_retired(retired, contents)

    def discard(self):
        self.reclaim_retired()
        if self.stage.exists() or self.stage.is_symlink():
            self._retire(self._inspect(self.stage))

    def _create(self):
        with TemporaryDirectory(prefix=self.stage.name + '-init-', dir=self.output_root) as directory:
            prepared = Path(directory)
            durable_json(prepared / OWNER, self.owner)
            self._content_path(prepared).mkdir(parents=True)
            require(not self.stage.exists() and not self.stage.is_symlink(), '临时输出目录已被占用：' + str(self.stage))
            prepared.rename(self.stage)

    def _reclaim_or_create(self):
        self.reclaim_retired()
        if self.stage.exists() or self.stage.is_symlink():
            contents = self._inspect(self.stage)
            if contents.keys() == self.expected.keys():
                return True
            self._retire(contents)
        self._create()
        return False

    def publish(self, folder):
        require(self._inspect(self.stage).keys() == self.expected.keys(), '临时输出清单与本批不同，已保留')
        require(folder.resolve() == folder and not folder.is_symlink() and not folder.exists(),
                '本批输出目录已存在，不能覆盖')
        self.payload.rename(folder)


class ArchiveStage(VerifiedStage):
    stage_prefix = '.building-zip-'
    stage_kind = 'glassbox-zip-stage'

    @cached_property
    def expected(self):
        batches = split_entries(self.entries)
        return dict(zip(archive_names(self.product, len(batches)), batches))

    _verify_complete = staticmethod(verify_zip)

    def _verify_unfinished(self, path, entries):
        verify_partial(path, entries, self.resolve_source)

    def build(self):
        if not self._reclaim_or_create():
            for name, entries in self.expected.items():
                write_zip(self.payload / name, entries, self.resolve_source)
        return archive_report(self.payload, self.expected)


class ImageStage(VerifiedStage):
    stage_prefix = '.building-images-'
    stage_kind = 'glassbox-image-stage'
    payload_directory = 'ASIN图片'

    @cached_property
    def expected(self):
        return {row['target']: row for row in self.entries}

    _verify_complete = staticmethod(verify_image)

    def _verify_unfinished(self, path, row):
        verify_image_partial(path, row, self.resolve_source)

    def build(self, copy_verified):
        if not self._reclaim_or_create():
            folder = self._content_path(self.stage)
            for name, row in self.expected.items():
                copy_verified(self.resolve_source(row), folder / name, row)

    def verify_delivery(self, folder):
        children = direct_children(folder)
        require({path.name for path in children} == self.expected.keys(), '已有 ASIN 图片清单与本批不同，已保留')
        for path in children:
            require(path.is_file(), '已有 ASIN 图片目录包含其他文件，已保留：' + str(path))
            self._verify_complete(path, self.expected[path.name])
