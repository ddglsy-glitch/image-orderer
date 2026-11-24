"""Local-only, byte-preserving image ZIP preparation. Python 3.11+."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import unicodedata
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

VERSION = "2.0.0"
SUPPORTED = {".jpg", ".jpeg", ".png", ".bmp"}
PHOTO_EXT = SUPPORTED | {".webp", ".gif", ".tif", ".tiff", ".heic", ".heif", ".avif", ".svg", ".jfif", ".psd", ".ico", ".raw", ".dng"}
MAX_FILES = 1000
MAX_BYTES = 900_000_000  # Strictly below 900 MB, including ZIP overhead.
JSON_IO_LOCK = threading.RLock()


class InputError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InputError(message)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_json(path):
    with JSON_IO_LOCK:
        raw = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(raw)


def write_json(path, value):
    with JSON_IO_LOCK:
        Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def color_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum())


def safe_source(root, relative):
    require(isinstance(relative, str) and relative and "\\" not in relative and ":" not in relative,
            f"无效相对路径：{relative!r}")
    posix = PurePosixPath(relative)
    require(not posix.is_absolute() and all(p not in {".", ".."} for p in relative.split("/"))
            and str(posix) == relative, f"无效相对路径：{relative}")
    path = root.joinpath(*posix.parts)
    require(path.resolve().is_relative_to(root), f"文件超出图片目录：{relative}")
    require(path.is_file(), f"源文件缺失：{relative}")
    return path


def validate_order(root, order, *, selected_files=False):
    root = Path(root).resolve()
    require(root.is_dir(), "图片目录不存在")
    require(isinstance(order, dict) and order.get("format") == "glassbox-image-order"
            and type(order.get("format_version")) is int and order["format_version"] in {1, 2},
            "不支持的排序单格式或版本")
    require(order.get("kind") == "confirmed", "这是草稿，请在网页逐组确认并导出已确认排序单")
    require(order.get("folder_name") == root.name, "排序单的文件夹名称与当前目录不一致")
    if order["format_version"] == 1:
        require(order.get("unassigned") == [], "还有未分组图片")
    else:
        require(order.get("unmarked_policy") == "keep" and isinstance(order.get("untouched"), list),
                "缺少未标记图片的保留说明")
    records = order.get("files")
    require(isinstance(records, list) and records, "排序单没有图片")
    files = {}
    for record in records:
        require(isinstance(record, dict), "无效的图片记录")
        relative = record.get("path")
        path = safe_source(root, relative)
        require(relative not in files, f"排序单重复源文件：{relative}")
        require(path.suffix.lower() in PHOTO_EXT, f"非图片文件：{relative}")
        require(type(record.get("size")) is int and path.stat().st_size == record["size"],
                f"源文件大小已变化：{relative}")
        require(isinstance(record.get("sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", record["sha256"]), f"缺少有效 SHA-256：{relative}")
        require(sha256(path) == record["sha256"], f"源文件内容已变化：{relative}")
        files[relative] = {**record, "source": path}
    if not selected_files:
        current = {p.relative_to(root).as_posix() for p in root.rglob("*")
                   if p.is_file() and p.suffix.lower() in PHOTO_EXT}
        require(current == set(files), "目录图片清单变化，请重新选目录并确认。新增："
                + ", ".join(sorted(current - set(files))) + "；缺失：" + ", ".join(sorted(set(files) - current)))
    groups = order.get("groups")
    require(isinstance(groups, list) and groups, "没有颜色分组")
    seen, ids, keys = set(), set(), set()
    selected = 0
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
        for relative in ordered:
            require(files[relative]["source"].suffix.lower() in SUPPORTED,
                    f"无法打包的图片格式，请先明确排除：{relative}")
        selected += len(ordered)
    if order["format_version"] == 2:
        for relative in order["untouched"]:
            require(isinstance(relative, str) and relative in files and relative not in seen,
                    f"未标记图片重复或不存在：{relative}")
            seen.add(relative)
    require(seen == set(files), "有图片未编号或未明确保留/排除")
    require(selected > 0, "所有图片均被排除，无图可打包")
    return root, files, groups


SIZES = {"XS", "S", "M", "L", "XL", "XXL", "XXXL", "XXXXL", "XXXXXL", "XXS", "2XS",
         "2XL", "3XL", "4XL", "5XL", "6XL", "ONESIZE", "FREE", "FREESIZE", "OS"}


def sku_color(sku, spu):
    sku, spu = str(sku).strip(), str(spu).strip()
    if not sku.casefold().startswith(spu.casefold()):
        return None
    remainder = sku[len(spu):]
    if not remainder or remainder[0] not in "-_ #":
        return None  # ME12 must not match ME123.
    segments = [s.strip() for s in remainder.lstrip("-_ #").split("-") if s.strip()]
    for i in range(len(segments) - 1, -1, -1):
        token = re.sub(r"[ _#]", "", segments[i]).upper()
        if token in SIZES or re.fullmatch(r"(?:X{1,5}[SL]|\d{1,2}X?[SL]|\d{2,3})", token):
            segments = segments[:i]
            break
    while len(segments) > 1 and re.fullmatch(r"(?:\d+|[A-Z]{1,2}\d*|\d+[A-Z]{1,2})", segments[0].upper()):
        segments.pop(0)
    return "-".join(segments)


def read_mapping(path, spu=None, sheet=None, *, exact_product=False):
    path = Path(path)
    if path.suffix.lower() == ".json":
        value = load_json(path)
        require(isinstance(value, dict), "ASIN 映射应为颜色到 ASIN 列表的 JSON 对象")
        return value
    require(path.suffix.lower() == ".xlsx", "映射只支持 JSON 或 .xlsx（旧 .xls 请另存为 .xlsx）")
    require(isinstance(spu, str) and spu.strip(), "Excel 映射必须明确提供 --spu，不能猜测款号")
    try:
        import openpyxl
    except ImportError as exc:
        raise InputError("读取 Excel 需要独立环境中的 openpyxl==3.1.5，见 Skill 用法") from exc
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet:
            require(sheet in workbook.sheetnames, f"工作表不存在：{sheet}")
        ws = workbook[sheet] if sheet else workbook.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        headers = [str(x or "").strip().casefold() for x in next(rows, ())]
        for key in ("asin", "sku", "msku"):
            require(headers.count(key) <= 1, f"重复表头：{key}")
        require("asin" in headers and ("sku" in headers or "msku" in headers), "Excel 需要 ASIN 和 SKU/MSKU 表头")
        matches, spellings = [], set()
        for n, row in enumerate(rows, 2):
            def cell(name):
                return str(row[headers.index(name)] or "").strip() if name in headers else ""
            sku, msku = cell("sku"), cell("msku")
            prefixes = {s[:len(spu)] for s in (sku, msku) if s and sku_color(s, spu) is not None}
            if not prefixes:
                continue
            spellings.update(prefixes)
            matches.append((n, sku, msku, cell("asin"), prefixes))
        exact_product = exact_product or len(spellings) > 1
        output = {}
        for n, sku, msku, asin, prefixes in matches:
            if exact_product and spu not in prefixes:
                continue
            require(not (sku and msku and sku != msku), f"第 {n} 行 SKU 与 MSKU 冲突")
            label = sku_color(sku or msku, spu)
            require(label, f"第 {n} 行无法从 SKU 提取颜色")
            require(asin, f"第 {n} 行 ASIN 为空")
            output.setdefault(label, []).append(asin)
        require(output, f"未找到款号 {spu} 的映射")
        return output
    finally:
        workbook.close()


def normalize_mapping(mapping, groups):
    require(isinstance(mapping, dict), "无效 ASIN 映射")
    wanted = {color_key(g["label"]): g["label"] for g in groups}
    result, source_keys, asin_colors = {}, {}, {}
    for label, values in mapping.items():
        key = color_key(label)
        # Excel can include other colors of the same SPU; only requested colors are expanded.
        if key not in wanted:
            continue
        require(key not in source_keys or source_keys[key] == label, f"映射颜色标准化后冲突：{label}")
        source_keys[key] = label
        if isinstance(values, str):
            values = [values]
        require(isinstance(values, list) and values, f"颜色没有 ASIN：{label}")
        result.setdefault(key, [])
        for value in values:
            require(isinstance(value, str), f"ASIN 应为文本：{label}")
            asin = value.strip().upper()
            require(re.fullmatch(r"[A-Z0-9]{10}", asin), f"无效或空 ASIN：{value!r}（{label}）")
            require(asin not in asin_colors or asin_colors[asin] == key, f"同一 ASIN 分配到不同颜色：{asin}")
            asin_colors[asin] = key
            if asin not in result[key]:
                result[key].append(asin)
    for group in groups:
        if group["order"]:
            require(color_key(group["label"]) in result, f"缺少颜色 ASIN：{group['label']}")
    return result


def make_plan(root, order, mapping, mode="full", slots=None, numbering="sequential", *, selected_files=False):
    root, files, groups = validate_order(root, order, selected_files=selected_files)
    mapping = normalize_mapping(mapping, groups)
    require(mode in {"full", "aux"}, "无效图包模式")
    require(numbering in {"sequential", "source-minus-one"}, "无效编号模式")
    embedded_slots = order.get("format_version") == 2 and all(isinstance(g.get("slots"), dict) for g in groups)
    require(mode != "aux" or slots is not None or embedded_slots, "仅附图任务必须提供 --slots 明确指定 PT 槽位")
    if slots is not None:
        require(isinstance(slots, dict), "槽位映射应为颜色到“源文件路径: 槽位”的对象")
        require(set(slots) == {g["label"] for g in groups if g["order"]}, "槽位映射颜色必须与选中的颜色一致")
    entries, names = [], set()
    for group in groups:
        label, ordered = group["label"], group["order"]
        if not ordered:
            continue
        if slots is not None:
            require(isinstance(slots[label], dict) and set(slots[label]) == set(ordered),
                    f"槽位映射必须逐图覆盖已选图片：{label}")
        elif embedded_slots:
            require(set(group["slots"]) == set(ordered), f"内嵌槽位必须逐图覆盖已选图片：{label}")
        for rank, relative in enumerate(ordered):
            if slots is not None:
                slot = slots[label][relative]
            elif embedded_slots:
                slot = group["slots"][relative]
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


def write_archives(entries, directory, resolve_source, *, max_files=MAX_FILES, max_bytes=MAX_BYTES):
    """Write verified flat ZIPs into a caller-owned directory from resolved sources."""
    directory = Path(directory)
    batches = split_entries(entries, max_files, max_bytes)
    completed, partials, packages = [], [], []
    try:
        for index, batch in enumerate(batches, 1):
            archive = directory / f"images-{index:03d}.zip"
            temporary = directory / f"images-{index:03d}.zip.partial"
            require(not archive.exists() and not temporary.exists(), "ZIP 输出名已存在")
            partials.append(temporary)
            with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_STORED, allowZip64=False) as target:
                for entry in batch:
                    path = Path(resolve_source(entry))
                    digest, count = hashlib.sha256(), 0
                    with path.open("rb") as src, target.open(entry["target"], "w") as dst:
                        while chunk := src.read(1024 * 1024):
                            digest.update(chunk)
                            count += len(chunk)
                            dst.write(chunk)
                    require(digest.hexdigest() == entry["sha256"] and count == entry["size"],
                            f"打包过程中源文件变化：{entry['source']}")
            require(temporary.stat().st_size < max_bytes, "ZIP 实际大小超过上限")
            with zipfile.ZipFile(temporary) as check:
                require(check.namelist() == [e["target"] for e in batch], "ZIP 文件清单校验失败")
                for entry in batch:
                    with check.open(entry["target"]) as stream:
                        require(hashlib.file_digest(stream, "sha256").hexdigest() == entry["sha256"],
                                f"ZIP 内容校验失败：{entry['target']}")
            temporary.rename(archive)
            completed.append(archive)
            packages.append({"name": archive.name, "images": len(batch), "bytes": archive.stat().st_size,
                             "sha256": sha256(archive)})
        return packages
    except Exception:
        for path in completed + partials:
            path.unlink(missing_ok=True)
        raise


def build(root, order, mapping, output, *, mode="full", slots=None, numbering="sequential",
          max_files=MAX_FILES, max_bytes=MAX_BYTES, order_path=None, mapping_path=None, slots_path=None, selected_files=False):
    plan = make_plan(root, order, mapping, mode, slots, numbering, selected_files=selected_files)
    batches = split_entries(plan["entries"], max_files, max_bytes)
    output = Path(output).resolve()
    source_root = Path(plan["root"])
    require(not output.is_relative_to(source_root), "输出目录必须位于原图片目录之外")
    output.mkdir(parents=True, exist_ok=True)
    job = output / (datetime.now().strftime("image-zip-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    job.mkdir(exist_ok=False)
    write_json(job / "order.json", order)
    write_json(job / "mapping.json", mapping)
    if slots is not None:
        write_json(job / "slots.json", slots)
    write_json(job / "plan.json", plan)
    report = {"status": "building", "tool_version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
              "image_count": plan["image_count"], "packages": [], "input_sha256": {
                  "order": sha256(order_path) if order_path else None,
                  "mapping": sha256(mapping_path) if mapping_path else None,
                  "slots": sha256(slots_path) if slots_path else None,
              }}
    report_path = job / "report.json"
    write_json(report_path, report)
    completed = []
    try:
        report["packages"] = write_archives(plan["entries"], job, lambda entry: safe_source(source_root, entry["source"]),
                                              max_files=max_files, max_bytes=max_bytes)
        completed = [job / p['name'] for p in report['packages']]
        report["status"] = "passed"
        write_json(report_path, report)
    except Exception as exc:
        # Only remove archives created in this unique job, never source files or older results.
        for path in completed + list(job.glob("*.partial")):
            path.unlink(missing_ok=True)
        report.update(status="failed", error=str(exc), packages=[])
        write_json(report_path, report)
        raise
    return job, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "build"])
    parser.add_argument("--root", required=True)
    parser.add_argument("--order", required=True)
    parser.add_argument("--mapping", required=True)
    parser.add_argument("--spu")
    parser.add_argument("--sheet")
    parser.add_argument("--mode", choices=["full", "aux"], default="full")
    parser.add_argument("--slots", help="JSON: 颜色 -> {源图相对路径: MAIN/PTxx}")
    parser.add_argument("--numbering", choices=["sequential", "source-minus-one"], default="sequential")
    parser.add_argument("--output", help="Required for build; must be outside the source folder")
    parser.add_argument("--max-files", type=int, default=MAX_FILES)
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    args = parser.parse_args()
    try:
        order = load_json(args.order)
        mapping = read_mapping(args.mapping, args.spu, args.sheet)
        slots = load_json(args.slots) if args.slots else None
        if args.command == "check":
            plan = make_plan(args.root, order, mapping, args.mode, slots, args.numbering)
            batches = split_entries(plan["entries"], args.max_files, args.max_bytes)
            result = {"status": "passed", "image_count": plan["image_count"], "package_count": len(batches),
                      "entries": plan["entries"]}
        else:
            require(args.output, "build 必须指定 --output")
            job, report = build(args.root, order, mapping, args.output, mode=args.mode, slots=slots,
                                numbering=args.numbering, max_files=args.max_files, max_bytes=args.max_bytes,
                                order_path=args.order, mapping_path=args.mapping, slots_path=args.slots)
            result = {"output": str(job), **report}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (InputError, OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
