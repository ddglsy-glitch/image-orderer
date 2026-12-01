"""Small, journaled, same-directory rename batches and exact batch undo."""
from __future__ import annotations

import copy
import csv
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path, PurePosixPath
from tempfile import mkstemp

from image_zip import (PHOTO_EXT, REPORT_EXT, JSON_IO_LOCK, InputError, color_key, load_json, require, safe_source,
                       sha256, validate_order, write_json)
from task_journal import ORIGINAL_FILE_JOURNALS, is_batch_task, require_recovered_sources, transaction
from root_journal import track_rename, transaction as source_transaction
from source_scan import recursive_files


WORKSPACE_RECORD_ENTRIES = {
    "catalog-current.json", "color-hints-v33.json", "preferences-v31.json",
    "catalogs", "drop-imports-v34", "drop-previews-v34", "prep-previews-v33", "prep-tasks-v33",
    "previews-v3", "report-previews-v31", "sessions-selected-v34", "sessions-v3", "tasks",
}


def durable_json(path, value):
    if is_batch_task(path):
        with transaction(path):
            return _durable_json(path, value)
    _durable_json(path, value)
    if path.name in ORIGINAL_FILE_JOURNALS:
        track_rename(path, value)


@contextmanager
def protect_output(path, action, *, workspace, is_own_output):
    target = Path(path).absolute()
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
        if existing and not is_own_output(target):
            if suffixes & REPORT_EXT:
                description = '商品报告'
            elif '.zip' in suffixes:
                description = ' ZIP 文件'
            elif '.json' in suffixes:
                description = ' JSON 文件'
            else:
                description = '文件'
            raise InputError(f'{action}不能覆盖已有{description}，请选择新的输出路径：{target}')
        yield target, existing


def export_draft(sessions, session_id, path):
    with sessions.lock, protect_output(path, "导出草稿", workspace=sessions.workspace,
                                       is_own_output=_is_exported_draft) as (target, replacing):
        value = sessions.export(sessions.load(session_id))
        _durable_json(target, value, replacing=replacing)
        return value


def _is_exported_draft(path):
    try:
        with path.open('rb') as stream:
            if not stream.read(64).removeprefix(b'\xef\xbb\xbf').lstrip().startswith(b'{'):
                return False
        value = load_json(path)
        return (isinstance(value, dict) and value.get('format') == 'glassbox-image-order'
                and value.get('kind') == 'draft' and isinstance(value.get('task_id'), str)
                and isinstance(value.get('files'), list))
    except (OSError, ValueError):
        return False


def _durable_json(path, value, *, replacing=True):
    import json
    with JSON_IO_LOCK, atomic_text_writer(path, prefix='.json-', replacing=replacing) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


@contextmanager
def atomic_text_writer(path, *, prefix, replacing=True):
    fd, temporary_name = mkstemp(dir=path.parent, prefix=prefix, suffix='.writing')
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(8):
            try:
                if replacing:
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
        temporary.unlink(missing_ok=True)


def valid_name(name):
    require(isinstance(name, str) and name and name not in {".", ".."} and name == name.strip()
            and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name) and not name.endswith((".", " ")),
            f"非法文件名：{name!r}")
    require(not re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.I), f"Windows 保留文件名：{name}")
    require(len(name.encode("utf-16-le")) // 2 <= 255, f"文件名过长：{name}")


def inventory(root, manifest):
    root = Path(root).resolve()
    require(root.is_dir() and manifest.get("folder_name") == root.name, "源图片目录与清单不一致")
    require(manifest.get("kind") == "confirmed", "必须提供预览确认后导出的清单，不能使用草稿")
    require(manifest.get("format") == "glassbox-image-order" and manifest.get("format_version") == 2,
            "改名需要新版确认清单")
    files = {}
    for row in manifest.get("files", []):
        path = safe_source(root, row.get("path"))
        require(row["path"] not in files and path.stat().st_size == row.get("size")
                and sha256(path) == row.get("sha256"), f"文件重复或内容变化：{row.get('path')}")
        files[row["path"]] = row
    require(files, "没有源图片")
    current = {p.relative_to(root).as_posix() for p in recursive_files(root, PHOTO_EXT)}
    require(current == set(files), "源图片目录的清单已变化，请重新读取图片")
    return root, files


def check_plan(root, manifest):
    root, files = inventory(root, manifest)
    rows = manifest.get("renames")
    require(isinstance(rows, list) and rows, "没有重命名项目")
    entries, sources, targets, identities = [], set(), set(), set()
    if manifest.get("operation") == "order-and-rename":
        validate_order(root, manifest)
        expected = {}
        positions = set()
        for group in manifest.get("groups", []):
            require(group.get("confirmed") is True, "标记尚未确认")
            label = group.get("label")
            valid_name(label)
            for relative in group.get("order", []):
                slot = group.get("slots", {}).get(relative)
                require(slot == "MAIN" or isinstance(slot, str) and re.fullmatch(r"PT(?:0[1-9]|[1-9][0-9])", slot), "无效图片位置")
                require((color_key(label), slot) not in positions, f"同色位置重复：{label} {slot}")
                positions.add((color_key(label), slot))
                n = 1 if slot == "MAIN" else int(slot[2:]) + 1
                target = str(PurePosixPath(relative).with_name(f"{label}-{n}{PurePosixPath(relative).suffix}"))
                require(relative not in expected, "一张图不能重复标记")
                expected[relative] = target
        require({r.get("source"): r.get("target") for r in rows} == expected, "改名清单与颜色/位置标记不一致")
    else:
        require(manifest.get("operation") == "rename-only", "未知改名操作")
    for row in rows:
        old, new = row.get("source"), row.get("target")
        require(old in files and old not in sources and isinstance(new, str), f"重复或不存在的源图：{old}")
        require(PurePosixPath(old).parent == PurePosixPath(new).parent, "重命名不能移动图片目录")
        valid_name(PurePosixPath(new).name)
        require(PurePosixPath(old).suffix == PurePosixPath(new).suffix, "重命名必须保留原扩展名")
        require(new.casefold() not in targets, f"多个图片重名：{new}")
        targets.add(new.casefold())
        sources.add(old)
        path = safe_source(root, old)
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        require(identity not in identities, "多个源路径指向同一文件，无法安全批量改名")
        identities.add(identity)
        entries.append({"old": old, "new": new, "sha256": files[old]["sha256"], "size": files[old]["size"],
                        "file_id": list(identity), "temporary": None})
    existing = {p.relative_to(root).as_posix().casefold(): p.relative_to(root).as_posix()
                for p in root.rglob("*")}
    source_keys = {s.casefold() for s in sources}
    for row in entries:
        require(row["new"].casefold() not in existing or row["new"].casefold() in source_keys,
                f"目标名被未选中的文件占用：{row['new']}")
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


def _move(root, old, new):
    require(root.joinpath(old).resolve().is_relative_to(root) and root.joinpath(new).resolve().is_relative_to(root), "文件超出源目录")
    require(not (root / new).exists(), f"目标文件已存在：{new}")
    # On Windows rename refuses an existing destination. No copy/delete or overwrite.
    (root / old).rename(root / new)


def _transition(root, record, record_path, destination, *, fault_after=None):
    """Stage every move before assigning names: supports cycles and case-only renames."""
    entries = record["entries"]
    locations = [_locate(root, e) for e in entries]
    moving = {p.casefold() for p in locations}
    for entry in entries:
        desired = entry[destination]
        require(not (root / desired).exists() or desired.casefold() in moving,
                f"无法恢复，目标名被其他文件占用：{desired}")
    moved = 0
    for i, (entry, current) in enumerate(zip(entries, locations)):
        if current in {entry[destination], entry.get('temporary')}:
            continue
        temporary = str(PurePosixPath(current).with_name(f".__glassbox_{uuid.uuid4().hex}_{i}.tmp"))
        entry["temporary"] = temporary
        record["status"] = "moving"
        durable_json(record_path, record)  # Write intent before the file operation.
        _move(root, current, temporary)
        durable_json(record_path, record)
        moved += 1
        if fault_after == moved:
            raise OSError("Injected rename failure")
    for entry in entries:
        current = _locate(root, entry)
        desired = entry[destination]
        if current != desired:
            _move(root, current, desired)
            durable_json(record_path, record)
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
    record = {"format": "glassbox-rename-record", "format_version": 1, "root": str(root),
              "created_at": datetime.now(timezone.utc).isoformat(), "status": "prepared", "entries": entries}
    write_json(task / "input-order.json", manifest)
    durable_json(record_path, record)
    try:
        _transition(root, record, record_path, "new", fault_after=fault_after)
        record["status"] = "applied"
        durable_json(record_path, record)
    except Exception as exc:
        record["error"] = str(exc)
        try:
            _transition(root, record, record_path, "old")
            record["status"] = "rolled-back"
        except Exception as rollback:
            record.update(status="needs-recovery", recovery_error=str(rollback))
        durable_json(record_path, record)
        raise
    return record_path, finish_applied_order(record_path, record)


def finish_applied_order(record_path, record):
    require(record["status"] == "applied", "改名尚未完成")
    task = record_path.parent
    entries = record["entries"]
    original = load_json(task / "input-order.json")
    updated = rebind_order(original, {row["old"]: row["new"] for row in entries})
    updated["rename_record"] = str(record_path)
    _write_order_if_needed(task / "order-after-rename.json", updated)
    _write_rename_map(task / "rename-map.csv", entries)
    return updated


def _write_rename_map(path, entries):
    content = StringIO(newline="")
    writer = csv.DictWriter(content, fieldnames=["old", "new", "sha256", "size"], extrasaction="ignore")
    writer.writeheader()
    writer.writerows(entries)
    expected = content.getvalue().encode("utf-8-sig")
    require(not path.is_symlink(), "改名对照位置被占用，已保留现有文件")
    previous = path.read_bytes() if path.exists() else None
    if previous == expected:
        return
    require(previous is None or expected.startswith(previous), "现有改名对照与本批不符，已保留现有文件")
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


def _write_order_if_needed(path, order):
    require(not path.is_symlink(), "清单位置被占用，已保留现有文件")
    if path.exists():
        require(load_json(path) == order, "现有清单与本批不符，已保留现有文件")
    else:
        durable_json(path, order)


def undo(record_path):
    record_path = Path(record_path).resolve()
    root = Path(load_json(record_path)['root']).resolve()
    with source_transaction(root):
        return _undo(root, record_path)


def _undo(root, record_path):
    record = load_json(record_path)
    require(record.get("format") == "glassbox-rename-record"
            and record.get("status") in {"applied", "moving", "needs-recovery", "undoing", "undone"},
            "该记录尚未执行或不是有效的改名记录")
    require(Path(record['root']).resolve() == root, '改名记录的原图目录已变化')
    if record['status'] == 'applied':
        workspace = record_path.parents[2] if record_path.parent.parent.name == 'tasks' else None
        require_recovered_sources(workspace, [root], excluding=record_path.parent.name)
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
    original = load_json(record_path.parent / "input-order.json")
    restored = rebind_order(original, {})
    _write_order_if_needed(record_path.parent / "order-restored.json", restored)
    return record
