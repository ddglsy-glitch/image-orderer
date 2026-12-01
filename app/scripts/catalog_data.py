"""Versioned local seller-SKU / ASIN catalog. Never writes the source report."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import unicodedata
from codecs import getincrementaldecoder
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from image_zip import (CHILD_ASIN_HEADERS, InputError, ambiguous_color_variants, color_key, color_spelling, load_json,
                       report_header, require, sha256, sku_color, standard_sku_product, xlsx_workbook)
from rename_files import atomic_text_writer, durable_json, protect_output
from task_journal import transaction

CATALOG_REQUIRED = '请先导入并为当前草稿选择商品报告，再生成图片或 ZIP'
CLEANER_SCHEMA = 7
CHILD_ASIN_SCHEMA = 5
INCREMENTAL_SCHEMA = 2
NO_USABLE_MAPPINGS = "报告没有可用的款号颜色映射，请核对冲突；原有效报告保留"
NO_USABLE_INCREMENTAL_MAPPINGS = "增量报告没有可用的款号颜色映射，请核对问题行或冲突。原有效报告保留"
SKU_HEADERS = {"sellersku", "sellsku", "sku", "msku", "卖家sku", "商家sku", "卖家编码"}
ASIN_HEADERS = {"asin", "asin1", "商品asin"} | CHILD_ASIN_HEADERS


def now():
    return datetime.now(timezone.utc).isoformat()


def sheet_rows(sheet):
    for number, values in enumerate(sheet.iter_rows(values_only=True), 1):
        yield number, [str(value).strip() if value is not None else "" for value in values]


def text_report_delimiter(stream):
    quoted = quote_pending = False
    field_start = True
    meaningful = has_tab = False
    for line in stream:
        for char in line:
            if quote_pending:
                quote_pending = False
                if char == '"':
                    meaningful = True  # A doubled quote is literal field content.
                    continue
                quoted = False
            if quoted:
                quote_pending = char == '"'
                meaningful |= not quote_pending and bool(char.strip())
            elif char == "\t":
                has_tab = field_start = True
            elif char == ",":
                field_start = True
            else:
                quoted = field_start and char == '"'
                meaningful |= not quoted and bool(char.strip())
                field_start = False
        if not quoted:
            if meaningful:
                return "\t" if has_tab else ","
            field_start = True
            has_tab = False
    return "\t" if meaningful and has_tab else ","


def _report_text_encoding(source):
    with source.open('rb') as stream:
        prefix = stream.read(4)
        if prefix.startswith((b'\xff\xfe', b'\xfe\xff')):
            return 'utf-16'
        if prefix.startswith(b'\xef\xbb\xbf'):
            return 'utf-8-sig'
        # Choose the encoding before yielding rows, including when the first
        # non-ASCII character appears far beyond an ASCII header.
        decoder = getincrementaldecoder('utf-8')()
        try:
            decoder.decode(prefix)
            while chunk := stream.read(64 * 1024):
                decoder.decode(chunk)
            decoder.decode(b'', final=True)
        except UnicodeDecodeError:
            return 'gb18030'  # Includes the CP936 CSV emitted by Chinese Excel.
    return 'utf-8'


def numbered_report_rows(source):
    source = Path(source)
    suffix = source.suffix.lower()
    if suffix == ".xlsx":
        with xlsx_workbook(source) as book:
            require(book.worksheets, "报告没有可读取的工作表")
            yield from sheet_rows(book.worksheets[0])
        return
    encoding = _report_text_encoding(source)
    try:
        with source.open(encoding=encoding, newline="") as stream:
            delimiter = {".csv": ",", ".tsv": "\t"}.get(suffix)
            if delimiter is None:
                delimiter = text_report_delimiter(stream)
                stream.seek(0)
            reader = csv.reader(stream, delimiter=delimiter)
            number = 1
            for cells in reader:
                yield number, cells
                number = reader.line_num + 1
    except UnicodeDecodeError as exc:
        raise InputError('无法识别报告的文本编码。请另存为 CSV UTF-8 或 XLSX。') from exc
    except csv.Error as exc:
        raise InputError(f'无法读取报告「{source.name}」的文本字段。请检查超长字段或分隔符后重新导入。') from exc


def report_rows(source):
    for _, cells in numbered_report_rows(source):
        yield cells


def report_rows_with_sheets(source, sheet=None):
    if source.suffix.lower() != ".xlsx":
        return list(numbered_report_rows(source)), []
    with xlsx_workbook(source) as book:
        names = [worksheet.title for worksheet in book.worksheets]
        require(sheet is None or sheet in names, "工作表不存在")
        require(names, "报告没有可读取的工作表")
        return list(sheet_rows(book[sheet or names[0]])), names


def header_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum())


def report_columns(headers, sku_column=None, asin_column=None):
    keys = [header_key(header) for header in headers]
    sku_candidates = [i for i, key in enumerate(keys) if key in SKU_HEADERS]
    asin_candidates = [i for i, key in enumerate(keys) if key in ASIN_HEADERS]
    if sku_column is None and len(sku_candidates) == 1:
        sku_column = sku_candidates[0]
    if asin_column is None and len(asin_candidates) == 1:
        asin_column = asin_candidates[0]
    return sku_column, asin_column


def require_child_asin_header(headers, asin_column):
    require(type(asin_column) is int and 0 <= asin_column < len(headers), "必须选择有效的子 ASIN 列")
    keys = [header_key(header) for header in headers]
    selected = keys[asin_column]
    require("parent" not in selected and "父" not in headers[asin_column],
            "不能选择父 ASIN 列，请选择子 ASIN")
    require(selected not in ASIN_HEADERS - CHILD_ASIN_HEADERS or not CHILD_ASIN_HEADERS.intersection(keys),
            "报告已有明确的子 ASIN 列，请选择子 ASIN 列")


def clean_selected_rows(headers, rows, sku_column, asin_column):
    require(type(sku_column) is int and type(asin_column) is int and sku_column != asin_column
            and all(0 <= i < len(headers) for i in (sku_column, asin_column)),
            "SKU 与子 ASIN 必须选择两个不同的有效列")
    require_child_asin_header(headers, asin_column)
    selected = ((number, [row[i] if i < len(row) else "" for i in (sku_column, asin_column)]) for number, row in rows)
    return clean_rows(["seller-sku", "asin1"], selected)


def clean_report(source):
    rows = numbered_report_rows(source)
    headers = report_header(rows)
    if any(header_key(header) in CHILD_ASIN_HEADERS for header in headers):
        sku_column, asin_column = report_columns(headers)
        require(sku_column is not None and asin_column is not None,
                "无法唯一识别 SKU 或子 ASIN 列，请用 report-preview 选择列后导入")
        return clean_selected_rows(headers, rows, sku_column, asin_column)
    return clean_rows(headers, rows)


def clean_rows(headers, rows):
    headers = [h.strip().casefold() for h in headers]
    sku_columns = [i for i, h in enumerate(headers) if h in {"seller-sku", "sellsku", "seller_sku", "sku", "msku"}]
    asin_columns = [i for i, h in enumerate(headers) if h in {"asin1", "asin"}]
    require(sku_columns and asin_columns, "报告需要 seller-sku / SKU / MSKU 与 asin1 / ASIN 列")
    records, issues = [], []
    sku_asins = defaultdict(set)
    for number, cells in rows:
        if not any(cells):
            continue
        def values(columns):
            return {cells[i].strip() for i in columns if i < len(cells) and cells[i].strip()}
        skus, asins = values(sku_columns), values(asin_columns)
        sku, asin = next(iter(sorted(skus)), ""), next(iter(sorted(asins)), "").upper()
        entry = {"seller_sku": sku, "asin": asin, "spu": "", "color": "", "color_key": "", "source_row": number}
        reasons = []
        if len(skus) > 1 or len(asins) > 1:
            reasons.append("conflicting_columns")
        if not sku or not re.fullmatch(r"[A-Z0-9]{10}", asin):
            reasons.append("missing_or_invalid_sku_asin")
        if spu := standard_sku_product(sku):
            color = sku_color(sku, spu)
            if color and color_key(color):
                entry.update(spu=spu, color=color, color_key=color_key(color))
        if not entry["spu"]:
            reasons.append("unparsed_product_color")
        if reasons:
            issues.append({"source_row": number, "seller_sku": sku, "asin": asin, "reasons": reasons})
        entry["usable"] = not any(r != "unparsed_product_color" for r in reasons)
        records.append(entry)
        if sku:
            sku_asins[sku].add(asin)
    require(records, "报告没有数据行")
    conflicts = {s for s, a in sku_asins.items() if len(a) > 1}
    for entry in records:
        if entry["seller_sku"] in conflicts:
            flag_catalog_row(entry, issues, "sku_multiple_asins")
    flag_ambiguous_variants(records, issues)
    return records, issues


def flag_catalog_row(row, issues, reason):
    row["usable"] = False
    issues.append({"source_row": row["source_row"], "seller_sku": row["seller_sku"],
                   "asin": row["asin"], "reasons": [reason]})


def flag_ambiguous_variants(records, issues):
    ambiguous = ambiguous_color_variants((row["seller_sku"], row["spu"]) for row in records if row["usable"] and row["spu"])
    for row in records:
        if row["usable"] and row["seller_sku"] in ambiguous:
            flag_catalog_row(row, issues, "ambiguous_color_variant")


def build_index(records):
    products, lookup, all_colors = {}, {}, set()
    for row in records:
        if not row["usable"]:
            if row["spu"]:
                product = products.setdefault(row["spu"], {"colors": {}, "blocked": []})
                product["blocked"].append(f"SKU/ASIN 无效或有冲突，须核对：{row['seller_sku']}")
            continue
        lookup[row["seller_sku"]] = {"asin": row["asin"], "spu": row["spu"], "color": row["color"]}
        if not row["spu"]:
            continue
        spu = row["spu"]
        # Preserve source spelling; only resolve case-insensitive product aliases when unique.
        product = products.setdefault(spu, {"colors": {}, "blocked": []})
        canonical = next((c for c in product["colors"] if color_spelling(c) == color_spelling(row["color"])), row["color"])
        product.setdefault("color_aliases", {})[row["color"]] = canonical
        product["colors"].setdefault(canonical, [])
        if row["asin"] not in product["colors"][canonical]:
            product["colors"][canonical].append(row["asin"])
        all_colors.add(canonical)
    for product in products.values():
        names, asins = {}, {}
        for color, values in product["colors"].items():
            key = color_key(color)
            if key in names and names[key] != color:
                product["blocked"].append(f"颜色标准化冲突：{names[key]} / {color}")
            names[key] = color
            for asin in values:
                if asin in asins and asins[asin] != color:
                    product["blocked"].append(f"同一 ASIN 对应多个颜色：{asin}")
                asins[asin] = color
    return {"products": products, "sku_lookup": lookup, "all_colors": sorted(all_colors, key=str.casefold)}


def usable_mapping_count(records, products, *, selected_colors=None):
    from scope_v32 import mapping_for_colors

    rows_by_product = defaultdict(list)
    for row in records:
        rows_by_product[row["spu"]].append(row)
    count = 0
    for product, info in products.items():
        colors = info["colors"]
        if selected_colors is not None:
            wanted = selected_colors.get(product)
            if not wanted:
                continue
            colors = [color for color in colors if color_key(color) in wanted]
        if not info["blocked"]:
            count += len(colors)
            continue
        for color in colors:
            try:
                mapping_for_colors(rows_by_product[product], product, [color])
            except InputError:
                continue
            count += 1
    return count


def diff_catalog(old, new):
    before, after = old.get("sku_lookup", {}), new["sku_lookup"]
    return {"added": sorted(after.keys() - before.keys()), "removed": sorted(before.keys() - after.keys()),
            "changed": [{"sku": k, "before": before[k], "after": after[k]} for k in sorted(before.keys() & after.keys()) if before[k] != after[k]]}


def current_catalog(workspace):
    workspace = Path(workspace).resolve()
    pointer = workspace / "catalog-current.json"
    require(pointer.is_file(), "尚未导入商品报告，请先运行 catalog 命令")
    version = load_json(pointer)["version"]
    require(isinstance(version, str) and re.fullmatch(r"[0-9a-f]{16}", version), "无效商品数据版本")
    location = workspace / "catalogs" / version / "catalog.json"
    require(location.is_file(), "当前工作区找不到启用的商品数据版本")
    data = load_json(location)
    require(isinstance(data, dict) and data.get("version") == version, "商品数据与启用的版本记录不一致")
    return data, location


def update_catalog(source, workspace, *, incremental=False, sheet=None, sku_column=None, asin_column=None,
                   return_changes=False):
    source, workspace = Path(source).resolve(), Path(workspace).resolve()
    require(source.is_file(), f"商品报告不存在：{source}")
    source_hash = sha256(source)
    selection = None
    if incremental:
        require(sheet is None or source.suffix.lower() == ".xlsx", "只有 XLSX 报告可以指定 --sheet")
        rows, sheets = report_rows_with_sheets(source, sheet)
        rows = iter(rows)
        headers = report_header(rows)
        require(headers, "报告为空")
        sku_column, asin_column = report_columns(headers, sku_column, asin_column)
        require(sku_column is not None, "无法唯一识别增量报告的 SKU 列，请用 --sku-column 指定列索引（从 0 开始）")
        require(asin_column is not None, "无法唯一识别增量报告的子 ASIN 列，请用 --asin-column 指定列索引（从 0 开始）")
        records, issues = clean_selected_rows(headers, rows, sku_column, asin_column)
        selection = {"sheet": sheet or (sheets[0] if sheets else None), "sku_column": sku_column, "asin_column": asin_column}
    else:
        require(all(value is None for value in (sheet, sku_column, asin_column)), "请选择 report-preview 预览报告字段，或使用 catalog --incremental")
        records, issues = clean_report(source)
    require(sha256(source) == source_hash, '报告读取期间发生变化，请重试')
    workspace.mkdir(parents=True, exist_ok=True)
    with transaction(workspace / 'catalog-current.json'):
        return activate_catalog(source, workspace, source_hash, records, issues, incremental=incremental,
                                selection=selection, return_changes=return_changes)


def activate_catalog(source, workspace, source_hash, records, issues, *, incremental, selection=None, return_changes=False):
    for record in records:
        record.update(source_sha256=source_hash, source_path=str(source), source_cleaner_schema=CLEANER_SCHEMA)
    old = {}
    if (workspace / "catalog-current.json").exists():
        old, _ = current_catalog(workspace)
    incoming_colors = None
    if incremental:
        require(old, "首次导入必须是完整报告")
        incoming_colors = defaultdict(set)
        replacements = defaultdict(list)
        for row in records:
            if row["usable"] and row["spu"]:
                replacements[row["seller_sku"]].append(row)
                incoming_colors[row["spu"]].add(color_key(row["color"]))
        require(replacements, NO_USABLE_INCREMENTAL_MAPPINGS)
        combined = defaultdict(list)
        previous_source = old["source"]
        for row in old["records"]:
            inherited = dict(row)
            if inherited.get("source_sha256", previous_source.get("sha256")) == previous_source.get("sha256"):
                inherited.setdefault("source_sha256", previous_source.get("sha256"))
                inherited.setdefault("source_path", previous_source.get("path"))
                inherited.setdefault("source_cleaner_schema", old.get("cleaner_schema", 0))
                if inherited["source_cleaner_schema"] < CHILD_ASIN_SCHEMA:
                    inherited.setdefault("source_selection", previous_source.get("selection"))
                    inherited.setdefault("source_first_sheet", previous_source.get("mode") == "full")
            combined[row["seller_sku"]].append(inherited)
        combined.update(replacements)
        records = [row for group in combined.values() for row in group]
        flag_ambiguous_variants(records, issues)
    index = build_index(records)
    require(usable_mapping_count(records, index["products"], selected_colors=incoming_colors),
            NO_USABLE_INCREMENTAL_MAPPINGS if incremental else NO_USABLE_MAPPINGS)
    # Cleaner schema participates in the version: upgrading normalization never mutates an old snapshot.
    previous = old.get("version", "") if incremental else ""
    version_input = f"{source_hash}|cleaner:{CLEANER_SCHEMA}|{previous}{incremental}"
    if incremental:
        version_input += f"|incremental:{INCREMENTAL_SCHEMA}|" + json.dumps(selection, sort_keys=True)
    identity = hashlib.sha256(version_input.encode()).hexdigest()[:16]
    directory = workspace / "catalogs" / identity
    directory.mkdir(parents=True, exist_ok=True)
    data = {"format": "glassbox-product-catalog", "format_version": 1, "cleaner_schema": CLEANER_SCHEMA, "version": identity,
            "source": {"path": str(source), "name": source.name, "sha256": source_hash,
                       "imported_at": now(), "mode": "incremental" if incremental else "full"},
            "records": records, "issues": issues, **index}
    if selection is not None:
        data["source"]["selection"] = selection
    snapshot = directory / "catalog.json"
    new_snapshot = not snapshot.exists()
    if not new_snapshot:
        data = load_json(snapshot)
    changes = diff_catalog(old, data) if new_snapshot or return_changes else None
    if new_snapshot:
        durable_json(directory / "changes.json", changes)
        durable_json(directory / "issues.json", issues)
        durable_json(directory / "mapping-conflicts.json", {s: p["blocked"] for s, p in index["products"].items() if p["blocked"]})
        with (directory / "sku-asin.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=["seller_sku", "asin", "spu", "color", "source_row", "usable"], extrasaction="ignore")
            writer.writeheader()
            writer.writerows(records)
        durable_json(snapshot, data)
    durable_json(workspace / "catalog-current.json", {"version": identity, "catalog": str(snapshot), "activated_at": now()})
    return (data, directory, changes) if return_changes else (data, directory)


def _blocked_seller_skus(catalog):
    return {row["seller_sku"] for row in catalog.get("records", ()) if row["seller_sku"] and not row["usable"]}


def resolve_product(catalog, sku):
    if sku in catalog["products"]:
        return sku
    folded = sku.casefold()
    blocked_skus = {key for key in _blocked_seller_skus(catalog) if key.casefold() == folded}
    require(sku not in blocked_skus, f"SKU 的 ASIN 存在无效数据或冲突，请核对报告：{sku}")
    if sku in catalog["sku_lookup"]:
        result = catalog["sku_lookup"][sku]["spu"]
        require(result, "该 SKU 有 ASIN，但无法可靠解析款号和颜色，请手动指定")
        return result
    require(not blocked_skus, f"找不到唯一款号/SKU：{sku}，同名 SKU 存在无效数据或冲突，请核对报告")
    candidates = {spu for spu in catalog["products"] if spu.casefold() == folded}
    candidates.update(row["spu"] for key, row in catalog["sku_lookup"].items() if key.casefold() == folded and row["spu"])
    require(len(candidates) == 1, f"找不到唯一款号/SKU：{sku}，请输入完整款号或 seller SKU")
    return candidates.pop()


def distinct_product_spellings(catalog, product):
    return sum(name.casefold() == product.casefold() for name in catalog.get("products", {})) > 1


def product_for_catalog_switch(previous, current, product):
    if product not in current["products"]:
        require(not distinct_product_spellings(previous, product),
                f"新报告缺少已确认的精确款号 {product}，旧报告中的大小写同名款不同，请核对商品报告")
    return resolve_product(current, product)


def _verify_legacy_asins(source, digest, selection, records, *, first_sheet=False):
    require(source and digest and sha256(source) == digest, "找不到可核对的原商品报告或内容已变化")
    rows, worksheets = report_rows_with_sheets(Path(source), selection.get("sheet") if selection else None)
    require(first_sheet or selection is not None or len(worksheets) <= 1, "旧报告没有记录具体工作表")
    rows = iter(rows)
    headers = report_header(rows)
    keys = [header_key(header) for header in headers]
    child = [i for i, key in enumerate(keys) if key in CHILD_ASIN_HEADERS]
    if selection is not None:
        asin_column = selection.get("asin_column")
        require(type(asin_column) is int and 0 <= asin_column < len(headers), "旧报告的子 ASIN 列无效")
        if len(child) == 1 and keys[asin_column] in ASIN_HEADERS - CHILD_ASIN_HEADERS:
            asin_columns = child  # Compare the old stored values to the authoritative child column.
        else:
            require_child_asin_header(headers, asin_column)
            asin_columns = [asin_column]
    else:
        require(len(child) <= 1, "旧报告的子 ASIN 列无法唯一核对")
        asin_columns = child or [i for i, key in enumerate(keys) if key in ASIN_HEADERS]
    require(asin_columns, "找不到旧数据对应的子 ASIN 列")
    expected = defaultdict(set)
    for record in records:
        expected[record["source_row"]].add(record["asin"])
    for number, cells in rows:
        if number not in expected:
            continue
        actual = {cells[i].strip().upper() for i in asin_columns if i < len(cells) and cells[i].strip()}
        require(actual == expected.pop(number), "原报告的子 ASIN 与旧映射不同")
    require(not expected and sha256(source) == digest, "旧报告的子 ASIN 行无法核对")


def require_output_catalog(catalog, product, *, colors=None):
    if "records" not in catalog:
        return  # An index built from already-checked records has no provenance of its own.
    all_rows = [row for row in catalog["records"] if row["spu"] == product]
    wanted = {color_key(color) for color in colors} if colors is not None else None
    parsed = {row["seller_sku"]: sku_color(row["seller_sku"], product) or "" for row in all_rows}
    relevant = [row for row in all_rows if wanted is None or any(color_key(color) in wanted
                for color in (row["color"], parsed[row["seller_sku"]]))]
    rows = [row for row in relevant if row["usable"]]
    ambiguous = ambiguous_color_variants((row["seller_sku"], product) for row in all_rows)
    require(not any(row["seller_sku"] in ambiguous for row in relevant)
            and not any(color_spelling(parsed[row["seller_sku"]]) != color_spelling(row["color"]) for row in rows),
            "SKU 的短前缀与颜色有歧义或旧颜色已变化，请重新导入商品报告或使用明确颜色的 JSON 映射")

    active_source = catalog.get("source", {})
    old_sources = defaultdict(list)
    for row in rows:
        origin = row.get("source_sha256", active_source.get("sha256"))
        own_source = origin == active_source.get("sha256")
        schema = row.get("source_cleaner_schema", catalog.get("cleaner_schema", 0) if own_source else 0)
        if schema < CHILD_ASIN_SCHEMA:
            selection = row.get("source_selection", active_source.get("selection") if own_source else None)
            columns = (selection.get("sheet"), selection.get("asin_column")) if selection is not None else None
            first_sheet = row.get("source_first_sheet", own_source and active_source.get("mode") == "full")
            old_sources[(row.get("source_path", active_source.get("path")), origin, columns, first_sheet)].append(row)
    for (path, digest, columns, first_sheet), records in old_sources.items():
        try:
            selection = dict(zip(("sheet", "asin_column"), columns)) if columns is not None else None
            _verify_legacy_asins(path, digest, selection, records, first_sheet=first_sheet)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise InputError(f"旧商品报告的子 ASIN 无法核验（{exc}），请重新导入并选择明确的子 ASIN 列") from exc


def mapping_for(catalog, sku):
    spu = resolve_product(catalog, sku)
    require_output_catalog(catalog, spu)
    product = catalog["products"][spu]
    require(not product["blocked"], f"款号映射存在冲突：{product['blocked']}")
    return product["colors"]


def _is_generated_page(path):
    try:
        with path.open('rb') as stream:
            header = stream.read(32 * 1024)
        return header.startswith(b'<!doctype html>') and b'<script type="application/json" id="catalog-data">' in header
    except OSError:
        return False


def publish_page(template, output, catalog, *, workspace):
    """Embed only the compact lookup in a private local HTML; no file:// fetch needed."""
    compact = {k: catalog[k] for k in ("version", "source", "products", "sku_lookup", "all_colors")}
    blocked = _blocked_seller_skus(catalog)
    folded = {sku.casefold() for sku in blocked}
    # The standalone page matches lowercase keys. Also block a visible alias
    # whose Unicode casefold collides with an invalid SKU in the full catalog.
    aliases = {key.lower() for key in catalog["sku_lookup"].keys() | catalog["products"].keys()
               if key.casefold() in folded}
    compact["blocked_skus"] = {"exact": sorted(blocked), "fallback": sorted({sku.lower() for sku in blocked} | aliases)}
    html = Path(template).read_text(encoding="utf-8")
    marker = "<!--GLASSBOX_CATALOG-->"
    require(html.count(marker) == 1, "网页目录注入标记缺失或重复")
    payload = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    html = html.replace(marker, f'<script type="application/json" id="catalog-data">{payload}</script>')
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with protect_output(output, "生成页面", workspace=workspace, is_own_output=_is_generated_page) as (target, replacing):
        resolved = target.resolve()
        require(resolved != Path(template).resolve(), "不能将生成的页面写回应用模板")
        reports = {row.get("source_path") for row in catalog.get("records", ())}
        reports.add(catalog["source"].get("path"))
        require(all(resolved != Path(report).resolve() for report in reports if report),
                f"生成页面不能覆盖已有商品报告：{target}")
        with atomic_text_writer(resolved, prefix='.page-', replacing=replacing) as stream:
            stream.write(html)
    return target
