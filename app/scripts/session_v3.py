"""Persistent, local-only image identities and nine-slot layouts."""
from __future__ import annotations

import copy
import hashlib
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import catalog_data
import image_zip
import scope_v32
from archive_stage import file_fingerprint
from path_identity import in_named_tree, inside_any, local_input_path, named_path, same_named_location
from picture_move import hold_directory
from image_validation import inspect_image
from image_zip import InputError, color_key, load_json, require, sha256
from rename_files import durable_json, valid_name
from source_scan import recursive_files

VERSION = "3.0.0"
BASIC_COLORS = [
    ("Black", "黑色"), ("White", "白色"), ("Grey", "灰色"), ("Lightgrey", "浅灰"), ("Darkgrey", "深灰"),
    ("Apricot", "杏色"), ("Beige", "米色"), ("Khaki", "卡其"), ("Brown", "棕色"), ("Coffee", "咖啡"),
    ("Camel", "驼色"), ("Chocolate", "巧克力"), ("Red", "红色"), ("Winered", "酒红"), ("Burgundy", "酒红"),
    ("Pink", "粉色"), ("Hotpink", "玫红"), ("Dustypink", "灰粉"), ("Purple", "紫色"), ("Lavender", "淡紫"),
    ("Blue", "蓝色"), ("Navy", "藏蓝"), ("Royalblue", "宝蓝"), ("Lightblue", "浅蓝"), ("Dustyblue", "雾霾蓝"),
    ("Skyblue", "天蓝"), ("Green", "绿色"), ("Armygreen", "军绿"), ("Forestgreen", "森林绿"),
    ("Sage", "鼠尾草绿"), ("Sagegreen", "鼠尾草绿"), ("Olive", "橄榄绿"), ("Teal", "蓝绿"), ("Mint", "薄荷绿"),
    ("Orange", "橙色"), ("Yellow", "黄色"), ("Mustard", "芥末黄"), ("Cream", "奶油色"), ("Ivory", "象牙白"),
    ("Rust", "铁锈红"), ("Coral", "珊瑚色"),
]


def now():
    return datetime.now(timezone.utc).isoformat()


def set_layout_row(row, color, position):
    if catalog_data.color_spelling(row['color'] or '') != catalog_data.color_spelling(color or ''):
        row['color_selected_at'] = now()
    row.update(color=color, position=position)


class DraftUnavailable(InputError):
    pass


class CatalogUnavailable(InputError):
    pass


def empty_catalog():
    return {"version": None, "source": {}, "products": {}, "sku_lookup": {}, "all_colors": []}


def read_snapshot(path, version, stamp):
    data = catalog_data.read_catalog_version(path, version)
    require(file_fingerprint(path) == stamp, "读取期间商品数据发生变化，请重试")
    return data


def existing_directory(value, message):
    require(isinstance(value, (str, Path)), message)
    text = str(value).strip().strip('"').strip()
    require(text, message)
    directory = local_input_path(text)
    require(directory.is_dir(), message)
    return directory


def read_draft_record(path):
    try:
        state = load_json(path)
        require(isinstance(state, dict) and state.get('session_id') == path.parent.name
                and isinstance(state.get('root'), str) and state['root']
                and isinstance(state.get('files'), list), '草稿记录不完整')
    except (OSError, ValueError) as exc:
        raise DraftUnavailable(f'暂时无法读取草稿 {path.parent.name}，请恢复草稿记录后重试') from exc
    return state


def natural(value):
    parts = [int(p) if p.isdecimal() else p.casefold() for p in re.split(r"(\d+)", value)]
    return parts, value


def _component_length(name):
    if os.name == 'nt':
        return len(name.encode('utf-16-le', errors='surrogatepass')) // 2
    return len(os.fsencode(name))


def generated_component(stem, suffix):
    """Keep a generated component within the filesystem name limit."""
    require(_component_length(suffix) <= 255, '生成名称的后缀过长')
    while _component_length(stem + suffix) > 255:
        stem = stem[:-1]
    return stem + suffix


def archive_directory(root):
    suffix = '-未选用图片'
    if _component_length(root.name + suffix) > 255:
        # Two long sibling names can have the same truncated prefix.
        digest = hashlib.sha256(os.fsencode(root.name.casefold())).hexdigest()[:16]
        suffix = '-' + digest + suffix
    return root.parent / generated_component(root.name, suffix)


def recorded_archive_root(record, job, plan=None):
    job_id = job.name
    root = Path(record['root'])
    allowed = record['allowed_roots']
    require(root.is_absolute() and isinstance(allowed, list) and str(root) in allowed
            and record.get('job_id', job_id) == job_id, '整理记录与本批计划不一致')
    if 'archive_root' in record:
        expected = str(archive_directory(root) / job_id)
        require(record['archive_root'] == expected and expected in allowed, '整理记录与本批计划不一致')
    else:
        # Historical writers appended exactly this batch's sibling archive as the final allowed root.
        expected = str(root.parent / (root.name + '-未选用图片') / job_id)
        if plan is None:
            plan = load_json(job / 'plan-v3.json')
        require('job_id' not in record and 'archive_location' not in record and allowed[-1] == expected
                and isinstance(plan, dict) and 'archive_location' not in plan and plan.get('job_id') == job_id
                and plan.get('archive_root') == expected
                and all(plan.get(key) == record[key] for key in ('session_id', 'root', 'allowed_roots')),
                '旧整理记录与本批冻结的备用目录范围不一致')
    return expected


def new_archive_root(root, job_id):
    archive = archive_directory(root) / job_id
    require(archive.resolve() == archive, '备用目录指向其他位置，请核对后重新预览')
    return archive


def require_external_archive(root, archive, entries):
    if archive.is_relative_to(root):
        require(not any(Path(entry['new']).is_relative_to(archive) for entry in entries),
                '卷根目录没有可用的同级备用目录。请把本批图片放入子目录后再整理额外图。')


def require_output_outside_sources(output, root, allowed=()):
    output = local_input_path(output)
    root = Path(root)
    allowed = tuple(map(Path, allowed))
    archives = [archive_directory(root)]
    # A child draft can own individual photos in an ancestor's archive. Keep that
    # archive out of delivery choices without widening the child's read/move scope.
    external = [path for path in allowed if not in_named_tree(path, root)]
    if external:
        for ancestor in root.parents:
            if ancestor.name:
                archive = archive_directory(ancestor)
                if any(in_named_tree(path, archive) for path in external):
                    archives.append(archive)
    require(not inside_any(output, (root, *archives, *allowed)),
            "输出目录必须位于原图和备用目录之外")


def available_copy_name(source, reserved):
    name = source.name
    number = 2
    while name.casefold() in reserved:
        name = generated_component(source.stem, f'-{number}{source.suffix}')
        number += 1
    return name


def slot(position):
    require(type(position) is int and 1 <= position <= 9, "图片位置必须为 MAIN 或 PT01–PT08")
    return "MAIN" if position == 1 else f"PT{position - 1:02d}"


def assign_opening_slots(files):
    """Fill the first nine supported photos per color, in the supplied order."""
    counters = {}
    for row in files:
        key = catalog_data.color_spelling(row['color']) if row['color'] else None
        n = None
        if key and row['supported']:
            n = counters[key] = counters.get(key, 0) + 1
        row['position'] = n if n and n <= 9 else None


def position(value):
    require(isinstance(value, str) and (value == "MAIN" or re.fullmatch(r"PT0[1-8]", value)), f"超出九个位置或槽位无效：{value}")
    return 1 if value == "MAIN" else int(value[2:]) + 1


def legacy_sequence_marks(data, save):
    """Only v2 draft UI records can corroborate a slot beyond the original selector."""
    if not save or data.get("format_version") != 2 or data.get("kind") != "draft":
        return {}
    marks = {}
    ui = data.get("ui")
    entries = ui.get("marks") if isinstance(ui, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str):
                path, mark = entry
                marks[path] = mark if path not in marks and isinstance(mark, dict) else None
    return marks


def legacy_position(value, color=None, mark=None):
    if value == "MAIN":
        return 1
    if isinstance(value, str) and re.fullmatch(r"PT(?:0[1-9]|[1-9][0-9])", value):
        return int(value[2:]) + 1
    if mark and mark.get("method") == "sequence" and mark.get("color") == color:
        n = mark.get("position")
        if type(n) is int and 100 < n < 2 ** 53 and value == f"PT{n - 1}":
            return n
    raise InputError(f"旧清单槽位无效：{value}")


def infer_product(catalog, folder_name):
    match = re.match(r"^[A-Za-z]+\d[A-Za-z0-9_]*", folder_name)
    if match:
        try:
            return catalog_data.resolve_product(catalog, match[0])
        except InputError:
            pass
    return ""


def is_drop_import_root(root, workspace):
    return named_path(Path(root).resolve().parent) == named_path(workspace / 'drop-imports-v34')


def infer_color_match(filename, colors):
    stem = Path(filename).stem
    # Preserve punctuation in the color itself, while accepting the numeric
    # suffixes already used for source photos (e.g. Khaki (3).1).
    prefixes = [stem[:end] for end in range(1, len(stem) + 1)
                if re.fullmatch(r"[\s\d_().（）\-]*", stem[end:])]
    spellings = {catalog_data.color_spelling(prefix) for prefix in prefixes}
    loose = {color_key(prefix) for prefix in prefixes}
    labels = {}
    for color in colors:
        labels.setdefault(catalog_data.color_spelling(color), color)
    exact = [color for spelling, color in labels.items() if spelling in spellings]
    if len(exact) == 1:
        return exact[0], []
    return None, exact or [color for color in labels.values() if color_key(color) in loose]


def infer_color(filename, colors):
    return infer_color_match(filename, colors)[0]


def identity(path):
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino]


def draft_root_id(state):
    root = Path(state['root'])
    require(root.is_dir() and root.resolve() == root, '原图目录已变化，请重新打开目录')
    current = identity(root)
    recorded = state.get('root_file_id')
    require(recorded is None or recorded == current, '原图目录已被替换，请恢复原目录或重新打开目录')
    return current


def hold_draft_root(state, approved_id=None):
    current = draft_root_id(state)
    require(approved_id is None or approved_id == current, '预览后原图目录已被替换，请重新打开目录')
    return hold_directory(Path(state['root']), current, '原图目录已变化，请重新打开目录')


def path_key(path):
    return os.path.normcase(str(named_path(Path(path).absolute()))).casefold()


def index_photo_paths(rows, path_field='source_path'):
    indexed = {}
    for row in rows:
        path = row if path_field is None else row[path_field]
        key = path_key(path)
        if key in indexed:
            previous = indexed[key] if path_field is None else indexed[key][path_field]
            raise InputError(f'无法区分以下图片路径，请核对文件名后重新打开：{previous}、{path}')
        indexed[key] = row
    return indexed


def photo_inventory(rows, path_field="source_path"):
    return {path_key(row[path_field]): (row["file_id"], row["size"], row["sha256"]) for row in rows}


def restore_v1_membership(data, actual, assignments, inventory_only, save):
    """Restore the color of ranked, excluded and waiting images in a v1 layout."""
    labels, membership, invalid_groups = {}, {}, {}

    def assign(path, group_id):
        require(isinstance(path, str) and (path in actual or path in inventory_only) and (group_id is None or group_id in labels),
                "旧清单颜色分组无效")
        require(membership.setdefault(path, group_id) == group_id, "旧清单图片分组冲突")

    for group in data.get("groups", []):
        group_id = group.get("id")
        require(isinstance(group_id, str) and group_id and group_id not in labels, "旧清单颜色分组无效")
        label = group["label"]
        require(isinstance(label, str) and label, "旧清单颜色分组无效")
        labels[group_id] = label
        if not color_key(label):
            require(save and data.get("kind") == "draft" and data.get("tool_version") == "1.0.0"
                    and isinstance(data.get("membership"), dict) and isinstance(group.get("parent"), str),
                    "旧清单颜色分组无效")
            order, excluded = group["order"], group.get("excluded")
            require(isinstance(order, list) and isinstance(excluded, list)
                    and all(isinstance(path, str) for path in [*order, *excluded])
                    and len(set(order + excluded)) == len(order) + len(excluded), "旧草稿颜色分组冲突")
            invalid_groups[group_id] = group
        for path in [*group["order"], *group.get("excluded", [])]:
            assign(path, group_id)
    for path in data.get("unassigned", []):
        assign(path, None)
    if data.get("kind") == "draft" and "membership" in data:
        saved = data["membership"]
        require(isinstance(saved, dict), "旧草稿颜色分组无效")
        for path, group_id in saved.items():
            require(group_id is None or isinstance(group_id, str), "旧草稿颜色分组无效")
            assign(path, group_id)
    unassigned, verified_groups = set(), set()
    for path, group_id in membership.items():
        if group_id in invalid_groups:
            group = invalid_groups[group_id]
            parent, _, name = path.rpartition("/")
            prefix = re.fullmatch(r"(.+)-([0-9]+)\.[^.]+", name)
            require(path in actual and data["membership"].get(path) == group_id and parent == group["parent"]
                    and prefix and 0 < int(prefix[2]) < 2 ** 53
                    and catalog_data.color_spelling(prefix[1]) == catalog_data.color_spelling(group["label"]),
                    f"旧草稿无法核实自动颜色分组：{path}")
            uid = actual[path]["id"]
            assignments[uid].update(color=None, position=None)
            unassigned.add(uid)
            verified_groups.add(group_id)
        elif path in actual:
            assignments[actual[path]["id"]]["color"] = labels.get(group_id)
    require(verified_groups == invalid_groups.keys(), "旧草稿含无法核实的空颜色组")
    return unassigned


def check_file(row, allowed):
    path = Path(row["source_path"])
    resolved = local_input_path(path)
    require(any(in_named_tree(resolved, root) for root in allowed), f"图片超出已选择目录：{path}")
    require(path.is_file() and identity(path) == row["file_id"] and path.stat().st_size == row["size"]
            and sha256(path) == row["sha256"], f"图片缺失或已改动：{path.name}")
    return path


def _matches_product_inventory(root, files, expected, *, selected_files):
    scanned = photo_inventory(files)
    if len(files) != len(scanned):
        return False
    if not selected_files:
        return scanned == expected
    if any(expected.get(key) != fingerprint for key, fingerprint in scanned.items()):
        return False
    try:
        paths = list(recursive_files(root, image_zip.PHOTO_EXT))
        actual = {path_key(path): path for path in paths}
        if len(paths) != len(expected) or actual.keys() != expected.keys():
            return False
        # The selected files were already scanned. The other files prove the
        # inherited SKU without adding them to the selected-file session.
        for key in expected.keys() - scanned.keys():
            file_id, size, digest = expected[key]
            check_file({"source_path": actual[key], "file_id": file_id, "size": size, "sha256": digest}, [root])
    except (OSError, InputError):
        return False
    return True


def scan_photo(path, root, known):
    require(path.resolve().is_relative_to(root), "目录包含指向外部的图片，请选择实际图片目录")
    before = path.stat()
    supported = path.suffix.lower() in image_zip.SUPPORTED
    validation = inspect_image(path) if supported else {"supported": False, "preview_error": None}
    digest = sha256(path)
    after = path.stat()
    require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), "图片在读取期间变化：" + path.name)
    color, candidates = infer_color_match(path.name, known)
    row = {"id": uuid.uuid4().hex, "source_path": str(path), "origin_relative": path.relative_to(root).as_posix(),
           "file_id": [after.st_dev, after.st_ino], "size": after.st_size, "sha256": digest,
           "color": color, "position": None, "supported": validation["supported"],
           "preview_error": validation["preview_error"]}
    if candidates:
        row["color_candidates"] = candidates
    return row


def require_color_confirmation(row):
    candidates = row.get('color_candidates')
    require(row['color'] or not candidates,
            f"请先确认图片颜色：{Path(row['source_path']).name}（{' / '.join(candidates or [])}）")


def require_safe_retained_product_change(state, product):
    if product != state['product']:
        require(not (state.get('product_proof') or state.get('exact_product_catalog_version')
                     or state.get('drop_product_conflicts')),
                '此草稿已有款号确认依据，请使用当前版本图序确认款号')


class Sessions:
    records_product_proof = False
    supports_scoped_exports = False

    @staticmethod
    def lock_root(root, *, required=True):
        from root_journal import transaction
        return transaction(root, required=required)

    def lock_session(self, session_id, *, required=True):
        # Read only the draft's routing information here. Mutation callers
        # reread its state and revision once they own the root.
        state = Sessions.load(self, session_id)
        return self.lock_root(state['root'], required=required)

    def require_recovered_sources(self, roots, *, excluding=None, allow_own_drops=False):
        from task_journal import require_recovered_sources
        require_recovered_sources(self.workspace, roots, excluding=excluding, allow_own_drops=allow_own_drops)

    def __init__(self, workspace):
        self.workspace = local_input_path(workspace)
        self.directory = self.workspace / "sessions-v3"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.busy = set()
        self._batch_summaries = {}
        # Keep the current and previous full reports handy when switching drafts.
        self._cached_snapshot = lru_cache(maxsize=2)(read_snapshot)

    def batch_summary(self, path):
        """Read just the ownership and edit guards from an unchanged batch journal once."""
        stamp = file_fingerprint(path)
        cached = self._batch_summaries.get(path)
        if cached is not None and cached[0] == stamp:
            # A Windows sharing lock can deny reads without changing any timestamps.
            with path.open('rb') as stream:
                info = os.fstat(stream.fileno())
                # Path.stat and fstat can report different ctimes for a renamed file on Windows.
                if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) == stamp[:4]:
                    return cached[1]
        job = load_json(path)
        require(isinstance(job, dict) and isinstance(job.get('session_id'), str), '任务日志缺少草稿标识')
        keys = ('session_id', 'task_id', 'status', 'action', 'recovery_status', 'naming_undo_status',
                'undo_worker_lock', 'undo_worker_pid', 'undo_recovery_pending')
        summary = {key: job[key] for key in keys if key in job}
        require(file_fingerprint(path) == stamp, '任务日志已变化，请刷新后重试')
        self._batch_summaries[path] = stamp, summary
        return summary

    def file(self, session_id):
        require(isinstance(session_id, str) and re.fullmatch(r"[0-9a-f]{32}", session_id), "无效任务标识")
        return self.directory / session_id / "session.json"

    def load(self, session_id):
        path = self.file(session_id)
        require(path.is_file(), "找不到这个任务，请重新选择目录")
        return read_draft_record(path)

    def lock_draft_evidence(self):
        from task_journal import transaction
        return transaction(self.directory / 'draft-evidence')

    @contextmanager
    def verify_product_for_publication(self, verify):
        # A different draft may confirm an external source while this batch is
        # building. Keep the final evidence check and delivery in one order.
        with self.lock_draft_evidence():
            verify()
            yield

    def persist(self, state):
        with self.lock, self.lock_root(state['root']), self.lock_draft_evidence():
            path = self.file(state["session_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            state["updated_at"] = now()
            durable_json(path, state)

    def catalog(self, version=None):
        if version is None:
            pointer = self.workspace / "catalog-current.json"
            try:
                pointer = local_input_path(pointer)
                if not pointer.exists():
                    return empty_catalog()
                version = load_json(pointer)["version"]
                require(isinstance(version, str) and re.fullmatch(r"[0-9a-f]{16}", version), "无效商品数据版本")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise CatalogUnavailable(f"无法读取当前商品报告索引：{exc}") from exc
        require(isinstance(version, str) and re.fullmatch(r"[0-9a-f]{16}", version), "无效商品数据版本")
        path = self.workspace / "catalogs" / version / "catalog.json"
        try:
            path = local_input_path(path)
            return self._cached_snapshot(path, version, file_fingerprint(path))
        except FileNotFoundError as exc:
            raise CatalogUnavailable("任务所用的商品数据版本找不到") from exc
        except (OSError, ValueError) as exc:
            raise CatalogUnavailable(f"无法读取商品数据版本 {version}：{exc}") from exc

    def catalog_public(self, version=None):
        data = self.catalog(version)
        return {k: data[k] for k in ("version", "source", "products", "sku_lookup", "all_colors")} | {"basic_colors": BASIC_COLORS}

    def recent(self, *, warnings=None):
        if warnings is None:
            warnings = []
        dated = []
        for path in self.session_paths():
            try:
                dated.append((path.stat().st_mtime_ns, path))
            except OSError:
                warnings.append(path.parent.name)
        result = []
        for _, path in sorted(dated, reverse=True):
            try:
                row = read_draft_record(path)
            except DraftUnavailable:
                warnings.append(path.parent.name)
                continue
            result.append({key: row.get(key) for key in ('session_id', 'root', 'product', 'updated_at', 'history', 'last_job')})
            if len(result) == 20:
                break
        return result

    def session_paths(self):
        return self.directory.glob("*/session.json")

    def source_directory(self, root):
        root = existing_directory(root, "原图目录不存在")
        require(not inside_any(self.workspace, [root]), "请选择商品图片目录，不能选择包含工作流自身的目录")
        return root

    def open_user_folder(self, root):
        """User-facing opening, distinct from internal creation of imported drafts."""
        return self.open_root(root)

    def open_root(self, root, **options):
        from task_journal import require_recovered_sources

        root = self.source_directory(root)
        committing_drop = options.get('initial_rows') is not None and bool(options.get('receipt'))
        with self.lock, self.lock_root(root):
            require_recovered_sources(self.workspace, [root], allow_own_drops=committing_drop)
            return self._open_root(root, **options)

    def _open_root(self, root, *, paths=None, session_id=None, initial_rows=None, receipt=None,
                   product_override=None, catalog_version=None, product_inventory=None, product_proof=None,
                   file_snapshot=None, finalize=None, opening_catalog=None, before_save=None):
        root_file_id = identity(root)
        catalog = self.catalog(catalog_version) if opening_catalog is None else opening_catalog
        product = product_override
        if product is None:
            # The copied folder name can come from just the first of several source products.
            product = "" if is_drop_import_root(root, self.workspace) else infer_product(catalog, root.name)
        colors = list(catalog["products"].get(product, {}).get("colors", {}))
        known = colors or list(dict.fromkeys([c[0] for c in BASIC_COLORS] + catalog["all_colors"]))
        files = []
        candidates = recursive_files(root, image_zip.PHOTO_EXT) if paths is None else (
            root / named_path(path).relative_to(named_path(root)) for path in paths)
        for path in sorted(candidates, key=lambda p: natural(p.relative_to(root).as_posix())):
            if path.suffix.lower() not in image_zip.PHOTO_EXT or paths is not None and not path.is_file():
                continue
            row = initial_rows[path_key(path)] if initial_rows is not None else scan_photo(path, root, known)
            files.append(row)
        require(files, "这个目录没有可识别的图片文件")
        assign_opening_slots(files)
        index_photo_paths(files)
        if file_snapshot is not None:
            require(len(files) == len(file_snapshot) and photo_inventory(files) == photo_inventory(file_snapshot),
                    '拖入图片的身份或内容已变化，请重新拖入')
        if product and product_inventory is not None and not _matches_product_inventory(
                root, files, product_inventory, selected_files=paths is not None):
            product = ""
        state = {"format": "glassbox-image-session", "format_version": 3, "tool_version": VERSION,
                 "session_id": session_id or uuid.uuid4().hex, "root": str(root), "created_at": now(), "revision": 0,
                 "root_file_id": root_file_id,
                 "catalog_version": catalog["version"], "product": product, "files": files, "archive_roots": [],
                 "extra_colors": [], "mode": "drag", "display": "numbers", "active_color": next(
                     (row["color"] for row in files if row["position"] is not None), colors[0] if colors else None),
                 "history": [], "last_job": None}
        if paths is not None:
            state["input_mode"] = "selected-files"
        if receipt:
            state["drop_receipts"] = [receipt]
        if product_proof is not None:
            state["product_proof"] = {**product_proof, "product": product}
        if finalize is not None:
            finalize(state)
        require(identity(root) == root_file_id, '原图目录在读取期间已变化，请重新打开')
        if before_save is not None:
            before_save(state)
        self.persist(state)
        return state

    def allowed(self, state):
        root = Path(state["root"]).resolve()
        allowed = [root]
        archive_parent = archive_directory(root)
        for value in state.get("archive_roots", []):
            path = Path(value).resolve()
            require(path.parent == archive_parent.resolve(), "任务备用目录记录无效")
            allowed.append(path)
        return allowed

    def verify_recorded_files(self, state):
        allowed = self.allowed(state)
        for row in state["files"]:
            check_file(row, allowed)

    def verify(self, state):
        self.verify_recorded_files(state)
        root = Path(state["root"]).resolve()
        actual = index_photo_paths(recursive_files(root, image_zip.PHOTO_EXT), path_field=None)
        expected = index_photo_paths(f for f in state["files"] if in_named_tree(Path(f["source_path"]).resolve(), root))
        require(actual.keys() == expected.keys(), "原目录图片清单变化，请重新读取目录或恢复对应草稿")

    @staticmethod
    def require_legacy_editable_scope(state):
        require(scope_v32.normalize(state.get('scope'))['mode'] == 'all',
                '旧版图序无法保存指定颜色草稿，请使用当前版本图序继续排图。')

    def version_for_update(self, state, payload):
        version = payload.get('catalog_version', state['catalog_version'])
        if not version and payload.get('product') and (
                not self.records_product_proof or payload.get('confirm_product') is not False):
            version = self.catalog()['version']
            require(version, '请先导入商品报告，再确认款号')
        return version

    def update(self, session_id, payload, *, save=True):
        with self.lock, self.lock_session(session_id):
            require(session_id not in self.busy, "该任务正在执行，请稍候")
            state = self.load(session_id)
            self.require_legacy_editable_scope(state)
            require(payload.get("revision") == state["revision"], "页面数据已过期，请刷新任务后重试")
            rows = payload.get("layout")
            scope_v32.require_assignments(rows)
            require(isinstance(rows, list) and len(rows) == len(state["files"]), "图片布局不完整")
            original = {f["id"]: f for f in state["files"]}
            used, positions = set(), set()
            for row in rows:
                uid, color, n = row.get("id"), row.get("color"), row.get("position")
                require(uid in original and uid not in used, "图片重复或不属于当前任务")
                used.add(uid)
                require(color is None or isinstance(color, str) and color_key(color), "颜色名称无效")
                if n is not None:
                    slot(n)
                    require(color and original[uid]["supported"], "图片未指定颜色或格式无法用于槽位")
                    key = (color_key(color), n)
                    require(key not in positions, f"同色同位置有多张图片：{color} {slot(n)}")
                    positions.add(key)
                set_layout_row(original[uid], color, n)
            version = self.version_for_update(state, payload)
            if version:
                self.catalog(version)
            product = payload.get("product", state["product"])
            if product != state["product"]:
                require(isinstance(product, str), '请输入款号或 seller SKU')
                if product:
                    product = catalog_data.resolve_product(self.catalog(version), product)
                require_safe_retained_product_change(state, product)
            extra = payload.get("extra_colors", state["extra_colors"])
            require(isinstance(extra, list) and all(isinstance(c, str) and color_key(c) for c in extra), "新增颜色列表无效")
            state.update(files=[original[row['id']] for row in rows], product=product,
                         catalog_version=version, extra_colors=list(dict.fromkeys(extra)),
                         mode="click" if payload.get("mode") == "click" else "drag",
                         display="slots" if payload.get("display") == "slots" else "numbers",
                         active_color=payload.get("active_color"))
            if save:
                state["revision"] += 1
                self.persist(state)
            return state

    def export(self, state, *, confirmed=False):
        if not self.supports_scoped_exports:
            self.require_legacy_editable_scope(state)
        index_photo_paths(state['files'])
        groups = []
        colors = list(dict.fromkeys(f["color"] for f in state["files"] if f["position"] is not None))
        for i, color in enumerate(colors):
            rows = sorted((f for f in state["files"] if f["color"] == color and f["position"] is not None), key=lambda f: f["position"])
            groups.append({"id": f"g{i}", "label": color, "files": [r["id"] for r in rows],
                           "slots": {r["id"]: slot(r["position"]) for r in rows}})
        return {"format": "glassbox-image-order", "format_version": 3, "tool_version": VERSION,
                "kind": "confirmed" if confirmed else "draft", "task_id": state["session_id"], "source_root": state["root"],
                "folder_name": Path(state["root"]).name, "exported_at": now(), "catalog_version": state["catalog_version"],
                "product": state["product"], "revision": state["revision"], "files": copy.deepcopy(state["files"]),
                "archive_roots": copy.deepcopy(state["archive_roots"]),
                "groups": groups, "extra_files": [f["id"] for f in state["files"] if f["position"] is None],
                "extra_policy": "archive-to-parent", "ui": {k: state[k] for k in ("mode", "display", "active_color", "extra_colors")}}

    def import_product(self, state, data):
        return data.get("product") or state["product"]

    def restore_order(self, session_id, data, revision):
        require(type(revision) is int and revision >= 0, "缺少有效草稿修订号，请重新载入任务后恢复清单")
        require(isinstance(data, dict), "清单必须是一个 JSON 对象")
        return self.import_order(session_id, data, expected_revision=revision)

    @staticmethod
    def check_restore_revision(state, revision, *, redirected=False):
        message = ("清单对应的草稿已有变化，请打开该草稿后再恢复清单" if redirected
                   else "页面数据已过期，请重新载入任务")
        require(type(revision) is int and revision == state["revision"], message)

    def import_order(self, session_id, data, *, preserve_scope=False, save=True, expected_revision=None,
                     retain_unselected=None):
        image_zip.require_order_operation(data)
        with self.lock, self.lock_session(session_id):
            state = self.load(session_id)
            if expected_revision is not None:
                self.check_restore_revision(state, expected_revision)
            saved_id = data.get("task_id") if data.get("format_version") == 3 else None
            if saved_id and saved_id != session_id and self.file(saved_id).is_file():
                saved = Sessions.load(self, saved_id)
                require(path_key(saved["root"]) == path_key(state["root"]), "清单任务与所选原目录不一致")
                saved = self.load(saved_id)
                if expected_revision is not None:
                    self.check_restore_revision(saved, data.get("revision"), redirected=True)
                # A re-selected root contains only slot images after organizing;
                # reuse its registered session so archived extras remain visible.
                state, session_id = saved, saved_id
            require(session_id not in self.busy, "任务正在执行")
            self.verify(state)
            require(data.get("format") == "glassbox-image-order" and data.get("format_version") in {1, 2, 3}, "不支持的清单格式")
            by_id = {f["id"]: f for f in state["files"]}
            assignments = {}
            overflow, unassigned = [], set()
            if data["format_version"] == 3:
                scope_v32.require_assignments(data.get('files'))
                require(isinstance(data.get("source_root"), str) and same_named_location(data["source_root"], state["root"]),
                        "清单原图目录不一致，请选择正确目录")
                if retain_unselected is not None:
                    retain_unselected(state)
                source_records = data.get("files", [])
                by_path = index_photo_paths(state["files"])
                require(len(source_records) == len(state["files"]), "图片数量不一致")
                seen = set()
                for row in source_records:
                    found = by_path.get(path_key(row["source_path"]))
                    require(found and found["id"] not in seen and row.get("sha256") == found["sha256"]
                            and row.get("size") == found["size"], "图片缺失、重复或内容变化")
                    require(row.get("file_id") == found["file_id"],
                            f"确认清单中的原图身份已变化，请重新核对：{Path(found['source_path']).name}")
                    seen.add(found["id"])
                    n = row["position"]
                    if n is not None:
                        slot(n)
                    assignments[found["id"]] = {"id": found["id"], "color": row["color"], "position": n}
            else:
                require(data.get("folder_name") == Path(state["root"]).name, "清单文件夹名称不一致")
                root = Path(state['root'])
                legacy_v1 = data['format_version'] == 1
                actual = {}
                for row in state['files']:
                    path = Path(row['source_path'])
                    if path.is_relative_to(root) and (not legacy_v1 or path.suffix.lower() in image_zip.V1_PHOTO_EXT):
                        actual[path.relative_to(root).as_posix()] = row
                inventory_only = image_zip.legacy_inventory_only(root, data)
                records = [row for row in data.get("files", []) if row['path'] not in inventory_only]
                require(len(records) == len(actual), "旧清单图片数量不一致")
                seen = set()
                for row in records:
                    f = actual.get(row["path"])
                    require(f and row["path"] not in seen and f["sha256"] == row.get("sha256") and f["size"] == row.get("size"), "旧清单图片缺失或内容变化")
                    require("file_id" not in row or row["file_id"] == f["file_id"],
                            f"旧清单中的图片身份已变化，请重新核对：{row['path']}")
                    seen.add(row["path"])
                if not legacy_v1 and data.get('kind') == 'confirmed' and data.get('operation') == 'order-and-rename':
                    image_zip.confirmed_groups(data, actual.keys() | inventory_only)
                restored_ids = {row['id'] for row in actual.values()}
                assignments = {uid: {'id': uid, 'color': row['color'],
                                     'position': row['position'] if save and uid not in restored_ids else None}
                               for uid, row in by_id.items()}
                chosen = set()
                sequence_marks = legacy_sequence_marks(data, save)
                positions = {}
                for group in data.get("groups", []):
                    slots = group.get("slots", {})
                    require(isinstance(slots, dict), "旧清单槽位记录无效")
                    occupied = set()
                    for rank, path in enumerate(group["order"], 1):
                        require(path in actual and path not in chosen, "旧清单源图重复或不存在")
                        chosen.add(path)
                        if path in slots:
                            n = legacy_position(slots[path], group["label"], sequence_marks.get(path))
                        else:
                            require(legacy_v1 or rank <= 100, f"旧清单缺少可核实的槽位：{path}")
                            n = rank
                        if not legacy_v1:
                            positions[path] = (group["label"], n)
                        require(n not in occupied, f"旧清单中颜色 {group['label']} 的槽位重复")
                        occupied.add(n)
                        f = actual[path]
                        if n > 9:
                            require(save, "旧确认清单包含 PT09 或更后槽位，请先恢复为草稿并核对额外图后重新确认")
                            overflow.append(f["id"])
                            n = None
                        assignments[f["id"]] = {"id": f["id"], "color": group["label"], "position": n}
                image_zip.verify_v2_positions(data, positions)
                if data["format_version"] == 1:
                    unassigned = restore_v1_membership(data, actual, assignments, inventory_only, save)
                    if unassigned:
                        overflow = [uid for uid in overflow if uid not in unassigned]
                for uid in overflow:
                    assignments[uid] = assignments.pop(uid)
            # Restoring a layout keeps the draft's confirmed report. A CLI
            # run from an approved manifest can still use its frozen report.
            version = data.get("catalog_version") if not save else None
            if version:
                self.catalog(version)
                state["catalog_version"] = version
            ui = dict(data.get("ui", {}))
            ui.setdefault("drag_behavior", "insert")
            if data["format_version"] == 2:
                for old, current in (("extra", "extra_colors"), ("active", "active_color")):
                    if old in ui:
                        ui.setdefault(current, ui[old])
            payload = {**ui, "revision": state["revision"], "layout": list(assignments.values()),
                       "catalog_version": state["catalog_version"], "product": self.import_product(state, data),
                       "confirm_product": False}
            restored = (self.update(session_id, payload, preserve_scope=True, save=save) if preserve_scope
                        else self.update(session_id, payload, save=save))
            warnings = []
            if unassigned:
                warnings.append(f"旧草稿中 {len(unassigned)} 张图片的颜色名称无效，已移到待指定颜色的额外区。")
            if overflow:
                warnings.append(f"已恢复九格内的原槽位和空格。旧清单有 {len(overflow)} 张图片超出九格，已按清单顺序放在额外区。请在整理或出图前核对。")
            return {**restored, "restore_warning": " ".join(warnings)} if warnings else restored
