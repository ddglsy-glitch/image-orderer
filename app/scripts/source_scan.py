"""Enumerate source files without silently dropping unreadable subdirectories."""

import os
import re
import stat
from pathlib import Path
from stat import S_ISREG
from path_identity import local_input_path


def _scan_error(error, path=None):
    location = path or error.filename or '所选目录'
    raise OSError(f'无法完整读取图片目录：{location}。{error}') from error


def legacy_bare_photo_name(name, extensions):
    return not Path(name).suffix and '.' + name.rsplit('.', 1)[-1].lower() in extensions


def _drop_stage(folder, name):
    match = re.fullmatch(r'\.glassbox-drop-([0-9a-f]{32})', name)
    if not match:
        return False
    from root_journal import registered_drop_stage
    return registered_drop_stage(folder.resolve() / name, match[1])


def _descend(folder, name):
    # Junctions are reported as directories even when symlinks are not followed.
    if os.name == 'nt':
        path = folder / name
        try:
            if path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
                return False
        except OSError as error:
            _scan_error(error, path)
    return not _drop_stage(folder, name)


def recursive_files(root, extensions=None, *, include_other=False, legacy_bare_only=False):
    """Inspect entries without following directory links while classifying them."""
    root = Path(root)
    local_input_path(root)
    if _drop_stage(root.parent, root.name):
        return
    remaining = [root]
    while remaining:
        folder = remaining.pop()
        children = []
        try:
            with os.scandir(folder) as entries:
                items = list(entries)
        except OSError as error:
            _scan_error(error, folder)
        for entry in items:
            name = entry.name
            path = folder / name
            selected = (legacy_bare_photo_name(name, extensions) if legacy_bare_only
                        else extensions is None or path.suffix.lower() in extensions)
            try:
                if entry.is_dir(follow_symlinks=False):
                    if _descend(folder, name):
                        children.append(path)
                    continue
                if not selected and not include_other:
                    continue
                if entry.is_symlink():
                    if os.name == 'nt' and path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                        continue
                    mode = local_input_path(path, strict=True).stat().st_mode
                else:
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
        remaining.extend(reversed(children))
