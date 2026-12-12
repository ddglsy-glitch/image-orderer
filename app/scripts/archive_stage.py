"""Verified ZIP publication and restartable cleanup on the output volume."""

from contextlib import contextmanager, nullcontext
import hashlib
import json
import lzma
from functools import cached_property
from os import fstat, fsync, link, name as os_name
from pathlib import Path
from stat import S_ISREG
from shutil import copyfileobj
from tempfile import TemporaryDirectory, mkdtemp
import uuid
import zipfile
import zlib

import image_zip
from image_zip import load_json, require, sha256
from path_identity import local_input_path
from picture_move import open_stable_reader, remove_empty_directory_verified, remove_file_verified
from rename_files import durable_json
from task_journal import file_claim as cleanup_claim


OWNER = '.stage-owner.json'
PAYLOAD = 'payload'
DESCRIPTOR_BYTES = 16  # ZIP32 signature, CRC and compressed/uncompressed sizes.


def output_entry(path):
    """Admit a generated entry before probing or opening its filesystem target."""
    path = Path(path).absolute()
    require(local_input_path(path) == path, '成品路径指向其他位置：' + str(path))
    return path


def cleanup_candidates(output_root, token, *, prefix='.building-zip-'):
    stage = output_entry(Path(output_root) / (prefix + token))
    candidates = [stage] if stage.exists() or stage.is_symlink() else []
    return candidates + [path for suffix in ('-retired-*', '-init-*')
                         for path in stage.parent.glob(stage.name + suffix) if output_entry(path / OWNER).is_file()]


def archive_names(product, count):
    return [f'{product}_ASIN_{index:02d}.zip' for index in range(1, count + 1)]


def split_entries(entries):
    # An append-only ZIP has a deterministic prefix even in the middle of a
    # member. Account for the data descriptor added to every ZIP entry.
    sized = [{**row, 'size': row['size'] + DESCRIPTOR_BYTES, 'row': row} for row in entries]
    return [[item['row'] for item in batch] for batch in image_zip.split_entries(sized)]


def verify_zip(path, entries, *, report=False, stored=True):
    path = output_entry(path)
    size_error = 'ZIP 不存在、已越界或超过大小限制：' + str(path)
    require(path.is_file(), size_error)
    try:
        with _verified_file_reader(path) as (contents, info):
            require(info.st_size < image_zip.MAX_BYTES, size_error)
            with zipfile.ZipFile(contents) as archive:
                require(archive.namelist() == [row['target'] for row in entries], '已有 ZIP 清单与本批不同')
                for row in entries:
                    member = archive.getinfo(row['target'])
                    require(not stored or member.compress_type == zipfile.ZIP_STORED, '已有 ZIP 使用与本批不同的压缩方式')
                    require(member.file_size == row['size'], '已有 ZIP 图片大小已变化')
                    with archive.open(member) as stream:
                        require(hashlib.file_digest(stream, 'sha256').hexdigest() == row['sha256'], '已有 ZIP 图片已变化')
            if report:
                contents.seek(0)
                return {'name': path.name, 'images': len(entries), 'bytes': info.st_size,
                        'sha256': hashlib.file_digest(contents, 'sha256').hexdigest()}
    except (zipfile.BadZipFile, EOFError, RuntimeError, zlib.error, lzma.LZMAError) as exc:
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
    _write_entries(stream, entries, lambda row: image_zip.open_source(resolve_source(row), row))


def _write_entries(stream, entries, open_entry):
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
        for row in entries:
            digest, size = hashlib.sha256(), 0
            with open_entry(row) as source, archive.open(row['target'], 'w') as member:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    member.write(chunk)
            require(size == row['size'] and digest.hexdigest() == row['sha256'], '打包期间图片变化：' + row['source'])


def verify_written_zip(path, entries):
    """Require the exact bytes of a completed append-only output before discarding it."""
    with path.open('rb') as existing, zipfile.ZipFile(path) as archive:
        try:
            _write_entries(ArchivePrefix(existing), entries, lambda row: archive.open(row['target']))
        except EndOfArchivePrefix as exc:
            raise image_zip.InputError('已完成的暂存 ZIP 提前结束，已保留：' + str(path)) from exc
        require(not existing.read(1), '已完成的暂存 ZIP 包含额外数据，已保留：' + str(path))


def verify_partial(path, entries, resolve_source):
    if path.stat().st_size == 0:
        return  # A marked stage may own an empty file created immediately before an exit.
    for row in entries:
        source = Path(resolve_source(row))
        with image_zip.open_source(source, row) as original:
            require(fstat(original.fileno()).st_size == row['size']
                    and hashlib.file_digest(original, 'sha256').hexdigest() == row['sha256'],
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
    require(output_entry(path).is_file() and not path.is_symlink()
            and partial_file_identity(path.lstat()) == expected,
            '临时输出文件身份已变化，已保留：' + str(path))


@contextmanager
def create_partial(path, *, preparation_root=None, record_temporary=None, init_prefix='.slot-partial-init-'):
    output_entry(path)
    if record_temporary is None:
        with path.open('xb') as stream:
            yield stream, None
        return

    # The canonical path is populated only after its owner is durably recorded.
    parent = output_entry(preparation_root) if preparation_root is not None else None
    folder = Path(mkdtemp(prefix=init_prefix, dir=parent))
    folder_id = partial_file_identity(folder.lstat())
    private = folder / 'unpublished'
    owned = None
    try:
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
    finally:
        # Nothing here is required for recovery. Never recursively remove a
        # scratch directory, since it may now contain other files.
        try:
            if local_input_path(folder) == folder and partial_file_identity(folder.lstat()) == folder_id:
                if owned is not None and private.exists():
                    require_partial_identity(private, owned)
                    private.unlink()
                folder.rmdir()
        except (OSError, ValueError):
            pass
    require_partial_identity(path, owned)
    with path.open('r+b') as stream:
        require(partial_file_identity(fstat(stream.fileno())) == owned, '临时输出文件身份已变化：' + str(path))
        yield stream, owned


def write_zip(path, entries, resolve_source, *, preparation_root=None, record_temporary=None):
    output_entry(path)
    partial = path.with_suffix('.zip.partial')
    with create_partial(partial, preparation_root=preparation_root, record_temporary=record_temporary) as (output, owned):
        try:
            write_batch(AppendOnly(output), entries, resolve_source)
        except (OSError, ValueError):
            # ZipFile closes a rejected input with a central directory for the
            # incomplete batch. An empty file on our own handle is retryable.
            output.truncate(0)
            raise
        output.flush()
        fsync(output.fileno())
    verify_zip(partial, entries)
    if owned is not None:
        require_partial_identity(partial, owned)
    require(not output_entry(path).exists() and not path.is_symlink(), 'ZIP 输出名已存在：' + str(path))
    partial.rename(path)


def verify_image(path, row):
    path = local_input_path(path)
    require(path.stat().st_size == row['size'] and sha256(path) == row['sha256'],
            '已有 ASIN 图片与本批不同，已保留：' + str(path))


def matches_image_inventory(saved, observed):
    """Older generation receipts verified content but did not pin individual output files."""
    if not isinstance(saved, dict) or saved.keys() != observed.keys():
        return False
    for name, current in observed.items():
        original = saved[name]
        if isinstance(original, dict) and 'file_id' not in original:
            current = {key: value for key, value in current.items() if key != 'file_id'}
        if original != current:
            return False
    return True


def matches_delivery_receipt(saved, observed, image_key=None):
    if image_key is None:
        return saved == observed
    return (isinstance(saved, dict) and image_key in saved
            and saved == {**observed, image_key: saved[image_key]}
            and matches_image_inventory(saved[image_key], observed[image_key]))


def verify_image_partial(path, row, resolve_source):
    source = Path(resolve_source(row))
    verify_image(source, row)
    require(path.stat().st_size <= row['size'], '未完成的 ASIN 图片大小已变化，已保留：' + str(path))
    with path.open('rb') as partial, image_zip.open_source(source, row) as original:
        while chunk := partial.read(1024 * 1024):
            require(chunk == original.read(len(chunk)), '未完成的 ASIN 图片内容已变化，已保留：' + str(path))


def write_image(path, row, resolve_source, *, preparation_root, record_temporary):
    partial = path.with_name(path.name + '.partial')
    with image_zip.open_source(resolve_source(row), row) as source:
        with create_partial(partial, preparation_root=preparation_root, record_temporary=record_temporary) as (output, owned):
            copyfileobj(source, output, length=1024 * 1024)
            output.flush()
            fsync(output.fileno())
    verify_image(partial, row)
    require_partial_identity(partial, owned)
    require(not output_entry(path).exists() and not path.is_symlink(), 'ASIN 图片输出名已存在：' + str(path))
    partial.rename(path)


def file_fingerprint(path):
    stat = local_input_path(path).stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def _verified_file_reader(path):
    with open_stable_reader(output_entry(path)) as stream:
        info = fstat(stream.fileno())
        fingerprint = file_fingerprint(path)
        error = '核验期间文件已变化，已保留：' + str(path)
        require(S_ISREG(info.st_mode) and local_input_path(path) == path
                and fingerprint[:4] == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns), error)
        yield stream, info
        require(file_fingerprint(path) == fingerprint, error)


def verified_file_receipt(path, verify):
    """Bind a cleanup verifier's approval to the opened file and its exact bytes."""
    with _verified_file_reader(path) as (stream, info):
        verify(path)
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        owned = partial_file_identity(info)
        return {'file_id': owned[:2], 'birthtime_ns': owned[2], 'size': info.st_size, 'sha256': digest}


def direct_children(folder):
    require(local_input_path(folder) == folder and folder.is_dir(), '目录不是本批的实际目录：' + str(folder))
    children = list(folder.iterdir())
    require(all(local_input_path(path) == path for path in children), '目录包含外部链接：' + str(folder))
    return children


def delivery_fingerprint(folder, image_directory=None):
    files = direct_children(folder)
    directories = [partial_file_identity(folder.lstat())]
    if image_directory:
        require([p.name for p in files] == [image_directory], '暂存图片目录内容已变化')
        directories.append(partial_file_identity(files[0].lstat()))
        files = direct_children(files[0])
    return directories, {p.name: file_fingerprint(p) for p in files}


def verified_delivery(folder, expected):
    actual = {path.name for path in direct_children(folder)}
    require(actual, '已有空目录无法确认归属，不能移动或覆盖')
    require(actual == set(expected), '已有 ZIP 清单与本批不同')
    return [verify_zip(folder / name, entries, report=True) for name, entries in expected.items()]


def archive_report(folder, expected):
    report = []
    for name, entries in expected.items():
        path = output_entry(folder / name)
        report.append({'name': name, 'images': len(entries), 'bytes': path.stat().st_size, 'sha256': sha256(path)})
    return report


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
        # Keep hashes comparable to the original content-only stage receipts on retry.
        contents = {name: ([image_zip.content_entry(row) for row in value] if isinstance(value, list)
                           else image_zip.content_entry(value)) for name, value in self.expected.items()}
        return {'kind': self.stage_kind, 'token': self.token,
                'entries_sha256': hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()}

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

    def _verify_payload(self, path, *, removing=False):
        if path.name in self.expected:
            if removing:
                self._verify_removable_output(path, self.expected[path.name])
            else:
                self._verify_complete(path, self.expected[path.name])
        else:
            name = path.name.removesuffix('.partial')
            require(name != path.name and name in self.expected,
                    '临时输出目录包含其他文件，已保留：' + str(path))
            self._verify_unfinished(path, self.expected[name])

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
            self._verify_payload(path)
            require(file_fingerprint(path) == fingerprint, '核验期间临时输出已变化，已保留：' + str(path))
            inventory[path.name] = fingerprint
        return inventory

    def _remove_retired(self, retired, contents):
        paths = {path.name: path for path in direct_children(retired)}
        marker = paths.get(OWNER)
        ownership_error = '临时输出目录归属无法核验，已保留：' + str(retired)
        require(marker and marker.is_file(), ownership_error)
        marker_receipt = verified_file_receipt(marker, lambda path: require(load_json(path) == self.owner, ownership_error))
        payload = retired / PAYLOAD
        content = self._content_path(retired)
        found = {path.name: file_fingerprint(path) for path in self._payload_files(retired, paths)}
        require(paths.keys() <= {OWNER, PAYLOAD} and found == contents,
                '核验期间临时输出目录已变化，已保留：' + str(retired))
        def verify_for_removal(path):
            require(file_fingerprint(path) == contents[path.name], '核验期间临时输出已变化，已保留：' + str(path))
            self._verify_payload(path, removing=True)

        receipts = {name: verified_file_receipt(content / name, verify_for_removal) for name in contents}
        directories = [content] if self.payload_directory and content.exists() else []
        if payload.exists():
            directories.append(payload)
        directory_ids = [(path, partial_file_identity(path.lstat())[:2]) for path in [*directories, retired]]
        for name, receipt in receipts.items():
            remove_file_verified(content / name, receipt)
        for path, file_id in directory_ids[:-1]:
            remove_empty_directory_verified(path, file_id)
        # Keep the owner marker until all potentially large payloads are gone.
        remove_file_verified(marker, marker_receipt)
        remove_empty_directory_verified(*directory_ids[-1])

    def reclaim_retired(self):
        for path in cleanup_candidates(self.output_root, self.token, prefix=self.stage_prefix):
            if path != self.stage:
                self._remove_retired(path, self._inspect(path))

    def _retire(self, contents):
        retired = self.stage.with_name(self.stage.name + '-retired-' + uuid.uuid4().hex)
        require(not output_entry(retired).exists(), '清理目录已被占用：' + str(retired))
        self.stage.rename(retired)
        self._remove_retired(retired, contents)

    def discard(self):
        self.reclaim_retired()
        if output_entry(self.stage).exists() or self.stage.is_symlink():
            self._retire(self._inspect(self.stage))

    def _create(self):
        with TemporaryDirectory(prefix=self.stage.name + '-init-', dir=self.output_root) as directory:
            prepared = Path(directory)
            durable_json(prepared / OWNER, self.owner)
            self._content_path(prepared).mkdir(parents=True)
            require(not output_entry(self.stage).exists() and not self.stage.is_symlink(), '临时输出目录已被占用：' + str(self.stage))
            prepared.rename(self.stage)

    def _reclaim_or_create(self):
        self.reclaim_retired()
        if output_entry(self.stage).exists() or self.stage.is_symlink():
            contents = self._inspect(self.stage)
            if contents.keys() == self.expected.keys():
                return True
            self._retire(contents)
        self._create()
        return False

    def publish(self, folder, *, publication=nullcontext, packages=None):
        # Hash large files before taking the workspace-wide draft evidence lock.
        approved = delivery_fingerprint(self.payload, self.payload_directory)
        require(self._inspect(self.stage).keys() == self.expected.keys(), '临时输出清单与本批不同，已保留')
        require(local_input_path(folder) == folder and not folder.is_symlink() and not folder.exists(),
                '本批输出目录已存在，不能覆盖')
        if packages is not None:
            require(archive_report(self.payload, self.expected) == packages, '暂存 ZIP 与本次交付回执不同，已保留')
        with publication():
            require(delivery_fingerprint(self.payload, self.payload_directory) == approved,
                    '发布期间暂存成品已变化，已保留')
            self.payload.rename(folder)


class ArchiveStage(VerifiedStage):
    stage_prefix = '.building-zip-'
    stage_kind = 'glassbox-zip-stage'

    @cached_property
    def expected(self):
        batches = split_entries(self.entries)
        return dict(zip(archive_names(self.product, len(batches)), batches))

    _verify_complete = staticmethod(verify_zip)
    _verify_removable_output = staticmethod(verify_written_zip)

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

    _verify_complete = _verify_removable_output = staticmethod(verify_image)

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
