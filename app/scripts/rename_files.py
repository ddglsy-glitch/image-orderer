"""Small, journaled, same-directory rename batches and exact batch undo."""
from __future__ import annotations

import copy
import csv_export
import hashlib
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path, PurePosixPath
from stat import S_ISLNK
from tempfile import mkdtemp, mkstemp

from image_zip import (PHOTO_EXT, REPORT_EXT, JSON_IO_LOCK, InputError, color_key, legacy_inventory_only, load_json, require, safe_source,
                       sha256, validate_order, verify_v2_positions, write_json)
from image_validation import require_image
from path_identity import local_input_path, windows_reserved_component
from project_paths import require_private_output
from picture_move import (locate_transaction_pictures, move_picture_verified, remove_empty_directory_verified,
                          remove_file_verified, require_stable_picture_volume)
from task_journal import ORIGINAL_FILE_JOURNALS, is_batch_task, require_recovered_sources, transaction
from root_journal import (register_rename_recovery, reserve_pending_rename, state_directory, track_rename,
                          transaction as source_transaction)
from source_scan import recursive_files


WORKSPACE_RECORD_ENTRIES = {
    "catalog-current.json", "color-hints-v33.json", "preferences-v31.json",
    "catalogs", "desktop-resume", "drop-imports-v34", "drop-previews-v34", "prep-previews-v33", "prep-tasks-v33",
    "previews-v3", "report-previews-v31", "sessions-selected-v34", "sessions-v3", "tasks",
}


def durable_json(path, value):
    if is_batch_task(path):
        with transaction(path):
            return _durable_json(path, value)
    if path.name in ORIGINAL_FILE_JOURNALS:
        with reserve_pending_rename(path, value):
            _durable_json(path, value)
        track_rename(path, value)
    else:
        _durable_json(path, value)


def _file_receipt(stream):
    stream.seek(0)
    info = os.fstat(stream.fileno())
    return {'file_id': [info.st_dev, info.st_ino], 'size': info.st_size,
            'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}


def _publish_new(source, target, receipt):
    if os.name == 'nt':
        move_picture_verified(source, target, receipt)
    else:
        with source.open('rb') as stream:
            require(_file_receipt(stream) == receipt, '发布文件已变化：' + str(source))
        os.link(source, target, follow_symlinks=False)
        remove_file_verified(source, receipt)


def _export_marker(target):
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(target)))).hexdigest()
    return state_directory() / 'pending-exports-v1' / (key + '.json')


def _directory_id(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _output_receipt(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if path.is_symlink() or not path.is_file():
        return {}  # Occupied by something other than a regular file.
    with path.open('rb') as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), '导出文件已变化：' + str(path))
        return _file_receipt(stream)


def _recover_export(target, approved_digest):
    marker = _export_marker(target)
    if not marker.is_file():
        return None
    record = load_json(marker)
    require(isinstance(record, dict) and record.get('version') == 1 and Path(record['target']) == target
            and record['parent_id'] == _directory_id(target.parent), '导出恢复目录已变化：' + str(target))
    folder_name, stage_name = record['folder'], record['stage']
    require(re.fullmatch(r'\.previous-export-[\w-]+', folder_name)
            and re.fullmatch(r'\.(?:json|page)-[\w-]+\.writing', stage_name), '导出恢复文件名不正确')
    folder, stage = target.parent / folder_name, target.parent / stage_name
    backup = folder / target.name
    previous, new = record['previous'], record['new']
    if os.path.lexists(folder):
        require(folder.resolve() == folder and folder.is_dir() and _directory_id(folder) == record['folder_id'],
                '先前导出所在目录已变化：' + str(folder))
    saved, current = _output_receipt(backup), _output_receipt(target)
    require(saved is None or saved == previous, '先前导出备份已变化：' + str(backup))
    require(current in (previous, new) or current is None and saved == previous,
            f'导出位置已变化：{target}。请核对现有文件并移至其他位置，再重试。先前文件位置：{backup}')
    # Check ownership before another export can retire or restore a pending draft.
    for candidate, receipt in ((target, current), (backup, saved), (stage, new)):
        if receipt is not None and os.path.lexists(candidate):
            require(candidate.is_file() and not candidate.is_symlink(), '导出恢复文件已变化：' + str(candidate))
            with candidate.open('rb') as stream:
                require(approved_digest(stream) == receipt['sha256'],
                        '已有导出属于其他任务或内容已变化，已保留：' + str(candidate))
    if current is None and saved == previous:
        _publish_new(backup, target, previous)
        current, saved = previous, None
    if saved is not None:
        remove_file_verified(backup, previous)
    if os.path.lexists(stage):
        remove_file_verified(stage, new)
    if os.path.lexists(folder):
        remove_empty_directory_verified(folder, record['folder_id'])
    marker.unlink()
    return current


def _publish_approved_output(source, target, receipt, previous):
    if previous is None:
        _publish_new(source, target, receipt)
        return
    folder = Path(mkdtemp(prefix='.previous-export-', dir=target.parent))
    folder_id = _directory_id(folder)
    backup = folder / target.name
    marker = _export_marker(target)
    registered = False
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        _durable_json(marker, {'version': 1, 'target': str(target), 'parent_id': _directory_id(target.parent),
                               'folder': folder.name, 'folder_id': folder_id, 'stage': source.name,
                               'previous': previous, 'new': receipt}, replacing=False)
        registered = True
        # Retire exactly the approved file without replacing any other name.
        # The public name is then claimed with a non-replacing operation.
        try:
            move_picture_verified(target, backup, previous)
        except (FileNotFoundError, InputError) as exc:
            raise InputError('导出目标已变化，现有文件已保留：' + str(target)) from exc
        if os.name != 'nt':
            with backup.open('rb') as held:
                actual = _file_receipt(held)
            if actual != previous:
                try:
                    _publish_new(backup, target, actual)
                except (OSError, ValueError) as exc:
                    raise InputError('导出目标已变化，先前文件已保留在：' + str(backup)) from exc
                raise InputError('导出目标已变化，现有文件已保留：' + str(target))
        try:
            _publish_new(source, target, receipt)
        except (OSError, ValueError) as exc:
            try:
                _publish_new(backup, target, previous)
            except (OSError, ValueError) as restore:
                raise InputError(f'导出位置已变化，现有文件已保留，先前文件位于 {backup}。{restore}') from exc
            raise
        try:
            remove_file_verified(backup, previous)
        except (OSError, ValueError) as exc:
            raise InputError(f'新文件已发布，旧文件备份已保留在 {backup}。{exc}') from exc
    finally:
        try:
            remove_empty_directory_verified(folder, folder_id)
        except (OSError, ValueError):
            pass  # A retained file or a new occupant must remain available.
        if registered and not os.path.lexists(backup):
            marker.unlink()


@contextmanager
def protect_output(path, action, *, workspace, approved_digest):
    target = Path(path).absolute()
    local_input_path(target)
    with source_transaction(target.parent):
        resolved = target.resolve()
        suffixes = {target.suffix.lower(), resolved.suffix.lower()}
        existing = target.exists() or target.is_symlink()
        if existing:
            require(suffixes.isdisjoint(PHOTO_EXT), f"{action}不能覆盖已有图片：{target}")
        workspace = Path(workspace).resolve()
        for location in (target, resolved):
            if location.is_relative_to(workspace):
                parts = location.relative_to(workspace).parts
                require(not parts or os.path.normcase(parts[0]) not in WORKSPACE_RECORD_ENTRIES,
                        f"{action}不能覆盖工作区内部记录：{target}")
        recovered = _recover_export(target.parent.resolve() / target.name, approved_digest)
        existing = target.exists() or target.is_symlink()
        if recovered is not None:
            require(suffixes.isdisjoint(PHOTO_EXT), f"{action}不能覆盖已有图片：{target}")
        previous = None
        if existing and not target.is_symlink() and target.is_file():
            with target.open('rb') as stream:
                before = os.fstat(stream.fileno())
                digest = approved_digest(stream)
                if digest is not None:
                    after = os.fstat(stream.fileno())
                    previous = {'file_id': [after.st_dev, after.st_ino], 'size': after.st_size, 'sha256': digest}
                    require((before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                            (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                            '读取期间导出文件已变化：' + str(target))
        if recovered is not None:
            require(previous == recovered, '重试期间导出目标已变化：' + str(target))
        if existing and previous is None:
            if suffixes & REPORT_EXT:
                description = '商品报告'
            elif '.zip' in suffixes:
                description = ' ZIP 文件'
            elif '.json' in suffixes:
                description = ' JSON 文件'
            else:
                description = '文件'
            raise InputError(f'{action}不能覆盖已有{description}，请选择新的输出路径：{target}')
        parent = resolved.parent
        parent_info = parent.stat()

        def publish(temporary, receipt):
            require(target.parent.resolve() == parent and os.path.samestat(parent.stat(), parent_info),
                    '导出目录位置已变化：' + str(target.parent))
            _publish_approved_output(temporary, resolved, receipt, previous)

        yield resolved, publish


def export_draft(sessions, session_id, path):
    require_private_output(local_input_path(path), '草稿', '.image-orderer-draft.json')
    with sessions.lock, protect_output(path, "导出草稿", workspace=sessions.workspace,
                                       approved_digest=lambda stream: _exported_draft_digest(stream, session_id)) as (target, publish):
        require_private_output(target, '草稿', '.image-orderer-draft.json')
        value = sessions.export(sessions.load(session_id))
        _durable_json(target, value, publish=publish)
        return value


def _exported_draft_digest(stream, session_id):
    prefix = stream.read(64)
    if not prefix.removeprefix(b'\xef\xbb\xbf').lstrip().startswith(b'{'):
        return None
    data = prefix + stream.read()
    try:
        value = json.loads(data)
    except ValueError:
        return None
    if (isinstance(value, dict) and value.get('format') == 'glassbox-image-order'
            and value.get('kind') == 'draft' and isinstance(session_id, str) and value.get('task_id') == session_id
            and isinstance(value.get('files'), list)):
        return hashlib.sha256(data).hexdigest()
    return None


def _durable_json(path, value, *, replacing=True, previous=None, publish=None):
    with JSON_IO_LOCK, atomic_text_writer(path, prefix='.json-', replacing=replacing, publish=publish) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        if previous is not None:
            require(not path.is_symlink() and load_json(path) == previous,
                    "清单在保存前发生变化，已保留现有文件")


def create_owned_json(path, value):
    """Publish a complete new file and return the identity and digest of that very file."""
    def publish(temporary, receipt):
        _publish_new(temporary, path, receipt)
        published.update(receipt)

    published = {}
    _durable_json(path, value, publish=publish)
    return published


@contextmanager
def atomic_text_writer(path, *, prefix, replacing=True, publish=None, encoding="utf-8", newline=None):
    fd, temporary_name = mkstemp(dir=path.parent, prefix=prefix, suffix='.writing')
    temporary = Path(temporary_name)
    receipt = None
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as stream:
            try:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())
            finally:
                if publish is not None:
                    stream.flush()
                    with os.fdopen(os.dup(stream.fileno()), 'rb') as contents:
                        receipt = _file_receipt(contents)
        for attempt in range(8):
            try:
                if publish is not None:
                    publish(temporary, receipt)
                elif replacing:
                    temporary.replace(path)
                elif os.name == 'nt':
                    temporary.rename(path)
                else:
                    path.hardlink_to(temporary)
                break
            except PermissionError as exc:
                if os.name != 'nt' or getattr(exc, 'winerror', None) not in {5, 32} or attempt == 7:
                    raise
                time.sleep(.025 * (attempt + 1))
    finally:
        if publish is None:
            temporary.unlink(missing_ok=True)
        elif receipt is not None and temporary.exists():
            remove_file_verified(temporary, receipt)


def valid_name(name):
    require(isinstance(name, str) and name and name not in {".", ".."} and name == name.strip(), f"非法文件名：{name!r}")
    require(not windows_reserved_component(name), f"非法文件名（Windows 保留文件名）：{name!r}")
    require(len(name.encode("utf-16-le")) // 2 <= 255, f"文件名过长：{name}")


def require_movable_picture(path):
    # A leaf symlink is moved as a link, even though the inventory hashes its target.
    require(not S_ISLNK(path.lstat().st_mode), f"不能移动图片符号链接，请选原文件：{path}")
    require_stable_picture_volume(path)


def inventory(root, manifest):
    root = local_input_path(root)
    require(root.is_dir() and manifest.get("folder_name") == root.name, "源图片目录与清单不一致")
    require(manifest.get("kind") == "confirmed", "必须提供预览确认后导出的清单，不能使用草稿")
    require(manifest.get("format") == "glassbox-image-order" and manifest.get("format_version") == 2,
            "改名需要新版确认清单")
    inventory_only = legacy_inventory_only(root, manifest)
    files = {}
    for row in manifest.get("files", []):
        path = safe_source(root, row.get("path"))
        require(row["path"] not in files, f"文件重复或内容变化：{row['path']}")
        # legacy_inventory_only already checked the identity and bytes of its retained rows.
        if row["path"] not in inventory_only:
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                require("file_id" not in row or row["file_id"] == [info.st_dev, info.st_ino],
                        f"确认清单中的原图身份已变化：{row['path']}")
                require(info.st_size == row.get("size") and hashlib.file_digest(stream, "sha256").hexdigest() == row.get("sha256"),
                        f"文件重复或内容变化：{row['path']}")
                require(os.path.samestat(info, path.stat()), f"确认清单中的原图身份已变化：{row['path']}")
        files[row["path"]] = row
    require(files, "没有源图片")
    current = {p.relative_to(root).as_posix() for p in recursive_files(root, PHOTO_EXT)}
    require(current == set(files) - inventory_only, "源图片目录的清单已变化，请重新读取图片")
    return root, files


def declared_renames(root, manifest, *, verify_files):
    rows = manifest.get("renames")
    require(isinstance(rows, list) and rows, "没有重命名项目")
    if manifest.get("operation") == "order-and-rename":
        _, files, _ = validate_order(root, manifest, verify_files=verify_files)
        marked = {}
        positions = set()
        for group in manifest.get("groups", []):
            require(group.get("confirmed") is True, "标记尚未确认")
            label = group.get("label")
            valid_name(label)
            for relative in group.get("order", []):
                if verify_files:
                    require_image(files[relative]["source"])
                slot = group.get("slots", {}).get(relative)
                require(slot == "MAIN" or isinstance(slot, str) and re.fullmatch(r"PT(?:0[1-9]|[1-9][0-9])", slot), "无效图片位置")
                require((color_key(label), slot) not in positions, f"同色位置重复：{label} {slot}")
                positions.add((color_key(label), slot))
                n = 1 if slot == "MAIN" else int(slot[2:]) + 1
                marked[relative] = (label, n)
        verify_v2_positions(manifest, marked)
    else:
        require(manifest.get("operation") == "rename-only", "未知改名操作")
    return rows


def check_plan(root, manifest):
    root, files = inventory(root, manifest)
    entries, sources, targets, identities = [], set(), set(), set()
    for row in declared_renames(root, manifest, verify_files=True):
        old, new = row.get("source"), row.get("target")
        require(old in files and old not in sources and isinstance(new, str), f"重复或不存在的源图：{old}")
        require(PurePosixPath(old).parent == PurePosixPath(new).parent, "重命名不能移动图片目录")
        valid_name(PurePosixPath(new).name)
        require(PurePosixPath(old).suffix == PurePosixPath(new).suffix, "重命名必须保留原扩展名")
        require(new.casefold() not in targets, f"多个图片重名：{new}")
        targets.add(new.casefold())
        sources.add(old)
        path = safe_source(root, old)
        if old != new:
            require_movable_picture(path)
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        require("file_id" not in files[old] or files[old]["file_id"] == list(identity), f"确认清单中的原图身份已变化：{old}")
        require(identity not in identities, "多个源路径指向同一文件，无法安全批量改名")
        identities.add(identity)
        entries.append({"old": old, "new": new, "sha256": files[old]["sha256"], "size": files[old]["size"],
                        "file_id": list(identity), "temporary": None})
    parents = {(root / row["new"]).parent for row in entries}
    for parent in parents:
        for occupant in parent.iterdir():
            relative = occupant.relative_to(root).as_posix()
            require(relative.casefold() not in targets or relative in sources,
                    f"目标名被未选中的文件占用：{relative}")
    return root, entries


def _matches(path, entry):
    if not path.is_file():
        return False
    stat = path.stat()
    return [stat.st_dev, stat.st_ino] == entry["file_id"] and stat.st_size == entry["size"] and sha256(path) == entry["sha256"]


def _locate(root, entry):
    candidates = list(dict.fromkeys(p for p in (entry["old"], entry.get("temporary"), entry["new"]) if p))
    hits = set()
    for relative in candidates:
        candidate = root / relative
        if _matches(candidate, entry):
            # Recover the real spelling on case-insensitive Windows filesystems.
            for actual in candidate.parent.iterdir():
                if actual.name.casefold() == candidate.name.casefold() and _matches(actual, entry):
                    hits.add(actual.relative_to(root).as_posix())
    require(len(hits) == 1, f"找不到唯一且未改动的文件：{entry['old']} → {entry['new']}")
    return hits.pop()


def _move(root, old, new, entry):
    require(root.joinpath(old).resolve().is_relative_to(root) and root.joinpath(new).resolve().is_relative_to(root), "文件超出源目录")
    require_movable_picture(root / old)
    require(not ((root / new).exists() or (root / new).is_symlink()), f"目标文件已存在：{new}")
    move_picture_verified(root / old, root / new, entry)


def _transition(root, record, record_path, destination, *, fault_after=None):
    """Stage every move before assigning names: supports cycles and case-only renames."""
    entries = record["entries"]

    def restore(entry, current):
        if current != entry[destination]:
            _move(root, current, entry[destination], entry)

    def preflight(locations):
        moving = {current.casefold() for _, current in locations}
        for entry, current in locations:
            desired = entry[destination]
            if destination == 'old' and record['status'] == 'applied':
                require(current == entry['new'], f'图片已有后续改名，请先撤销较新批次：{current}')
            if current != desired:
                require_movable_picture(root / current)
            require(not ((root / desired).exists() or (root / desired).is_symlink()) or desired.casefold() in moving,
                    f"无法恢复，目标名被其他文件占用：{desired}")

    recovering = destination == 'old' and record['status'] in {'moving', 'needs-recovery', 'undoing'}
    if recovering:
        register_rename_recovery(record_path, record)
    locations = locate_transaction_pictures(entries, lambda entry: _locate(root, entry), preflight,
                                             restore=restore if recovering else None)
    staging = []
    for i, (entry, current) in enumerate(locations):
        if current in {entry[destination], entry.get('temporary')}:
            continue
        temporary = str(PurePosixPath(current).with_name(f".__glassbox_{uuid.uuid4().hex}_{i}.tmp"))
        entry["temporary"] = temporary
        staging.append((entry, current, temporary))
    if staging:
        # Recovery locates each registered original at its old, temporary or final
        # name. Commit all new locations before moving any file, including swaps.
        durable_json(record_path, {**record, "status": "moving"})
    for moved, (entry, current, temporary) in enumerate(staging, 1):
        try:
            _move(root, current, temporary, entry)
        except Exception:
            # Some failures are reported after the filesystem has already moved the original.
            # Keep the original in-memory status if the first move had no effect.
            try:
                if _matches(root / temporary, entry):
                    record["status"] = "moving"
            except OSError:
                record["status"] = "moving"  # The intent cannot yet be disproved.
            raise
        record["status"] = "moving"
        if fault_after == moved:
            raise OSError("Injected rename failure")
    for entry in entries:
        current = _locate(root, entry)
        desired = entry[destination]
        if current != desired:
            _move(root, current, desired, entry)
    for entry in entries:
        require(_matches(root / entry[destination], entry), f"改名后校验失败：{entry[destination]}")


def rebind_order(manifest, mapping):
    result = copy.deepcopy(manifest)
    for file in result["files"]:
        file["path"] = mapping.get(file["path"], file["path"])
    for group in result.get("groups", []):
        group["order"] = [mapping.get(p, p) for p in group["order"]]
        group["excluded"] = [mapping.get(p, p) for p in group.get("excluded", [])]
        group["slots"] = {mapping.get(p, p): slot for p, slot in group.get("slots", {}).items()}
    result["untouched"] = [mapping.get(p, p) for p in result.get("untouched", [])]
    ui = result.get("ui")
    if mapping and isinstance(ui, dict):
        original_paths = {file["path"] for file in manifest["files"]}
        if isinstance(ui.get("checked"), list):
            ui["checked"] = [mapping.get(p, p) for p in ui["checked"]
                             if isinstance(p, str) and p in original_paths]
        if isinstance(ui.get("marks"), list):
            ui["marks"] = [[mapping.get(row[0], row[0]), row[1]] for row in ui["marks"]
                           if isinstance(row, list) and len(row) == 2
                           and isinstance(row[0], str) and row[0] in original_paths]
    result["renames"] = []
    result["operation"] = "pack-only"
    return result


def apply_plan(root, manifest, task, *, fault_after=None):
    with source_transaction(root):
        task = Path(task).resolve()
        workspace = task.parent.parent if task.parent.name == 'tasks' else None
        require_recovered_sources(workspace, [root], excluding=task.name)
        return _apply_plan(root, manifest, task, fault_after=fault_after)


def _apply_plan(root, manifest, task, *, fault_after=None):
    root, entries = check_plan(root, manifest)
    task = Path(task).resolve()
    require(not task.is_relative_to(root), "记录目录必须位于源图片目录之外")
    task.mkdir(parents=True, exist_ok=True)
    record_path = task / "rename-record.json"
    require(not record_path.exists(), "这个任务已经有改名记录，请使用新任务")
    record = {"format": "glassbox-rename-record", "format_version": 1, "task_id": task.name, "root": str(root),
              "created_at": datetime.now(timezone.utc).isoformat(), "status": "prepared", "entries": entries}
    write_json(task / "input-order.json", manifest)
    record["input_order_sha256"] = sha256(task / "input-order.json")
    durable_json(record_path, record)
    try:
        _transition(root, record, record_path, "new", fault_after=fault_after)
        durable_json(record_path, {**record, "status": "applied"})
        record["status"] = "applied"
    except Exception as exc:
        record["error"] = str(exc)
        try:
            if record["status"] != "prepared":
                _transition(root, record, record_path, "old")
            record["status"] = "rolled-back"
        except Exception as rollback:
            record.update(status="needs-recovery", recovery_error=str(rollback))
        durable_json(record_path, record)
        raise
    return record_path, finish_applied_order(record_path, record)


def checked_rename_order(record_path, record):
    """Bind the companion confirmation to the journal without reopening its former source names."""
    source = record_path.parent / "input-order.json"
    try:
        raw = source.read_bytes()
        if "input_order_sha256" in record:
            require(hashlib.sha256(raw).hexdigest() == record["input_order_sha256"], "配套清单内容已变化")
        original = json.loads(raw)
        root = Path(record["root"]).resolve()
        require(isinstance(original, dict) and original.get("format") == "glassbox-image-order"
                and original.get("format_version") == 2 and original.get("kind") == "confirmed"
                and original.get("folder_name") == root.name, "不是本批原图目录的第 2 版确认清单")
        rows = declared_renames(root, original, verify_files=False)
        files = {row["path"]: row for row in original["files"]}
        require(len(files) == len(original["files"]), "清单中的原图路径重复")
        entries = record["entries"]
        require(isinstance(entries, list) and len(entries) == len(rows), "改名项目数量不一致")
        seen = set()
        for rename, entry in zip(rows, entries):
            old, new = rename["source"], rename["target"]
            require(old not in seen and (old, new) == (entry["old"], entry["new"]), "改名前后的文件名不一致")
            seen.add(old)
            photo = files[old]
            require(type(photo["size"]) is int and photo["size"] == entry["size"]
                    and photo["sha256"] == entry["sha256"]
                    and ("file_id" not in photo or photo["file_id"] == entry["file_id"]), "原图指纹不一致")
        return original
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise InputError(f"无法核对本批配套确认清单 {source.name}：{exc}") from exc


def bind_renamed_files(order, entries, location):
    identities = {entry[location]: entry["file_id"] for entry in entries}
    return {**order, "files": [{**row, "file_id": identities[row["path"]]} if row["path"] in identities else row
                               for row in order["files"]]}


def finish_applied_order(record_path, record):
    require(record["status"] == "applied", "改名尚未完成")
    task = record_path.parent
    entries = record["entries"]
    original = checked_rename_order(record_path, record)
    previous = rebind_order(original, {row["old"]: row["new"] for row in entries})
    previous["rename_record"] = str(record_path)
    updated = bind_renamed_files(previous, entries, "new")
    _write_order_if_needed(task / "order-after-rename.json", updated, previous, legacy_ui=original.get("ui"))
    _write_rename_map(task / "rename-map.csv", entries)
    return updated


def _rename_map_bytes(entries, *, literal_text=True):
    content = StringIO(newline="")
    csv_export.write_rows(content, ("old", "new", "sha256", "size"), entries, literal_text=literal_text)
    return content.getvalue().encode("utf-8-sig")


def _write_rename_map(path, entries):
    expected = _rename_map_bytes(entries)
    require(not path.is_symlink(), "改名对照位置被占用，已保留现有文件")
    previous = path.read_bytes() if path.exists() else None
    if previous == expected:
        return
    if previous is not None and not expected.startswith(previous):
        # An older complete or interrupted export may contain literal, unprefixed filenames.
        require(_rename_map_bytes(entries, literal_text=False).startswith(previous),
                "现有改名对照与本批不符，已保留现有文件")
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.writing")
    created = False
    try:
        with temporary.open("xb") as stream:
            created = True
            stream.write(expected)
            stream.flush()
            os.fsync(stream.fileno())
        require(not path.is_symlink() and (path.read_bytes() if path.exists() else None) == previous,
                "改名对照在保存前发生变化，已保留现有文件")
        temporary.replace(path)
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def matches_order_handoff(current, order, previous, legacy_ui):
    # Older handoffs omitted journal IDs and sometimes retained the pre-rename UI paths.
    return (current in (order, previous) or isinstance(legacy_ui, dict) and
            any(current == {**version, "ui": legacy_ui} for version in (previous, order)))


def _write_order_if_needed(path, order, previous, *, legacy_ui=None):
    require(not path.is_symlink(), "清单位置被占用，已保留现有文件")
    if path.exists():
        current = load_json(path)
        if current == order:
            return
        require(matches_order_handoff(current, order, previous, legacy_ui),
                "现有清单与本批不符，已保留现有文件")
        _durable_json(path, order, previous=current)
    else:
        _durable_json(path, order, replacing=False)


def undo(record_path):
    record_path = Path(record_path).resolve()
    root = Path(load_json(record_path)['root']).resolve()
    with source_transaction(root):
        return _undo(root, record_path)


def _undo(root, record_path):
    record = load_json(record_path)
    require(record.get("format") == "glassbox-rename-record" and record.get("format_version") == 1
            and record.get("status") in {"applied", "moving", "needs-recovery", "undoing", "undone"},
            "该记录尚未执行或不是有效的改名记录")
    require(Path(record['root']).resolve() == root, '改名记录的原图目录已变化')
    original = checked_rename_order(record_path, record)
    previous = rebind_order(original, {})
    restored = bind_renamed_files(previous, record["entries"], "old")
    if record['status'] == 'applied':
        from draft_moves import require_latest_rename
        workspace = record_path.parents[2] if record_path.parent.parent.name == 'tasks' else None
        require_recovered_sources(workspace, [root], excluding=record_path.parent.name)
        require_latest_rename(workspace, root, record_path.parent.name, record.get('created_at'), record['entries'])
    for row in record["entries"]:
        for value in (row["old"], row["new"], row.get("temporary")):
            if value:
                require(not PurePosixPath(value).is_absolute() and ".." not in PurePosixPath(value).parts
                        and root.joinpath(value).resolve().is_relative_to(root), "记录含无效路径")
    if record["status"] != "undone":
        # Preflight happens inside transition before changing any name.
        try:
            _transition(root, record, record_path, "old")
        except Exception as exc:
            record["undo_error"] = str(exc)
            if record["status"] == "moving":
                record["status"] = "needs-recovery"
            durable_json(record_path, record)
            raise
        record.update(status="undone", undone_at=datetime.now(timezone.utc).isoformat())
        durable_json(record_path, record)
    _write_order_if_needed(record_path.parent / "order-restored.json", restored, previous)
    return record
