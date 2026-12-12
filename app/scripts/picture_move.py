"""Move an approved original using its recorded identity and contents."""

from contextlib import contextmanager, nullcontext
import hashlib
import os
from stat import S_ISDIR, S_ISREG
from tempfile import mkdtemp
from pathlib import Path

from image_zip import require
from path_identity import local_input_path


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes
    import msvcrt

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    CREATE_NEW = 1
    DELETE = 0x00010000
    FILE_SHARE_READ = 1
    FILE_SHARE_WRITE = 2
    FILE_READ_ATTRIBUTES = 0x0080
    FILE_TRAVERSE = 0x0020
    OPEN_EXISTING = 3
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_RENAME_INFO_CLASS = 3
    FILE_DISPOSITION_INFO_CLASS = 4
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class FileRenameInfo(ctypes.Structure):
        _fields_ = [('Flags', wintypes.DWORD), ('RootDirectory', wintypes.HANDLE),
                    ('FileNameLength', wintypes.DWORD), ('FileName', wintypes.WCHAR * 1)]

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _open_file = _kernel.CreateFileW
    _open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _open_file.restype = wintypes.HANDLE
    _close = _kernel.CloseHandle
    _close.argtypes = [wintypes.HANDLE]
    _close.restype = wintypes.BOOL
    _set_file_info = _kernel.SetFileInformationByHandle
    _set_file_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _set_file_info.restype = wintypes.BOOL
    _get_volume_info = _kernel.GetVolumeInformationByHandleW
    _get_volume_info.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD,
                                 wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD]
    _get_volume_info.restype = wintypes.BOOL


def _require_verified(stream, source, entry):
    info = os.fstat(stream.fileno())
    message = '图片缺失或已改动，已停止移动：' + str(source)
    require(S_ISREG(info.st_mode) and [info.st_dev, info.st_ino] == entry['file_id']
            and info.st_size == entry['size']
            and ('birthtime_ns' not in entry or getattr(info, 'st_birthtime_ns', None) == entry['birthtime_ns']),
            message)
    require(hashlib.file_digest(stream, 'sha256').hexdigest() == entry['sha256'], message)
    return info


def _extended_path(path):
    name = str(path)
    if name.startswith('\\\\?\\'):
        return name
    if name.startswith('\\\\'):
        return '\\\\?\\UNC\\' + name[2:]
    return '\\\\?\\' + name


def _windows_error(source, destination):
    error = ctypes.WinError(ctypes.get_last_error())
    return OSError(error.errno, error.strerror, str(source), error.winerror, str(destination))


@contextmanager
def _windows_handle(source, *, directory=False, read_only=False, create=False):
    flags = FILE_FLAG_OPEN_REPARSE_POINT | (FILE_FLAG_BACKUP_SEMANTICS if directory else 0)
    access = GENERIC_READ if read_only else GENERIC_READ | DELETE
    share = FILE_SHARE_READ
    if directory and read_only:
        # Attribute-only opens do not participate in Windows share checks.
        access, share = FILE_READ_ATTRIBUTES | FILE_TRAVERSE, FILE_SHARE_READ | FILE_SHARE_WRITE
    if create:
        access = GENERIC_READ | GENERIC_WRITE
    handle = _open_file(_extended_path(source), access, share,
                        None, CREATE_NEW if create else OPEN_EXISTING, flags, None)
    if handle == INVALID_HANDLE_VALUE:
        raise _windows_error(source, source)
    try:
        fd = msvcrt.open_osfhandle(handle, (os.O_RDWR if create else os.O_RDONLY) | os.O_BINARY)
    except OSError:
        _close(handle)
        raise
    # The descriptor owns the Windows handle. Deny writes and deletion so the
    # same file stays available for hashing and the kernel's non-replacing move.
    try:
        yield handle, fd
    finally:
        os.close(fd)


def require_stable_picture_volume(path):
    """Only move originals on volumes where the journal can find them after a rename."""
    if os.name != 'nt':
        return
    source = local_input_path(path, strict=True)
    filesystem = ctypes.create_unicode_buffer(261)
    with _windows_handle(source, read_only=True) as (handle, _):
        require(_get_volume_info(handle, None, 0, None, None, None, filesystem, len(filesystem)),
                '无法确认原图所在卷的文件系统：' + str(path))
    require(filesystem.value.upper() in {'NTFS', 'REFS'},
            f'原图所在卷的文件系统（{filesystem.value}）无法保证改名后的文件身份，请先复制原图到 NTFS 或 ReFS 卷：{path}')


@contextmanager
def open_new_writer(path):
    """Create a new file and exclude other writers through the final content receipt on Windows."""
    if os.name == 'nt':
        with _windows_handle(path, create=True) as (_, fd), os.fdopen(fd, 'w+b', closefd=False) as stream:
            yield stream
    else:
        with path.open('x+b') as stream:
            yield stream


@contextmanager
def open_stable_reader(path):
    """Hold the original open without requesting write or delete access."""
    if os.name == 'nt':
        with _windows_handle(path, read_only=True) as (_, fd), os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream
    else:
        with path.open('rb') as stream:
            yield stream


@contextmanager
def _mutable_windows_file(source):
    with _windows_handle(source) as (handle, fd), os.fdopen(fd, 'rb', closefd=False) as stream:
        yield handle, stream


def _move_windows(source, destination, entry):
    parent = local_input_path(destination.parent, strict=True)
    directory = parent.stat()
    changed = '目标目录已变化，已停止移动'
    with (hold_directory(parent, [directory.st_dev, directory.st_ino], changed),
          _mutable_windows_file(source) as (handle, stream)):
        _require_verified(stream, source, entry)
        require(local_input_path(destination.parent, strict=True) == parent, changed + '：' + str(destination.parent))
        # Rename through the held physical directory, even for an admitted in-scope alias.
        encoded = _extended_path(parent / destination.name).encode('utf-16-le')
        offset = FileRenameInfo.FileName.offset
        buffer = ctypes.create_string_buffer(max(ctypes.sizeof(FileRenameInfo), offset + len(encoded) + 2))
        FileRenameInfo.from_buffer(buffer).FileNameLength = len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
        if not _set_file_info(handle, FILE_RENAME_INFO_CLASS, buffer, len(buffer)):
            raise _windows_error(source, destination)


def move_picture_verified(source, destination, entry):
    if os.name == 'nt':
        _move_windows(source, destination, entry)
        return
    with source.open('rb') as stream:
        info = _require_verified(stream, source, entry)
        require(not (destination.exists() or destination.is_symlink()), '目标名称已被占用：' + str(destination))
        current = source.lstat()
        require(S_ISREG(current.st_mode) and os.path.samestat(info, current)
                and (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                == (current.st_size, current.st_mtime_ns, current.st_ctime_ns),
                '图片缺失或已改动，已停止移动：' + str(source))
        source.rename(destination)


def _delete_windows_handle(handle, path):
    delete = ctypes.c_ubyte(1)
    if not _set_file_info(handle, FILE_DISPOSITION_INFO_CLASS, ctypes.byref(delete), ctypes.sizeof(delete)):
        raise _windows_error(path, path)


@contextmanager
def hold_directory(path, file_id, message='合并保存位置已变化，请重新预览'):
    """Keep a Windows directory from being renamed while writing to its children."""
    lease = _windows_handle(path, directory=True, read_only=True) if os.name == 'nt' else nullcontext()
    with lease as opened:
        info = os.fstat(opened[1]) if opened else path.lstat()
        require(path.resolve() == path and S_ISDIR(info.st_mode) and [info.st_dev, info.st_ino] == file_id,
                message + '：' + str(path))
        yield


def remove_empty_directory_verified(path, file_id):
    if os.name == 'nt':
        with _windows_handle(path, directory=True) as (handle, fd):
            info = os.fstat(fd)
            require(S_ISDIR(info.st_mode) and [info.st_dev, info.st_ino] == file_id, '待清理目录已变化')
            _delete_windows_handle(handle, path)
    else:
        info = path.lstat()
        require(S_ISDIR(info.st_mode) and [info.st_dev, info.st_ino] == file_id, '待清理目录已变化')
        path.rmdir()


def remove_file_verified(path, entry):
    """Remove only the regular file whose identity and bytes were recorded."""
    if os.name == 'nt':
        with _mutable_windows_file(path) as (handle, stream):
            _require_verified(stream, path, entry)
            _delete_windows_handle(handle, path)
        return
    # POSIX has no conditional unlink-by-inode. Move the name to a private
    # directory, then verify the object there before unlinking it.
    with path.open('rb') as original:
        _require_verified(original, path, entry)
    scratch = Path(mkdtemp(prefix='.owned-file-', dir=path.parent))
    held = scratch / path.name
    try:
        path.rename(held)
        try:
            with held.open('rb') as actual:
                info = _require_verified(actual, held, entry)
                require(os.path.samestat(info, held.lstat()), '文件路径已变化：' + str(path))
        except (OSError, ValueError):
            # Restore without replacing anything that has since acquired the name.
            try:
                os.link(held, path, follow_symlinks=False)
            except OSError as exc:
                raise OSError('文件已变化，原内容已保留在：' + str(held)) from exc
            held.unlink()
            raise
        held.unlink()
    finally:
        if not held.exists() and not held.is_symlink():
            scratch.rmdir()


def locate_transaction_pictures(entries, locate, preflight, *, restore=None):
    locations, errors = [], []
    for entry in entries:
        try:
            current = locate(entry)
        except (OSError, ValueError) as exc:
            if restore is None:
                raise
            errors.append(exc)
        else:
            locations.append((entry, current))
    if not errors:
        try:
            preflight(locations)
        except (OSError, ValueError) as exc:
            if restore is None:
                raise
            errors.append(exc)
    if errors:
        # An interrupted batch can still return other verified originals to
        # free names. Keep the unresolved journal until every original is found.
        for entry, current in locations:
            try:
                restore(entry, current)
            except (OSError, ValueError):
                pass
        raise errors[0]
    return locations
