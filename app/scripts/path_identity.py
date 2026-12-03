"""File-system identity and containment, including not-yet-created descendants."""
import os
import re
import stat
from pathlib import Path


def _drive_type(anchor):
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(anchor))


def _check_input_drive(path):
    # Reject UNC and device paths lexically. Only pass local volume roots to Win32.
    drive = _ordinary_spelling(path.drive + '\\')
    if (not re.fullmatch(r'[a-z]:\\|\\\\\?\\Volume\{[a-f0-9-]{36}\}\\', drive, re.I)
            or _drive_type(drive) not in (2, 3, 5, 6)):
        from image_zip import InputError
        raise InputError('请选择可读取的本地文件或目录：' + str(path))


def local_input_path(value, *, strict=False):
    path = Path(value)
    if os.name == 'nt':
        # A local directory or leaf link can name a share. Inspect each link
        # itself before following it to collect metadata or enumerate its files.
        def inspect(current, visiting):
            current = current.absolute()
            _check_input_drive(current)
            for part in (*reversed(current.parents), current):
                if part == part.parent:
                    continue
                try:
                    tag = part.lstat().st_reparse_tag
                except (FileNotFoundError, NotADirectoryError):
                    break
                if tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT):
                    if part in visiting:
                        from image_zip import InputError
                        raise InputError('本地图片路径包含循环链接：' + str(part))
                    inspect(part.parent / part.readlink(), visiting | {part})

        inspect(path, set())
    resolved = path.resolve(strict=strict)
    if os.name == 'nt':
        _check_input_drive(resolved)
    return resolved


def location_key(path):
    """Identify an existing object or its missing suffix under the nearest existing parent."""
    current = Path(path)
    suffix = []
    while True:
        try:
            info = current.stat()
        except FileNotFoundError:
            if current != current.parent:
                suffix.append(os.path.normcase(current.name))
                current = current.parent
                continue
        else:
            if info.st_ino:
                return ('file', info.st_dev, info.st_ino, *reversed(suffix))
        # Some volumes expose no file index. Compare the resolved filesystem spelling.
        name = os.path.normcase(str(current.resolve()))
        if os.name == 'nt':
            name = _ordinary_spelling(name)
        return ('path', name, *reversed(suffix))


def path_lineage(path):
    path = Path(path).resolve()
    return tuple(location_key(p) for p in (path, *path.parents))


def inside_any(path, roots):
    ancestry = set(path_lineage(path))
    return any(location_key(Path(root).resolve()) in ancestry for root in roots)


def _ordinary_spelling(value):
    prefix = '\\\\?\\'
    if value.startswith(prefix):
        if value[4:8].upper() == 'UNC\\':
            return '\\\\' + value[8:]
        if len(value) > 6 and value[5:7] == ':\\':
            return value[4:]
    return value


def windows_reserved_component(name):
    """Match CPython 3.13's ntpath reserved-name rules, including on older engines (3.11+)."""
    if name.endswith(('.', ' ')):
        return name not in ('.', '..')
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        return True
    stem = name.partition('.')[0].rstrip(' ').upper()
    return re.fullmatch(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', stem) is not None


def named_path(path):
    """Keep a stable entry name across ordinary and extended Win32 spellings, even after a rename."""
    path = Path(path)
    if os.name != 'nt' or not str(path).startswith('\\\\?\\'):
        return path
    regular = Path(_ordinary_spelling(str(path)))
    if any(part == '..' or windows_reserved_component(part) for part in path.parts[1:]):
        return path  # These entries can have different Win32 and extended-path meanings.
    return regular


def in_namespace_of(path, reference):
    """Use a draft's Win32 spelling for a move, retaining the exact entry name and case."""
    path, reference = Path(path), Path(reference)
    if os.name != 'nt' or path.anchor == reference.anchor:
        return path
    named = named_path(path)
    if not named.is_absolute() or Path(named.anchor) != Path(named_path(reference).anchor):
        return path
    return Path(reference.anchor) / named.relative_to(named.anchor)


def same_named_location(left, right):
    return named_path(left) == named_path(right) and location_key(left) == location_key(right)


def in_named_tree(path, root):
    return named_path(path).is_relative_to(named_path(root))


def windows_spellings(path):
    """Legacy locks hash a resolved path literally, including the optional Win32 namespace."""
    path = Path(path)
    yield path
    if os.name != 'nt':
        return
    value = str(path)
    prefix = '\\\\?\\'
    if value.startswith(prefix):
        other = _ordinary_spelling(value)
        if other == value:
            return
    elif value.startswith('\\\\') and not value.startswith('\\\\.\\'):
        other = prefix + 'UNC\\' + value[2:]
    elif len(value) > 2 and value[1:3] == ':\\':
        other = prefix + value
    else:
        return
    alternate = Path(other)
    if location_key(path) == location_key(alternate):
        yield alternate
