"""Verified ZIP publication and restartable cleanup on the output volume."""

from contextlib import contextmanager
from errno import EACCES, EAGAIN, EDEADLK
import hashlib
import json
from functools import cached_property
from os import fsync, name as os_name
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid
import zipfile

import image_zip
from image_zip import load_json, require, sha256
from rename_files import durable_json


OWNER = '.stage-owner.json'
PAYLOAD = 'payload'
DESCRIPTOR_BYTES = 16  # ZIP32 signature, CRC and compressed/uncompressed sizes.


@contextmanager
def cleanup_claim(path):
    """A second process can read the finished task without running its cleanup."""
    with path.open('a+b') as stream:
        try:
            if os_name == 'nt':
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {EACCES, EAGAIN, EDEADLK}:
                raise
            yield False
            return
        yield True  # Closing the handle releases the claim, including on process death.


def cleanup_candidates(output_root, token):
    stage = Path(output_root) / ('.building-zip-' + token)
    candidates = [stage] if stage.exists() or stage.is_symlink() else []
    return candidates + [path for path in stage.parent.glob(stage.name + '-retired-*') if (path / OWNER).is_file()]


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


class ArchiveStage:
    def __init__(self, output_root, token, product, entries, resolve_source):
        self.output_root = Path(output_root)
        self.stage = self.output_root / ('.building-zip-' + token)
        self.payload = self.stage / PAYLOAD
        self.resolve_source = resolve_source
        self.token, self.product, self.entries = token, product, entries

    @cached_property
    def expected(self):
        batches = split_entries(self.entries)
        return dict(zip(archive_names(self.product, len(batches)), batches))

    @cached_property
    def owner(self):
        return {'kind': 'glassbox-zip-stage', 'token': self.token,
                'entries_sha256': hashlib.sha256(json.dumps(self.expected, sort_keys=True).encode()).hexdigest()}

    def _inspect(self, stage):
        children = {path.name: path for path in direct_children(stage)}
        marker = children.get(OWNER)
        require(marker and marker.is_file() and load_json(marker) == self.owner, '临时 ZIP 目录归属无法核验，已保留：' + str(stage))
        require(children.keys() <= {OWNER, PAYLOAD}, '临时 ZIP 目录包含其他文件，已保留：' + str(stage))
        contents = direct_children(children[PAYLOAD]) if PAYLOAD in children else []
        inventory = {}
        for path in contents:
            require(path.is_file(), '临时 ZIP 目录包含其他文件，已保留：' + str(path))
            fingerprint = self._fingerprint(path)
            if path.name in self.expected:
                verify_zip(path, self.expected[path.name])
            else:
                name = path.name.removesuffix('.partial')
                require(name != path.name and name in self.expected, '临时 ZIP 目录包含其他文件，已保留：' + str(path))
                verify_partial(path, self.expected[name], self.resolve_source)
            require(self._fingerprint(path) == fingerprint, '核验期间临时 ZIP 已变化，已保留：' + str(path))
            inventory[path.name] = fingerprint
        return inventory

    @staticmethod
    def _fingerprint(path):
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _remove_retired(self, retired, contents):
        paths = {path.name: path for path in direct_children(retired)}
        marker = paths.get(OWNER)
        require(marker and marker.is_file() and load_json(marker) == self.owner, '临时 ZIP 目录归属无法核验，已保留：' + str(retired))
        payload = retired / PAYLOAD
        found = {path.name: self._fingerprint(path) for path in direct_children(payload)} if PAYLOAD in paths else {}
        require(paths.keys() <= {OWNER, PAYLOAD} and found == contents,
                '核验期间临时 ZIP 目录已变化，已保留：' + str(retired))
        for name in contents:
            (payload / name).unlink()
        if payload.exists():
            payload.rmdir()
        # Keep the owner marker until all potentially large payloads are gone.
        (retired / OWNER).unlink()
        retired.rmdir()

    def reclaim_retired(self):
        for retired in self.stage.parent.glob(self.stage.name + '-retired-*'):
            if (retired / OWNER).is_file():
                self._remove_retired(retired, self._inspect(retired))

    def _retire(self, contents):
        retired = self.stage.with_name(self.stage.name + '-retired-' + uuid.uuid4().hex)
        require(retired.resolve() == retired and not retired.exists(), '清理目录已被占用：' + str(retired))
        self.stage.rename(retired)
        self._remove_retired(retired, contents)

    def discard(self):
        self.reclaim_retired()
        if self.stage.exists():
            self._retire(self._inspect(self.stage))

    def _create(self):
        with TemporaryDirectory(prefix=self.stage.name + '-init-', dir=self.output_root) as directory:
            prepared = Path(directory) / 'stage'
            (prepared / PAYLOAD).mkdir(parents=True)
            durable_json(prepared / OWNER, self.owner)
            require(not self.stage.exists(), '临时 ZIP 目录已被占用：' + str(self.stage))
            prepared.rename(self.stage)

    def build(self):
        self.reclaim_retired()
        if self.stage.exists():
            contents = self._inspect(self.stage)
            if contents.keys() == self.expected.keys():
                return archive_report(self.payload, self.expected)
            self._retire(contents)
        self._create()
        for name, entries in self.expected.items():
            final = self.payload / name
            partial = final.with_suffix('.zip.partial')
            with partial.open('xb') as output:
                write_batch(AppendOnly(output), entries, self.resolve_source)
                output.flush()
                fsync(output.fileno())
            verify_zip(partial, entries)
            partial.rename(final)
        return archive_report(self.payload, self.expected)

    def publish(self, folder):
        require(self._inspect(self.stage).keys() == self.expected.keys(), '临时 ZIP 清单与本批不同，已保留')
        require(folder.resolve() == folder and not folder.exists(), '本批输出目录已存在，不能覆盖')
        self.payload.rename(folder)
