"""Enumerate source files without silently dropping unreadable subdirectories."""

import os
from pathlib import Path
from stat import S_ISREG


def _scan_error(error, path=None):
    location = path or error.filename or '所选目录'
    raise OSError(f'无法完整读取图片目录：{location}。{error}') from error


def legacy_bare_photo_name(name, extensions):
    return not Path(name).suffix and '.' + name.rsplit('.', 1)[-1].lower() in extensions


def recursive_files(root, extensions=None, *, include_other=False, legacy_bare_only=False):
    """Yield files using the standard non-following directory walk."""
    for directory, _, names in os.walk(root, onerror=_scan_error):
        for name in names:
            path = Path(directory) / name
            selected = (legacy_bare_photo_name(name, extensions) if legacy_bare_only
                        else extensions is None or path.suffix.lower() in extensions)
            if not selected and not include_other:
                continue
            try:
                mode = path.stat().st_mode
            except FileNotFoundError as error:
                # Unrelated temporary files may be retired during the walk.
                # A missing picture still makes the selected inventory incomplete.
                if not selected or path.is_symlink():
                    continue
                _scan_error(error, path)
            except OSError as error:
                _scan_error(error, path)
            if S_ISREG(mode):
                yield path
