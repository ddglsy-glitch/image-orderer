"""Persistent, local-only image identities and nine-slot layouts."""
from __future__ import annotations

import copy
import hashlib
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import catalog_data
import image_zip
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


class DraftUnavailable(InputError):
    pass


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
    return [int(p) if p.isdecimal() else p.casefold() for p in re.split(r"(\d+)", value)]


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


def position(value):
    require(isinstance(value, str) and (value == "MAIN" or re.fullmatch(r"PT0[1-8]", value)), f"超出九个位置或槽位无效：{value}")
    return 1 if value == "MAIN" else int(value[2:]) + 1


def infer_product(catalog, folder_name):
    match = re.match(r"^[A-Za-z]+\d[A-Za-z0-9_]*", folder_name)
    if match:
        try:
            return catalog_data.resolve_product(catalog, match[0])
        except InputError:
            pass
    return ""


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


def path_key(path):
    return os.path.normcase(str(Path(path).absolute())).casefold()


def photo_inventory(rows, path_field="source_path"):
    return {path_key(row[path_field]): (row["file_id"], row["size"], row["sha256"]) for row in rows}


def restore_v1_membership(data, actual, assignments):
    """Restore the color of ranked, excluded and waiting images in a v1 layout."""
    labels, membership = {}, {}

    def assign(path, group_id):
        require(isinstance(path, str) and path in actual and (group_id is None or group_id in labels),
                "旧清单颜色分组无效")
        require(membership.setdefault(path, group_id) == group_id, "旧清单图片分组冲突")

    for group in data.get("groups", []):
        group_id = group.get("id")
        require(isinstance(group_id, str) and group_id and group_id not in labels, "旧清单颜色分组无效")
        labels[group_id] = group["label"]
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
    for path, group_id in membership.items():
        assignments[actual[path]["id"]]["color"] = labels.get(group_id)


def check_file(row, allowed):
    path = Path(row["source_path"])
    resolved = path.resolve()
    require(any(resolved.is_relative_to(root) for root in allowed), f"图片超出已选择目录：{path}")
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


class Sessions:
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
        self.workspace = Path(workspace).resolve()
        self.directory = self.workspace / "sessions-v3"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.busy = set()
        self.catalog_cache = {}

    def file(self, session_id):
        require(isinstance(session_id, str) and re.fullmatch(r"[0-9a-f]{32}", session_id), "无效任务标识")
        return self.directory / session_id / "session.json"

    def load(self, session_id):
        path = self.file(session_id)
        require(path.is_file(), "找不到这个任务，请重新选择目录")
        return load_json(path)

    def persist(self, state):
        with self.lock, self.lock_root(state['root']):
            path = self.file(state["session_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            state["updated_at"] = now()
            durable_json(path, state)

    def catalog(self, version=None):
        if version is None:
            pointer = self.workspace / "catalog-current.json"
            if not pointer.exists():
                return {"version": None, "source": {}, "products": {}, "sku_lookup": {}, "all_colors": []}
            version = load_json(pointer)["version"]
        require(isinstance(version, str) and re.fullmatch(r"[0-9a-f]{16}", version), "无效商品数据版本")
        if version not in self.catalog_cache:
            path = self.workspace / "catalogs" / version / "catalog.json"
            require(path.is_file(), "任务所用的商品数据版本找不到")
            self.catalog_cache[version] = load_json(path)
        return self.catalog_cache[version]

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

    def open_root(self, root, *, paths=None, session_id=None, initial_rows=None, receipt=None,
                  product_override=None, catalog_version=None, product_inventory=None, product_proof=None,
                  file_snapshot=None):
        root = Path(root).resolve()
        require(root.is_dir(), "原图目录不存在")
        require(not self.workspace.is_relative_to(root), "请选择商品图片目录，不能选择包含工作流自身的目录")
        root_file_id = identity(root)
        catalog = self.catalog(catalog_version)
        product = infer_product(catalog, root.name) if product_override is None else product_override
        colors = list(catalog["products"].get(product, {}).get("colors", {}))
        known = colors or list(dict.fromkeys([c[0] for c in BASIC_COLORS] + catalog["all_colors"]))
        files, counters = [], {}
        candidates = recursive_files(root, image_zip.PHOTO_EXT) if paths is None else paths
        for path in sorted(candidates, key=lambda p: natural(p.relative_to(root).as_posix())):
            if path.suffix.lower() not in image_zip.PHOTO_EXT or paths is not None and not path.is_file():
                continue
            row = initial_rows[path_key(path)] if initial_rows is not None else scan_photo(path, root, known)
            color = row["color"]
            key = catalog_data.color_spelling(color) if color else None
            n = counters.get(key, 0) + 1 if key and row["supported"] else None
            if n is not None:
                counters[key] = n
            row["position"] = n if n and n <= 9 else None
            files.append(row)
        require(files, "这个目录没有可识别的图片文件")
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
        require(identity(root) == root_file_id, '原图目录在读取期间已变化，请重新打开')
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
        root = Path(state["root"])
        actual = {path_key(p) for p in recursive_files(root, image_zip.PHOTO_EXT)}
        expected = {path_key(f["source_path"]) for f in state["files"] if Path(f["source_path"]).resolve().is_relative_to(root.resolve())}
        require(actual == expected, "原目录图片清单变化，请重新读取目录或恢复对应草稿")

    def update(self, session_id, payload, *, save=True):
        with self.lock, self.lock_session(session_id):
            require(session_id not in self.busy, "该任务正在执行，请稍候")
            state = self.load(session_id)
            require(payload.get("revision") == state["revision"], "页面数据已过期，请刷新任务后重试")
            rows = payload.get("layout")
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
                original[uid].update(color=color, position=n)
            version = payload.get("catalog_version", state["catalog_version"])
            if version:
                self.catalog(version)
            product = payload.get("product", state["product"])
            if product != state["product"]:
                data = self.catalog(version)
                product = catalog_data.resolve_product(data, product)
            extra = payload.get("extra_colors", state["extra_colors"])
            require(isinstance(extra, list) and all(isinstance(c, str) and color_key(c) for c in extra), "新增颜色列表无效")
            state.update(product=product, catalog_version=version, extra_colors=list(dict.fromkeys(extra)),
                         mode="click" if payload.get("mode") == "click" else "drag",
                         display="slots" if payload.get("display") == "slots" else "numbers",
                         active_color=payload.get("active_color"))
            if save:
                state["revision"] += 1
                self.persist(state)
            return state

    def export(self, state, *, confirmed=False):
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

    def import_order(self, session_id, data, *, preserve_scope=False, save=True, expected_revision=None):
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
            actual = {Path(f["source_path"]).relative_to(Path(state["root"])).as_posix(): f
                      for f in state["files"] if Path(f["source_path"]).is_relative_to(Path(state["root"]))}
            by_id = {f["id"]: f for f in state["files"]}
            assignments = {}
            if data["format_version"] == 3:
                require(data.get("source_root") == state["root"], "清单原图目录不一致，请选择正确目录")
                source_records = data.get("files", [])
                by_path = {path_key(f["source_path"]): f for f in state["files"]}
                require(len(source_records) == len(state["files"]), "图片数量不一致")
                seen = set()
                for row in source_records:
                    found = by_path.get(path_key(row["source_path"]))
                    require(found and found["id"] not in seen and row.get("sha256") == found["sha256"]
                            and row.get("size") == found["size"], "图片缺失、重复或内容变化")
                    require(row.get("file_id") == found["file_id"],
                            f"确认清单中的原图身份已变化，请重新核对：{Path(found['source_path']).name}")
                    seen.add(found["id"])
                    n = row.get("position")
                    if n is not None:
                        slot(n)
                    assignments[found["id"]] = {"id": found["id"], "color": row.get("color"), "position": n}
            else:
                require(data.get("folder_name") == Path(state["root"]).name, "清单文件夹名称不一致")
                records = data.get("files", [])
                require(len(records) == len(actual), "旧清单图片数量不一致")
                seen = set()
                for row in records:
                    f = actual.get(row["path"])
                    require(f and row["path"] not in seen and f["sha256"] == row.get("sha256") and f["size"] == row.get("size"), "旧清单图片缺失或内容变化")
                    seen.add(row["path"])
                assignments = {f["id"]: {"id": f["id"], "color": f["color"], "position": None} for f in state["files"]}
                chosen = set()
                for group in data.get("groups", []):
                    for i, path in enumerate(group["order"]):
                        require(path in actual and path not in chosen, "旧清单源图重复或不存在")
                        chosen.add(path)
                        n = position(group.get("slots", {}).get(path, slot(i + 1)))
                        f = actual[path]
                        assignments[f["id"]] = {"id": f["id"], "color": group["label"], "position": n}
                if data["format_version"] == 1:
                    restore_v1_membership(data, actual, assignments)
            version = data.get("catalog_version")
            if version:
                self.catalog(version)  # Verify before updating the stored session.
                state["catalog_version"] = version
            ui = dict(data.get("ui", {}))
            if data["format_version"] == 2:
                for old, current in (("extra", "extra_colors"), ("active", "active_color")):
                    if old in ui:
                        ui.setdefault(current, ui[old])
            # Update operates on the stored version; persist the catalog pin only after all layout checks succeed.
            payload = {**ui, "revision": state["revision"], "layout": list(assignments.values()),
                       "catalog_version": version or state["catalog_version"], "product": self.import_product(state, data),
                       "confirm_product": False}
            if not save:
                return (self.update(session_id, payload, preserve_scope=True, save=False) if preserve_scope
                        else self.update(session_id, payload, save=False))
            updated = (self.update(session_id, payload, preserve_scope=True) if preserve_scope
                       else self.update(session_id, payload))
            if version:
                updated["catalog_version"] = version
                self.persist(updated)
            return updated
