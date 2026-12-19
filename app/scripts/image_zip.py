"""Local-only, byte-preserving image ZIP preparation. Python 3.11+."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import threading
import unicodedata
import uuid
import zipfile
import zlib
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from path_identity import local_input_path

VERSION = "2.0.0"
SUPPORTED = {".jpg", ".jpeg", ".png", ".bmp"}
V1_PHOTO_EXT = SUPPORTED | {".webp", ".gif", ".tif", ".tiff", ".heic", ".heif", ".avif", ".svg"}
PHOTO_EXT = V1_PHOTO_EXT | {".jfif", ".psd", ".ico", ".raw", ".dng"}
REPORT_EXT = {".txt", ".tsv", ".csv", ".xlsx"}
CHILD_ASIN_HEADERS = {"childasin", "子asin", "子体asin"}
ASIN_HEADERS = {"asin", "asin1", "商品asin"} | CHILD_ASIN_HEADERS
MAX_FILES = 1000
MAX_BYTES = 900_000_000  # Strictly below 900 MB, including ZIP overhead.
JSON_IO_LOCK = threading.RLock()


class InputError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InputError(message)


@contextmanager
def open_source(path, row):
    with local_input_path(path).open("rb") as stream:
        if "file_id" in row:
            stat = os.fstat(stream.fileno())
            require([stat.st_dev, stat.st_ino] == row["file_id"], f"入包图片的身份已变化，请重新核对：{path}")
        yield stream


def content_entry(row):
    # Output receipts identify published bytes. A source ID belongs to the read operation.
    return {key: value for key, value in row.items() if key != 'file_id'}


def delivery_plan(plan):
    return {**plan, 'entries': [content_entry(row) for row in plan['entries']]}


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def local_input_digest(path):
    return sha256(local_input_path(path))


def load_json(path):
    with JSON_IO_LOCK:
        raw = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(raw)


def require_order_operation(order):
    if order.get('format_version') in (3, 4, 5, 6) and 'rename_targets' in order:
        require(order.get('operation') == 'rename-only', '含改名目标的清单必须明确指定 rename-only，请重新核对清单')


def confirmed_preview(record, preview_id):
    require(isinstance(record, dict) and record.get('preview_id') == preview_id, '预览编号与记录不一致，请重新预览')
    return record


def write_json(path, value):
    with JSON_IO_LOCK:
        Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_verified_input(path, read, *args, **kwargs):
    digest = local_input_digest(path)
    value = read(local_input_path(path), *args, **kwargs)
    require(local_input_digest(path) == digest, f"读取期间输入文件发生变化：{Path(path).name}")
    return value, digest


def verify_inputs(paths, digests):
    for key, path in paths.items():
        if path:
            require(local_input_digest(path) == digests[key], f"打包输入文件发生变化，请重新核对：{Path(path).name}")


def color_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum())


def color_spelling(value):
    """Compare cosmetic spelling differences while preserving punctuation."""
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _relative_source_path(root, relative):
    require(isinstance(relative, str) and relative and "\\" not in relative and ":" not in relative,
            f"无效相对路径：{relative!r}")
    posix = PurePosixPath(relative)
    require(not posix.is_absolute() and all(p not in {".", ".."} for p in relative.split("/"))
            and str(posix) == relative, f"无效相对路径：{relative}")
    return root.joinpath(*posix.parts)


def safe_source(root, relative):
    path = _relative_source_path(root, relative)
    require(local_input_path(path).is_relative_to(root), f"文件超出图片目录：{relative}")
    require(path.is_file(), f"源文件缺失：{relative}")
    return path


def validate_order(root, order, *, selected_files=False, verify_files=True):
    return _order_inputs(local_input_path(root), order, selected_files=selected_files, verify_files=verify_files)


def legacy_inventory_only(root, order, *, verify_files=True, whole_directory=True):
    """Verify filenames the original offline pages mistook for photo extensions."""
    from source_scan import legacy_bare_photo_name, recursive_files

    extensions = V1_PHOTO_EXT if order['format_version'] == 1 else PHOTO_EXT
    extras = {}
    for row in order.get('files', []):
        relative = row['path']
        if legacy_bare_photo_name(PurePosixPath(relative).name, extensions):
            require(relative not in extras, '旧清单重复源文件：' + relative)
            extras[relative] = row
    if order.get('inventory_policy') is not None:
        require(not extras, '清单含非图片文件：' + ', '.join(extras))
        return set()
    if not extras and order.get('tool_version') not in {'1.0.0', '2.0.0'}:
        return set()

    if verify_files and whole_directory:
        current = {path.relative_to(root).as_posix() for path in recursive_files(root, extensions, legacy_bare_only=True)}
        require(current == extras.keys(), '旧清单所含无扩展名文件已变化：' + ', '.join(sorted(current ^ extras.keys())))
    if not extras:
        return set()
    selected, retained = set(), set()
    for group in order.get('groups', []):
        selected.update(group['order'])
        selected.update(group.get('slots', {}))
        retained.update(group.get('excluded', []))
    if order['format_version'] == 1 and order.get('kind') == 'draft':
        retained.update(order.get('unassigned', []))
        retained.update(order.get('membership', {}))
    if order['format_version'] == 2 and order.get('unmarked_policy') == 'keep':
        retained.update(order.get('untouched', []))
    for rename in order.get('renames', []):
        selected.update((rename['source'], rename['target']))
    ui = order.get('ui', {})
    selected.update(ui.get('checked', []))
    selected.update(path for path, _ in ui.get('marks', []))
    for relative, row in extras.items():
        require(relative in retained and relative not in selected,
                '无图片扩展名的文件只能明确保留或排除，请取消选择：' + relative)
        require(type(row.get('size')) is int and row['size'] >= 0 and isinstance(row.get('sha256'), str)
                and re.fullmatch(r'[0-9a-f]{64}', row['sha256']), '旧清单保留文件记录不完整：' + relative)
        if verify_files:
            path = safe_source(root, relative)
            require(path.resolve() == path, '旧清单保留文件路径已变化：' + relative)
            with open_source(path, row) as stream:
                before = os.fstat(stream.fileno())
                require(before.st_size == row.get('size') and hashlib.file_digest(stream, 'sha256').hexdigest() == row.get('sha256'),
                        '旧清单保留文件大小或内容变化：' + relative)
                after = os.fstat(stream.fileno())
                require(os.path.samestat(after, path.lstat()) and (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                        (after.st_size, after.st_mtime_ns, after.st_ctime_ns), '读取期间旧清单保留文件已变化：' + relative)
    return set(extras)


def _order_inputs(root, order, *, selected_files=False, verify_files):
    if verify_files:
        require(root.is_dir(), "图片目录不存在")
    require(isinstance(order, dict) and order.get("format") == "glassbox-image-order"
            and type(order.get("format_version")) is int and order["format_version"] in {1, 2},
            "不支持的排序单格式或版本")
    require(order.get("kind") == "confirmed", "这是草稿，请在网页逐组确认并导出已确认排序单")
    require(order.get("folder_name") == root.name, "排序单的文件夹名称与当前目录不一致")
    photo_extensions = V1_PHOTO_EXT if order["format_version"] == 1 else PHOTO_EXT
    if order["format_version"] == 1:
        require(order.get("unassigned") == [], "还有未分组图片")
    records = order.get("files")
    require(isinstance(records, list) and records, "排序单没有图片")
    inventory_only = legacy_inventory_only(root, order, verify_files=verify_files, whole_directory=not selected_files)
    files = {}
    for record in records:
        require(isinstance(record, dict), "无效的图片记录")
        relative = record.get("path")
        path = safe_source(root, relative) if verify_files else _relative_source_path(root, relative)
        require(relative not in files, f"排序单重复源文件：{relative}")
        require(relative in inventory_only or path.suffix.lower() in photo_extensions, f"非图片文件：{relative}")
        require(type(record.get("size")) is int and record["size"] >= 0, f"源文件大小已变化：{relative}")
        require(isinstance(record.get("sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", record["sha256"]), f"缺少有效 SHA-256：{relative}")
        if verify_files and relative not in inventory_only:
            with open_source(path, record) as stream:
                info = os.fstat(stream.fileno())
                require(info.st_size == record["size"], f"源文件大小已变化：{relative}")
                require(hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"], f"源文件内容已变化：{relative}")
                if "file_id" in record:
                    require(os.path.samestat(info, path.stat()), f"入包图片的身份已变化，请重新核对：{relative}")
        files[relative] = {**record, "source": path}
    if verify_files and not selected_files:
        from source_scan import recursive_files

        current = {p.relative_to(root).as_posix() for p in recursive_files(root, photo_extensions)}
        expected = set(files) - inventory_only
        require(current == expected, "目录图片清单变化，请重新选目录并确认。新增："
                + ", ".join(sorted(current - expected)) + "；缺失：" + ", ".join(sorted(expected - current)))
    return root, files, confirmed_groups(order, files)


def confirmed_groups(order, files):
    """Verify the selected and retained partition against the already checked inventory."""
    normal_rename = order.get('format_version') == 2 and order.get('operation') == 'order-and-rename'
    groups = order.get("groups")
    require(isinstance(groups, list) and groups, "没有颜色分组")
    seen, ids, keys = set(), set(), set()
    selected = set()
    for group in groups:
        require(isinstance(group, dict), "无效分组")
        gid, label = group.get("id"), group.get("label")
        require(isinstance(gid, str) and gid and gid not in ids, "颜色分组 ID 重复或为空")
        require(isinstance(label, str) and color_key(label) and color_key(label) not in keys,
                f"颜色名为空或标准化后冲突：{label!r}；请分开处理不同款号/同名颜色目录")
        ids.add(gid)
        keys.add(color_key(label))
        require(group.get("confirmed") is True and bool(group.get("confirmed_at")), f"颜色尚未确认：{label}")
        ordered, excluded = group.get("order"), group.get("excluded")
        require(isinstance(ordered, list) and isinstance(excluded, list) and ordered + excluded,
                f"颜色没有图片或清单无效：{label}")
        for relative in ordered + excluded:
            require(isinstance(relative, str) and relative in files and relative not in seen,
                    f"源图重复使用、同时排除或不存在：{relative}")
            seen.add(relative)
        selected.update(ordered)
        if normal_rename and 'slots' in group:
            require(isinstance(group['slots'], dict) and group['slots'].keys() <= set(ordered),
                    f"内嵌槽位包含本组以外的图片：{label}")
        for relative in ordered:
            require(PurePosixPath(relative).suffix.lower() in SUPPORTED,
                    f"无法打包的图片格式，请先明确排除：{relative}")
    if order["format_version"] == 2:
        require(order.get("unmarked_policy") == "keep" and isinstance(order.get("untouched"), list),
                "缺少未标记图片的保留说明")
        for relative in order["untouched"]:
            require(isinstance(relative, str) and relative in files and relative not in seen,
                    f"未标记图片重复或不存在：{relative}")
            seen.add(relative)
    require(seen == set(files), "有图片未编号或未明确保留/排除")
    require(selected, "所有图片均被排除，无图可打包")
    if normal_rename:
        renames = order.get('renames')
        require(isinstance(renames, list) and all(isinstance(row, dict) and isinstance(row.get('source'), str)
                and isinstance(row.get('target'), str) for row in renames)
                and len(renames) == len(selected) and {row['source'] for row in renames} == selected,
                '改名清单必须逐图对应所有已标记图片，不能重复或遗漏')
        ui = order.get('ui', {})
        require(isinstance(ui, dict), '清单中的界面设置无效')
        if 'marks' in ui:
            marks = ui['marks']
            require(isinstance(marks, list) and all(isinstance(row, list) and len(row) == 2
                    and isinstance(row[0], str) and isinstance(row[1], dict) for row in marks)
                    and len(marks) == len(selected) and {row[0] for row in marks} == selected,
                    '保存的图片标记与已确认分组不一致，不能重复或遗漏')
    return groups


SIZES = {"XS", "S", "M", "L", "XL", "XXL", "XXXL", "XXXXL", "XXXXXL", "XXS", "2XS",
         "2XL", "3XL", "4XL", "5XL", "6XL", "ONESIZE", "FREE", "FREESIZE", "OS"}


COLOR_PREFIXES = {"DK", "LT"}  # Dark and light are color modifiers, not style codes.
SKU_SEPARATORS = "-_ #"
STANDARD_SKU_PRODUCT = re.compile(r"^([A-Za-z]+\d[A-Za-z0-9_]*)-")
WORKBOOK_SKU_PRODUCT = re.compile(r"^([A-Za-z]+\d[A-Za-z0-9_]*)[- #]")


def standard_sku_product(sku):
    match = STANDARD_SKU_PRODUCT.match(sku)
    return match[1] if match else None


def _size_token(segment, has_color):
    token = re.sub(r"[ _#]", "", segment).upper()
    if (token in SIZES or has_color and (token == "F" or re.fullmatch(r"\d", token))
            or re.fullmatch(r"(?:X{1,5}[SL]|\d{1,2}(?:X[SL]?|[SL])|\d{2,3})", token)):
        return token
    return ""


def _sku_edition(segments):
    """Remove a relisting or other trailing marker without swallowing the size."""
    # A version followed by *anything* else is irregular, even if that
    # extra segment looks like another valid size. MFN is filtered upstream.
    for i in range(2, len(segments)):
        if re.fullmatch(r"T\d{2}", segments[i].upper()) and _size_token(segments[i - 1], True):
            edition = "-".join(segments[i:]).upper()
            del segments[i:]
            return edition
    if segments and re.fullmatch(r"T\d{2}", segments[-1].upper()):
        return segments.pop().upper()
    if len(segments) < 3:
        return ""
    # A terminal size can follow a numeric color or a compound color.
    # A second number *after* a size (e.g. Blue-L-1) is a review marker.
    if _size_token(segments[-1], True) and not segments[-1].isdigit():
        return ""
    for i in range(len(segments) - 2, 0, -1):
        if not _size_token(segments[i], True):
            continue
        # Preserve known compound colors such as Red-S-Green. Case alone
        # cannot distinguish a color word from an unknown edition code.
        from session_v3 import BASIC_COLORS
        colors = {name.casefold() for name, _ in BASIC_COLORS}
        if all(token.casefold() in colors for token in segments[i + 1:]):
            return ""
        edition = "-".join(segments[i + 1:]).upper()
        del segments[i + 1:]
        return edition
    return ""


def sku_variant_details(sku, spu):
    """Keep the full seller color alongside the compatibility label for filenames."""
    sku, spu = str(sku).strip(), str(spu).strip()
    if not sku.casefold().startswith(spu.casefold()):
        return None, (), "", "", None
    remainder = sku[len(spu):]
    if not remainder or remainder[0] not in SKU_SEPARATORS:
        return None, (), "", "", None  # ME12 must not match ME123.
    segments = [s.strip() for s in remainder.lstrip(SKU_SEPARATORS).split("-") if s.strip()]
    # The fulfillment suffix does not depend on whether the SKU names a size.
    if len(segments) > 1 and segments[-1].upper() in {"FBA", "FBM"}:
        segments.pop()
    version = _sku_edition(segments)
    size = _size_token(segments[-1], len(segments) > 1) if segments else ""
    if size:
        segments.pop()
        if len(segments) >= 2 and (segments[-1].upper(), size) in {("S", "M"), ("L", "XL")}:
            size = segments.pop().upper() + "-" + size
    full = "-".join(segments)
    uncertain = []
    while len(segments) > 1:
        prefix = segments[0].upper()
        if prefix in COLOR_PREFIXES or not re.fullmatch(r"(?:\d+|[A-Z]{1,2}\d*|\d+[A-Z]{1,2})", prefix):
            break
        segments.pop(0)
        if prefix.isalpha():
            uncertain.append(prefix)
    return "-".join(segments), tuple(uncertain), size, version, full


def sku_variant(sku, spu):
    return sku_variant_details(sku, spu)[:4]


def sku_color(sku, spu):
    return sku_variant(sku, spu)[0]


def workbook_sku_product(sku, known):
    match = WORKBOOK_SKU_PRODUCT.match(sku)
    if match and color_key(sku_color(sku, match[1]) or ""):
        return match[1]
    return next((sku[:i] for i in range(len(sku) - 1, 0, -1)
                 if sku[i] in SKU_SEPARATORS and sku[:i].casefold() in known), None)


def ambiguous_color_variants(sku_products):
    groups, prefix_colors = {}, {}
    for sku, product in sku_products:
        color, prefixes, _, _ = sku_variant(sku, product)
        if not color:
            continue
        key = color_key(color)
        variants = groups.setdefault((product, key), {})
        variants.setdefault(prefixes, set()).add(sku)
        for prefix in prefixes:
            prefix_colors.setdefault((product, prefix), set()).add(key)
    return {sku for (product, _), variants in groups.items() if len(variants) > 1
            for prefixes, skus in variants.items()
            if any(len(prefix_colors[(product, prefix)]) == 1 for prefix in prefixes)
            for sku in skus}


@contextmanager
def xlsx_workbook(path, *, reset_dimensions=True):
    """Open a local workbook and translate corrupt workbook data into an input error."""
    try:
        from openpyxl.utils.exceptions import InvalidFileException
        from readonly_xlsx import open_workbook
    except (ImportError, OSError) as exc:
        raise InputError("无法载入 Excel 读取组件，请重新运行「安装图序.cmd」。") from exc
    try:
        with Path(path).open("rb") as stream, open_workbook(stream) as workbook:
            # Used-range metadata can be smaller than the actual sheet.
            if reset_dimensions:
                for worksheet in workbook.worksheets:
                    worksheet.reset_dimensions()
            yield workbook
    except InputError:
        raise
    except (zipfile.BadZipFile, zlib.error, InvalidFileException, EOFError, IndexError, KeyError, RuntimeError,
            SyntaxError, TypeError, ValueError) as exc:
        raise InputError(f"无法读取 XLSX 文件「{Path(path).name}」。请确认文件完整，或在 Excel 中重新另存为 .xlsx。") from exc


def header_key(value):
    return color_key(value)


def report_header(rows):
    return next((cells for _, cells in rows if any(str(cell).strip() for cell in cells if cell is not None)), [])


def asin_text(value):
    text = str(value).strip()
    # Keep malformed source data legible without manufacturing a different ASIN.
    return text.upper() if re.fullmatch(r"[A-Za-z0-9]{10}", text) else text


def asin_column_values(row, columns):
    return {asin_text(row[i]) if i < len(row) and row[i] is not None else ""
            for i in columns}


def _mapping_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"临时 JSON 映射中颜色重复：{key}")
        result[key] = value
    return result


def asin_color_conflicts(rows):
    entries = {}
    for product, color, asin in rows:
        asin = asin_text(asin)
        if product and color and re.fullmatch(r'[A-Z0-9]{10}', asin):
            entries.setdefault(asin, {}).setdefault((product, color_spelling(color)), color)
    return {asin: [(product, color) for (product, _), color in matches.items()]
            for asin, matches in entries.items()
            if len({color for _, color in matches}) > 1}


def cross_product_asin_conflicts(rows):
    return {asin: pairs for asin, pairs in asin_color_conflicts(rows).items()
            if len({product for product, _ in pairs}) > 1}


def asin_conflict_message(asin, pairs):
    if len({product for product, _ in pairs}) == 1:
        return f'同一 ASIN 对应多个颜色：{asin}'
    labels = ' / '.join(f'{product} · {color}' for product, color in sorted(pairs))
    return f'同一 ASIN 在不同款号对应不同颜色：{asin}（{labels}）'


def require_unambiguous_asins(conflicts, mapping, colors=None):
    wanted = None if colors is None else {color_spelling(color) for color in colors}
    for label, asins in mapping.items():
        if wanted is None or color_spelling(label) in wanted:
            for value in asins:
                if pairs := conflicts.get(asin_text(value)):
                    raise InputError(asin_conflict_message(asin_text(value), pairs))


def _workbook_variants(matches, product):
    """Classify the entire style before filtering the requested photo colors."""
    from sku_rules import classify_variants

    variants = {}
    for _, skus, asins, members in matches:
        sole = next(iter(asins)) if len(skus) == len(asins) == 1 else ""
        for sku in members:
            row = variants.setdefault(sku, {
                "seller_sku": sku, "spu": product, "color": sku_color(sku, product) or "",
                "asin": sole, "usable": bool(re.fullmatch(r"[A-Z0-9]{10}", sole)),
            })
            if row["asin"] != sole:
                row["usable"] = False
    manual = classify_variants(list(variants.values()))
    require(product not in manual,
            f"款号 {product} 的短前缀与颜色有歧义，请在桌面手动导入图片颜色与 ASIN，或提供明确的 JSON 映射")
    return variants


def read_mapping(path, spu=None, sheet=None, *, exact_product=False, colors=None, known_products=()):
    path = local_input_path(path)
    require(sheet is None or sheet and path.suffix.lower() == '.xlsx', '--sheet 仅用于指定临时 XLSX 映射的工作表')
    if path.suffix.lower() == ".json":
        with JSON_IO_LOCK:
            raw = path.read_text(encoding="utf-8-sig")
        value = json.loads(raw, object_pairs_hook=_mapping_object)
        require(isinstance(value, dict), "ASIN 映射应为颜色到 ASIN 列表的 JSON 对象")
        return value
    require(path.suffix.lower() == ".xlsx", "映射只支持 JSON 或 .xlsx（旧 .xls 请另存为 .xlsx）")
    require(isinstance(spu, str) and spu.strip(), "Excel 映射必须明确提供 --spu，不能猜测款号")
    spu = spu.strip()
    product_key = spu.casefold()
    confirmed_products, variants = {product_key}, set()
    for name in known_products:
        key = name.casefold()
        confirmed_products.add(key)
        if key == product_key:
            variants.add(name)
    if len(variants) > 1:
        require(spu in variants, "该款号有多个大小写写法，请明确确认清单中的款号")
        exact_product = True
    wanted = None if colors is None else {color_spelling(color) for color in colors}
    with xlsx_workbook(path) as workbook:
        worksheets = workbook.worksheets
        require(worksheets, "Excel 没有可读取的工作表")
        if sheet:
            require(sheet in {worksheet.title for worksheet in worksheets}, f"工作表不存在：{sheet}")
        ws = workbook[sheet] if sheet else worksheets[0]
        rows = enumerate(ws.iter_rows(values_only=True), 1)
        headers = [header_key(cell or "") for cell in report_header(rows)]
        from catalog_data import SKU_HEADERS
        from sku_rules import ignored

        for key in dict.fromkeys(headers):
            if key == "asin" or key in SKU_HEADERS:
                require(headers.count(key) <= 1, f"重复表头：{key}")
        child_columns = [i for i, key in enumerate(headers) if key in CHILD_ASIN_HEADERS]
        require(len(child_columns) <= 1, "Excel 有多个子 ASIN 列，请保留需要使用的一列")
        asin_columns = child_columns or [i for i, key in enumerate(headers) if key in ASIN_HEADERS]
        sku_columns = [i for i, key in enumerate(headers) if key in SKU_HEADERS]
        require(asin_columns and sku_columns, "Excel 需要子 ASIN 和 SKU/MSKU 表头")

        worksheet_rows, recognized, column_conflicts = [], [], {}
        explicit_products = {}
        for n, row in rows:
            values = (str(row[i] or "").strip() for i in sku_columns if i < len(row))
            skus = tuple(dict.fromkeys(value for value in values if value))
            if not skus or all(ignored(value) for value in skus):
                continue
            asins = asin_column_values(row, asin_columns)
            if len(asins) > 1 or len(skus) > 1:
                reason = "ASIN 列不一致" if len(asins) > 1 else "SKU 列不一致"
                for value in asins - {""}:
                    column_conflicts.setdefault(value, (n, reason))
            worksheet_rows.append((n, skus, asins))
            for value in skus:
                if value not in explicit_products:
                    explicit_products[value] = workbook_sku_product(value, ())
        known = confirmed_products | {product.casefold() for product in explicit_products.values() if product}
        products = {sku: product or workbook_sku_product(sku, known) for sku, product in explicit_products.items()}

        matches, spellings, ambiguous_products = [], set(), {}
        for n, skus, asins in worksheet_rows:
            for value in skus:
                inferred = products.get(value)
                if not inferred or inferred.casefold() in confirmed_products:
                    continue
                # An unconfirmed longer code may be a shorter product followed
                # by a compound color, e.g. ME25_Dark-Blue-M.
                for index, char in enumerate(inferred):
                    prefix = value[:index]
                    if char != '_' or prefix.casefold() not in confirmed_products:
                        continue
                    alternate = sku_color(value, prefix)
                    if not alternate or color_spelling(alternate) == color_spelling(sku_color(value, inferred)):
                        continue
                    message = f'第 {n} 行 SKU 的款号与颜色分界有歧义：{value}，请核对款号并提供明确颜色的 JSON 映射'
                    if prefix.casefold() == product_key and (wanted is None or color_spelling(alternate) in wanted):
                        raise InputError(message)
                    for asin in asins - {""}:
                        ambiguous_products.setdefault(asin, message)
            if len(asins) == len(skus) == 1 and (product := products[skus[0]]):
                recognized.append((product, sku_color(skus[0], product), next(iter(asins))))
            # An underscore can separate a legacy color or be part of a full
            # product code. Keep a recognized full product out of shorter SKUs.
            members = tuple(value for value in skus
                            if (sku_color(value, spu) is not None and (products[value] or spu).casefold() == product_key)
                            or (value.upper().startswith('FFO-') and sku_color(value[4:], spu) is not None))
            if members:
                spellings.update(value[:len(spu)] for value in members if sku_color(value, spu) is not None)
                matches.append((n, skus, asins, members))
        exact_product = exact_product or len(spellings) > 1
        matches = [row for row in matches if not exact_product or any(
            value.startswith(spu) or value[4:].startswith(spu) and value.upper().startswith('FFO-') for value in row[-1])]
        # Only a SKU with one verified child ASIN can establish that a short prefix
        # spans several colors. Out-of-scope rows may contain empty or conflicting columns.
        variants = _workbook_variants(matches, spu)
        ambiguous = ambiguous_color_variants((sku, spu) for sku, item in variants.items()
                                             if item["usable"] and item["sku_role"] == "child")
        output, asin_by_sku, color_labels = {}, {}, {}
        selected_asins = set()

        def add_asin(label, asin):
            spelling = color_spelling(label)
            output.setdefault(color_labels.setdefault(spelling, label), []).append(asin)

        for n, skus, asins, members in matches:
            asin = next(iter(asins)) if len(asins) == 1 else ""
            variant = variants[members[0]]
            if len(skus) == 1 and variant["sku_role"] in {"ignored", "superseded"}:
                continue
            if wanted is not None:
                labels = dict.fromkeys(variants[value]["color"] for value in members)
                if not any(label and color_spelling(label) in wanted for label in labels):
                    # Keep other colors' ASINs available for cross-color conflict checks.
                    for label in labels:
                        if label and asin:
                            add_asin(label, asin)
                    continue
            require(len(asins) == 1, f"第 {n} 行 ASIN 列不一致，请只保留确认的子 ASIN 列")
            require(len(skus) == 1, f"第 {n} 行 SKU 列不一致，请只保留确认的 SKU 列")
            seller_sku = skus[0]
            require(seller_sku not in ambiguous, f"第 {n} 行 SKU 的短前缀与颜色有歧义：{seller_sku}，请用明确颜色的 JSON 映射")
            label = variant["color"]
            require(label, f"第 {n} 行无法从 SKU 提取颜色")
            require(asin, f"第 {n} 行 ASIN 为空")
            require(re.fullmatch(r"[A-Z0-9]{10}", asin), f"无效或空 ASIN：{asin!r}（第 {n} 行）")
            require(asin_by_sku.setdefault(seller_sku, asin) == asin,
                    f"第 {n} 行 SKU 对应多个 ASIN：{seller_sku}")
            if variant["sku_role"] == "review":
                raise InputError(f"第 {n} 行 {seller_sku}，{variant['review_reason']}。请在桌面核对或使用明确颜色的 JSON 映射")
            add_asin(label, asin)
            selected_asins.add(asin)
        require(output, f"未找到款号 {spu} 的映射")
        for asin in selected_asins:
            if asin in ambiguous_products:
                raise InputError(ambiguous_products[asin])
        overlap = selected_asins & column_conflicts.keys()
        if overlap:
            (row, reason), asin = min((column_conflicts[asin], asin) for asin in overlap)
            raise InputError(f"第 {row} 行 {reason}，涉及本次所选 ASIN：{asin}，请核对映射表")
        recognized.extend((spu, label, asin) for label, asins in output.items() for asin in asins)
        require_unambiguous_asins(cross_product_asin_conflicts(recognized), output, colors)
        return output


def normalize_mapping(mapping, groups, *, other="本次未输出的颜色", legacy_color_match=False):
    require(isinstance(mapping, dict), "无效 ASIN 映射")
    wanted = [group["label"] for group in groups if group["order"]]
    candidates = {color_key(label): [] for label in wanted}
    for label in mapping:
        key = color_key(label)
        if key in candidates:
            candidates[key].append(label)

    selected = {}
    for label in wanted:
        key = color_key(label)
        names = candidates[key]
        require(names, f"缺少颜色 ASIN：{label}")
        spelling = color_spelling(label)
        exact = [name for name in names if color_spelling(name) == spelling]
        require(exact or legacy_color_match, f"映射颜色与排图颜色存在标点冲突，请按实际名称填写：{label}")
        matches = exact or names
        require(len(matches) == 1, f"映射颜色标准化后冲突：{' / '.join(matches)}")
        require(key not in selected or selected[key] == matches[0], f"所选颜色标准化后冲突：{label}")
        selected[key] = matches[0]

    result, asin_colors = {}, {}
    for key, label in selected.items():
        values = mapping[label]
        if isinstance(values, str):
            values = [values]
        require(isinstance(values, list) and values, f"颜色没有 ASIN：{label}")
        result[key] = []
        for value in values:
            require(isinstance(value, str), f"ASIN 应为文本：{label}")
            asin = asin_text(value)
            require(re.fullmatch(r"[A-Z0-9]{10}", asin), f"无效或空 ASIN：{value!r}（{label}）")
            require(asin not in asin_colors or asin_colors[asin] == key, f"同一 ASIN 分配到不同颜色：{asin}")
            asin_colors[asin] = key
            if asin not in result[key]:
                result[key].append(asin)
    selected_names = set(selected.values())
    for label, values in mapping.items():
        if label in selected_names:
            continue
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            require(not any(isinstance(value, str) and asin_text(value) in asin_colors for value in values),
                    f"所选 ASIN 同时对应{other}，须先核对冲突")
    return result

def verify_v2_positions(order, positions):
    """Check each explicit or inferred slot against independently saved marks and rename targets."""
    if not positions or order.get("kind") != "confirmed" or order.get("format_version") != 2:
        return
    message = "第 2 版确认单的槽位或顺排结果与原标记不一致。请重新导出清单，或打包时用 --slots 明确指定："
    for rename in order.get("renames", []):
        relative = rename["source"]
        if relative not in positions:
            continue
        if order.get("operation") != "order-and-rename" and "slot" not in rename and "color" not in rename:
            continue  # A filename replacement alone does not confirm a slot.
        color, position = positions[relative]
        slot = "MAIN" if position == 1 else f"PT{position - 1:02d}"
        path = PurePosixPath(relative)
        target = path.with_name(f"{color}-{position}{path.suffix}").as_posix()
        require(rename.get("color", color) == color and rename.get("slot", slot) == slot
                and rename.get("target") == target, message + relative)

    ui = order.get("ui", {})
    marks = ui.get("marks", []) if isinstance(ui, dict) else []
    for item in marks:
        if not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str) or item[0] not in positions:
            continue
        relative, mark = item
        color, position = positions[relative]
        require(isinstance(mark, dict) and mark.get("color") == color and type(mark.get("position")) is int
                and mark["position"] == position, message + relative)


def make_plan(root, order, mapping, mode="full", slots=None, numbering="sequential", *, selected_files=False):
    from image_validation import require_image

    root, files, groups = validate_order(root, order, selected_files=selected_files)
    for group in groups:
        for relative in group["order"]:
            require_image(files[relative]["source"])
    plan = _assemble_plan(root, files, groups, order, mapping, mode, slots, numbering)
    if order["format_version"] == 2 and slots is None:
        positions = {entry["source"]: (entry["color"], 1 if entry["slot"] == "MAIN" else int(entry["slot"][2:]) + 1)
                     for entry in plan["entries"]}
        verify_v2_positions(order, positions)
    return plan


def _assemble_plan(root, files, groups, order, mapping, mode, slots, numbering, *, legacy_color_match=False):
    mapping = normalize_mapping(mapping, groups, legacy_color_match=legacy_color_match)
    require(mode in {"full", "aux"}, "无效图包模式")
    require(numbering in {"sequential", "source-minus-one"}, "无效编号模式")
    embedded = order.get("format_version") == 2
    require(mode != "aux" or slots is not None or
            (embedded and all(isinstance(group.get("slots"), dict) for group in groups if group["order"])),
            "仅附图任务必须提供 --slots 明确指定 PT 槽位")
    if slots is not None:
        require(isinstance(slots, dict), "槽位映射应为颜色到“源文件路径: 槽位”的对象")
        require(set(slots) == {g["label"] for g in groups if g["order"]}, "槽位映射颜色必须与选中的颜色一致")
    entries, names = [], set()
    for group in groups:
        label, ordered = group["label"], group["order"]
        if not ordered:
            continue
        group_slots = None
        if slots is not None:
            group_slots = slots[label]
            require(isinstance(group_slots, dict) and set(group_slots) == set(ordered),
                    f"槽位映射必须逐图覆盖已选图片：{label}")
        elif embedded and "slots" in group:
            group_slots = group["slots"]
            require(isinstance(group_slots, dict) and set(group_slots) == set(ordered),
                    f"内嵌槽位必须逐图覆盖已选图片：{label}")
        for rank, relative in enumerate(ordered):
            if group_slots is not None:
                slot = group_slots[relative]
            elif numbering == "source-minus-one":
                n = files[relative].get("source_number")
                require(type(n) is int and n >= 1, f"缺少原编号：{relative}")
                slot = "MAIN" if n == 1 else f"PT{n - 1:02d}"
            else:
                slot = "MAIN" if rank == 0 else f"PT{rank:02d}"
            require(isinstance(slot, str) and (slot == "MAIN" or re.fullmatch(r"PT(?:0[1-9]|[1-9][0-9])", slot)),
                    f"无效槽位（支持 MAIN、PT01–PT99）：{slot}")
            require(mode != "aux" or slot != "MAIN", "仅附图任务不能包含 MAIN")
            for asin in mapping[color_key(label)]:
                record = files[relative]
                target = f"{asin}.{slot}{record['source'].suffix.lower()}"
                # Detect duplicate slot even when JPG/PNG extensions differ.
                identity = (asin, slot)
                require(identity not in names, f"重复目标槽位：{asin}.{slot}")
                names.add(identity)
                entries.append({"source": relative, "target": target, "sha256": record["sha256"],
                                "size": record["size"], "color": label, "asin": asin, "slot": slot})
                if "file_id" in record:
                    entries[-1]["file_id"] = record["file_id"]
    return {"tool_version": VERSION, "root": str(root), "mode": mode, "numbering": numbering,
            "mapping": mapping, "entries": entries, "image_count": len(entries)}


def split_entries(entries, max_files=MAX_FILES, max_bytes=MAX_BYTES):
    require(type(max_files) is int and 1 <= max_files <= MAX_FILES, "每包张数上限应在 1–1000")
    require(type(max_bytes) is int and 22 < max_bytes <= MAX_BYTES, "每包字节上限不得超过 900000000")
    batches, batch, used = [], [], 22
    for entry in entries:
        # ZIP_STORED: local header + central directory + UTF-8 archive name (ASCII here).
        cost = entry["size"] + 76 + 2 * len(entry["target"].encode("utf-8"))
        require(cost + 22 < max_bytes, f"单张图片超过每包容量：{entry['source']}")
        if batch and (len(batch) >= max_files or used + cost >= max_bytes):
            batches.append(batch)
            batch, used = [], 22
        batch.append(entry)
        used += cost
    if batch:
        batches.append(batch)
    return batches


@contextmanager
def _tracked_archive_writer(path, created):
    from picture_move import open_new_writer

    with open_new_writer(path) as stream:
        created[path] = None
        try:
            yield stream
        finally:
            # Fingerprint even an incomplete archive on the original writer's handle.
            stream.flush()
            stream.seek(0)
            info = os.fstat(stream.fileno())
            created[path] = {'file_id': [info.st_dev, info.st_ino], 'birthtime_ns': getattr(info, 'st_birthtime_ns', None),
                             'size': info.st_size, 'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}


def _discard_created_archives(created, error):
    from picture_move import remove_file_verified

    retained = []
    for path, receipt in created.items():
        try:
            if receipt is None:
                if os.path.lexists(path):
                    retained.append(str(path))
            else:
                remove_file_verified(path, receipt)
        except FileNotFoundError:
            if os.path.lexists(path):
                retained.append(str(path))
        except (OSError, ValueError):
            retained.append(str(path))
    created.clear()
    if retained:
        return InputError(f"{error}。无法核验或清理的 ZIP 已保留：" + "、".join(retained))
    return error


def write_archives(entries, directory, resolve_source, *, max_files=MAX_FILES, max_bytes=MAX_BYTES,
                   created_files=None):
    """Write verified flat ZIPs into a caller-owned directory from resolved sources."""
    from picture_move import move_picture_verified, remove_file_verified

    directory = local_input_path(directory)
    batches = split_entries(entries, max_files, max_bytes)
    created = {} if created_files is None else created_files
    packages = []
    try:
        for index, batch in enumerate(batches, 1):
            archive = directory / f"images-{index:03d}.zip"
            temporary = directory / f"images-{index:03d}.zip.partial"
            require(local_input_path(archive) == archive and local_input_path(temporary) == temporary
                    and not archive.exists() and not archive.is_symlink() and not temporary.exists(), "ZIP 输出名已存在")
            with _tracked_archive_writer(temporary, created) as output:
                with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as target:
                    for entry in batch:
                        path = Path(resolve_source(entry))
                        digest, count = hashlib.sha256(), 0
                        with open_source(path, entry) as src, target.open(entry["target"], "w") as dst:
                            while chunk := src.read(1024 * 1024):
                                digest.update(chunk)
                                count += len(chunk)
                                dst.write(chunk)
                        require(digest.hexdigest() == entry["sha256"] and count == entry["size"],
                                f"打包过程中源文件变化：{entry['source']}")
                require(output.tell() < max_bytes, "ZIP 实际大小超过上限")
                with zipfile.ZipFile(output) as check:
                    require(check.namelist() == [e["target"] for e in batch], "ZIP 文件清单校验失败")
                    for entry in batch:
                        with check.open(entry["target"]) as stream:
                            require(hashlib.file_digest(stream, "sha256").hexdigest() == entry["sha256"],
                                    f"ZIP 内容校验失败：{entry['target']}")
            receipt = created[temporary]
            if os.name == 'nt':
                move_picture_verified(temporary, archive, receipt)
            else:
                os.link(temporary, archive)
                created[archive] = receipt
                remove_file_verified(temporary, receipt)
            created[archive] = receipt
            del created[temporary]
            packages.append({"name": archive.name, "images": len(batch), "bytes": receipt["size"],
                             "sha256": receipt["sha256"]})
        return packages
    except Exception as exc:
        raise _discard_created_archives(created, exc)


def check_legacy_mapping_asins(workspace, order, plan, mapping_path):
    product = order.get('product')
    if not product or not mapping_path:
        return []
    from catalog_data import require_temporary_asin_ownership
    from workflow import pinned_catalog

    catalog, _, _ = pinned_catalog(workspace, order, optional=True)
    if catalog is None:
        return []  # Legacy offline orders may have no local report at all.
    colors = dict.fromkeys(entry['color'] for entry in plan['entries'])
    selected = {color: plan['mapping'][color_key(color)] for color in colors}
    return require_temporary_asin_ownership(catalog, product, selected)


def legacy_package_publication(workspace, order, plan):
    product = order.get('product')
    if not product:
        return nullcontext  # Unbound offline orders can use an explicit ASIN mapping.
    from session_v3 import identity
    from session_v33 import Sessions

    evidence = Sessions(workspace)
    root = Path(plan['root'])
    selected = {}
    for entry in plan['entries']:
        relative = entry['source']
        if relative not in selected:
            source = safe_source(root, relative)
            selected[relative] = {'source': str(source), 'file_id': identity(source),
                                  'size': entry['size'], 'sha256': entry['sha256']}

    def verify():
        for relative, row in selected.items():
            require(identity(safe_source(root, relative)) == row['file_id'], f'入包图片的身份已变化，请重新核对：{relative}')
        evidence.check_legacy_package_sources(product, order.get('catalog_version'), selected.values())

    verify()
    return lambda: evidence.verify_product_for_publication(verify)


def build(root, order, mapping, output, *, mode="full", slots=None, numbering="sequential",
          max_files=MAX_FILES, max_bytes=MAX_BYTES, order_path=None, mapping_path=None, slots_path=None,
          selected_files=False, input_hashes=None, publication=nullcontext, legacy_workspace=None, mapping_sheet=None):
    output = local_input_path(output)
    paths = {"order": order_path, "mapping": mapping_path, "slots": slots_path}
    digests = dict(input_hashes or {})
    for key, path in paths.items():
        if key not in digests:
            digests[key] = sha256(path) if path else None
    verify_inputs(paths, digests)
    plan = make_plan(root, order, mapping, mode, slots, numbering, selected_files=selected_files)
    new_asins = []
    if legacy_workspace is not None:
        new_asins = check_legacy_mapping_asins(legacy_workspace, order, plan, mapping_path)
        publication = legacy_package_publication(legacy_workspace, order, plan)
    batches = split_entries(plan["entries"], max_files, max_bytes)
    source_root = Path(plan["root"])
    from session_v3 import require_output_outside_sources
    require_output_outside_sources(output, source_root)
    verify_inputs(paths, digests)
    output.mkdir(parents=True, exist_ok=True)
    job = output / (datetime.now().strftime("image-zip-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    job.mkdir(exist_ok=False)
    write_json(job / "order.json", order)
    write_json(job / "mapping.json", mapping)
    if slots is not None:
        write_json(job / "slots.json", slots)
    write_json(job / "plan.json", plan)
    report = {"status": "building", "tool_version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
              "image_count": plan["image_count"], "packages": [], "input_sha256": digests}
    if new_asins:
        report['new_asins'] = new_asins
    if mapping_sheet is not None:
        report['mapping_sheet'] = mapping_sheet
    report_path = job / "report.json"
    write_json(report_path, report)
    created = {}
    try:
        report["packages"] = write_archives(plan["entries"], job, lambda entry: safe_source(source_root, entry["source"]),
                                              max_files=max_files, max_bytes=max_bytes, created_files=created)
        verify_inputs(paths, digests)
        with publication():
            report["status"] = "passed"
            write_json(report_path, report)
    except Exception as exc:
        error = _discard_created_archives(created, exc)
        report.update(status="failed", error=str(error), packages=[])
        write_json(report_path, report)
        raise error
    return job, report


def legacy_package_confirmation(order, plan, input_hashes, *, mapping_sheet=None):
    def digest(value):
        data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(data).hexdigest()

    confirmation = {'order_sha256': digest(order), 'plan_sha256': digest(plan), 'input_sha256': dict(input_hashes)}
    if mapping_sheet is not None:
        confirmation['mapping_sheet'] = mapping_sheet
    return confirmation


def recover_legacy_package(job, task):
    """Verify a committed legacy package without accessing its original inputs."""
    from archive_stage import direct_children, file_fingerprint, verify_zip

    job = Path(job)
    try:
        root = Path(task['root'])
        require(task['task_id'] == job.name and task['output'] == str(job) and job.resolve() == job
                and root.is_absolute() and re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{8}', job.name),
                '打包记录与批次目录不一致')
        folders = direct_children(job / 'packages')
        require(len(folders) == 1 and re.fullmatch(r'image-zip-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}', folders[0].name),
                '无法确定本批唯一的打包结果')
        folder = folders[0]
        members = {path.name for path in direct_children(folder)}
        order_path = job / 'input-order.json'
        require(order_path.resolve() == order_path, '打包清单路径不一致')
        order = load_json(order_path)
        require(order == load_json(folder / 'order.json') and task.get('product') == order.get('product')
                and task.get('catalog_version') == order.get('catalog_version'), '打包清单与批次确认记录不一致')
        report = load_json(folder / 'report.json')
        hashes = report['input_sha256']
        require(report['status'] == 'passed' and report['tool_version'] == VERSION
                and datetime.fromisoformat(report['created_at']) >= datetime.fromisoformat(task['created_at'])
                and set(hashes) == {'order', 'mapping', 'slots'}
                and all(isinstance(hashes[key], str) and re.fullmatch('[0-9a-f]{64}', hashes[key])
                        for key in ('order', 'mapping'))
                and (hashes['slots'] is None or isinstance(hashes['slots'], str)
                     and re.fullmatch('[0-9a-f]{64}', hashes['slots'])), '打包报告未完成或与输入记录不一致')
        slots = load_json(folder / 'slots.json') if hashes['slots'] is not None else None
        mapping = load_json(folder / 'mapping.json')
        plan = load_json(folder / 'plan.json')
        _, files, groups = _order_inputs(root, order, verify_files=False)
        expected = _assemble_plan(root, files, groups, order, mapping, plan['mode'], slots, 'sequential',
                                  legacy_color_match=True)
        require(plan == expected and report['image_count'] == plan['image_count'], '打包计划与确认清单不一致')
        sheet = report.get('mapping_sheet')
        require(sheet == task.get('mapping_sheet'), '打包工作表与批次确认记录不一致')
        if 'package_confirmation' in task:
            require(task['package_confirmation'] == legacy_package_confirmation(order, plan, hashes, mapping_sheet=sheet),
                    '打包报告与批次确认记录不一致')
        batches = split_entries(plan['entries'])
        packages = report['packages']
        names = [f'images-{index:03d}.zip' for index in range(1, len(batches) + 1)]
        metadata = {'order.json', 'mapping.json', 'plan.json', 'report.json'}
        if hashes['slots'] is not None:
            metadata.add('slots.json')
        require(batches and len(packages) == len(batches) and members == {*metadata, *names},
                '打包目录不完整或包含其他文件')
        for name, batch, item in zip(names, batches, packages):
            archive = folder / name
            before = file_fingerprint(archive)
            require(item['name'] == name and item['images'] == len(batch)
                    and item['bytes'] == archive.stat().st_size and item['sha256'] == sha256(archive),
                    'ZIP 文件与打包报告不一致')
            verify_zip(archive, batch)
            require(file_fingerprint(archive) == before, '核验期间 ZIP 文件发生变化')
        return folder, report, order
    except PermissionError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def main():
    from project_paths import DEFAULT_WORKSPACE
    from root_journal import transaction as source_transaction
    from workflow import pinned_catalog

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "build"])
    parser.add_argument("--root", required=True)
    parser.add_argument("--order", required=True)
    parser.add_argument("--mapping", required=True)
    parser.add_argument("--spu")
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE,
                        help="核对草稿款号所用的图序工作区，默认与桌面共用")
    parser.add_argument("--sheet")
    parser.add_argument("--mode", choices=["full", "aux"], default="full")
    parser.add_argument("--slots", help="JSON: 颜色 -> {源图相对路径: MAIN/PTxx}")
    parser.add_argument("--numbering", choices=["sequential", "source-minus-one"], default="sequential")
    parser.add_argument("--output", help="Required for build; must be outside the source folder")
    parser.add_argument("--max-files", type=int, default=MAX_FILES)
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    args = parser.parse_args()
    try:
        for source in (args.root, args.order, args.mapping, args.slots, args.workspace, args.output):
            if source:
                local_input_path(source)
        order, order_sha256 = read_verified_input(args.order, load_json)
        require(isinstance(order, dict), '清单必须是一个 JSON 对象')
        bound = order.get('product')
        require(bound is None or isinstance(bound, str), '确认清单款号无效')
        if bound and bound.strip() and args.spu is not None:
            require(args.spu == bound, '指定款号与确认清单不同，请重新确认清单')
        colors = [group['label'] for group in order.get('groups', []) if isinstance(group, dict) and group.get('order')]
        product = args.spu or bound
        known_products = ()
        if product and Path(args.mapping).suffix.lower() == '.xlsx':
            catalog, _, _ = pinned_catalog(args.workspace, order, optional=True)
            if catalog is not None:
                known_products = catalog['products']
        mapping, mapping_sha256 = read_verified_input(args.mapping, read_mapping, product, args.sheet,
                                                      exact_product=bool(bound and bound.strip()), colors=colors,
                                                      known_products=known_products)
        if product:
            order = {**order, 'product': product}
        slots, slots_sha256 = read_verified_input(args.slots, load_json) if args.slots else (None, None)
        paths = {"order": args.order, "mapping": args.mapping, "slots": args.slots}
        digests = {"order": order_sha256, "mapping": mapping_sha256, "slots": slots_sha256}
        with source_transaction(args.root):
            if args.command == "check":
                plan = make_plan(args.root, order, mapping, args.mode, slots, args.numbering)
                new_asins = check_legacy_mapping_asins(args.workspace, order, plan, args.mapping)
                legacy_package_publication(args.workspace, order, plan)
                batches = split_entries(plan["entries"], args.max_files, args.max_bytes)
                verify_inputs(paths, digests)
                result = {"status": "passed", "image_count": plan["image_count"], "package_count": len(batches),
                          "entries": plan["entries"]}
                if new_asins:
                    result['new_asins'] = new_asins
            else:
                require(args.output, "build 必须指定 --output")
                job, report = build(args.root, order, mapping, args.output, mode=args.mode, slots=slots,
                                    numbering=args.numbering, max_files=args.max_files, max_bytes=args.max_bytes,
                                    order_path=args.order, mapping_path=args.mapping, slots_path=args.slots,
                                    input_hashes=digests, legacy_workspace=args.workspace)
                result = {"output": str(job), **report}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (InputError, OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
