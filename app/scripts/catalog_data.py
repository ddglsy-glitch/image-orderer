"""Versioned local seller-SKU / ASIN catalog. Never writes the source report."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from codecs import getincrementaldecoder
from collections import defaultdict, deque
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path

import csv_export
import sku_rules
from path_identity import local_input_path
from project_paths import require_private_output
from image_zip import (ASIN_HEADERS, CHILD_ASIN_HEADERS, InputError, ambiguous_color_variants, asin_color_conflicts,
                       asin_conflict_message, asin_column_values, color_key, color_spelling, cross_product_asin_conflicts,
                       header_key, load_json,
                       report_header, require, require_unambiguous_asins, sha256, sku_color, standard_sku_product, xlsx_workbook)
from rename_files import atomic_text_writer, durable_json, protect_output
from picture_move import open_stable_reader
from task_journal import transaction

CATALOG_REQUIRED = '请先导入并为当前草稿选择商品报告，再生成图片或 ZIP'
SKU_RULES_SCHEMA = 16
MANUAL_MAPPING_SCHEMA = 17
CLEANER_SCHEMA = MANUAL_MAPPING_SCHEMA
ASCII_ASIN_SCHEMA = 13
IMPLICIT_SKU_COLUMNS_SCHEMA = 11
CHILD_ASIN_SCHEMA = 5
IMPLICIT_ASIN_COLUMNS_SCHEMA = 9
XLSX_DIMENSIONS_SCHEMA = 10
INCREMENTAL_SCHEMA = 5
NO_USABLE_MAPPINGS = "报告没有可用的款号颜色映射，请核对冲突；原有效报告保留"
NO_USABLE_INCREMENTAL_MAPPINGS = "增量报告没有可用的款号颜色映射，请核对问题行或冲突。原有效报告保留"
SKU_HEADERS = {"sellersku", "sellsku", "sku", "msku", "卖家sku", "商家sku", "卖家编码"}

CATALOG_CSV_FIELDS = ("seller_sku", "asin", "spu", "color", "source_row", "usable")


def report_digest(source):
    return sha256(local_input_path(source))


class ReportReadError(InputError):
    """The source itself cannot be decoded, independently of the chosen columns."""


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
    with local_input_path(source).open('rb') as stream:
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
        with xlsx_workbook(local_input_path(source)) as book:
            require(book.worksheets, "报告没有可读取的工作表")
            yield from sheet_rows(book.worksheets[0])
        return
    encoding = _report_text_encoding(source)
    try:
        with local_input_path(source).open(encoding=encoding, newline="") as stream:
            delimiter = {".csv": ",", ".tsv": "\t"}.get(suffix)
            if delimiter is None:
                delimiter = text_report_delimiter(stream)
                stream.seek(0)
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
            number = 1
            for cells in reader:
                yield number, cells
                number = reader.line_num + 1
    except UnicodeDecodeError as exc:
        raise ReportReadError('无法识别报告的文本编码。请另存为 CSV UTF-8 或 XLSX。') from exc
    except csv.Error as exc:
        raise ReportReadError(f'无法读取报告「{source.name}」第 {number} 行的文本字段。请检查引号、分隔符或超长字段后重新导入。') from exc


def report_rows(source):
    for _, cells in numbered_report_rows(source):
        yield cells


@contextmanager
def open_report_rows(source, sheet=None):
    """Keep the reader open while consuming rows, including for a named XLSX sheet."""
    with ExitStack() as resources:
        if source.suffix.lower() == ".xlsx":
            book = resources.enter_context(xlsx_workbook(local_input_path(source)))
            names = [worksheet.title for worksheet in book.worksheets]
            require(sheet is None or sheet in names, "工作表不存在")
            require(names, "报告没有可读取的工作表")
            rows = sheet_rows(book[sheet or names[0]])
        else:
            names = []
            rows = numbered_report_rows(source)
        resources.enter_context(closing(rows))
        try:
            yield rows, names
        except InputError:
            # The previous reader reported malformed source rows before field-selection errors.
            deque(rows, maxlen=0)
            raise
        # A sheet/column chooser can return early. Validate its tail without retaining it.
        deque(rows, maxlen=0)


def report_rows_with_sheets(source, sheet=None):
    """Materialized compatibility API for callers that explicitly need the complete rows."""
    with open_report_rows(source, sheet) as (rows, names):
        return list(rows), names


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


def clean_selected_rows(headers, rows, sku_column, asin_column, *, defer_variants=False):
    require(type(sku_column) is int and type(asin_column) is int and sku_column != asin_column
            and all(0 <= i < len(headers) for i in (sku_column, asin_column)),
            "SKU 与子 ASIN 必须选择两个不同的有效列")
    require_child_asin_header(headers, asin_column)
    return _clean_column_rows(rows, [sku_column], [asin_column], defer_variants=defer_variants)


def clean_report(source):
    with open_report_rows(Path(source)) as (rows, sheets):
        records, issues = clean_full_rows(report_header(rows), rows)
    if sheets:
        # Full catalog imports read the first sheet. Keep its identity when a
        # later increment reads the same rows with an explicit sheet selection.
        for row in chain(records, issues):
            row["source_sheet"] = sheets[0]
    return records, issues


def clean_full_rows(headers, rows):
    sku_column, asin_column = report_columns(headers)
    require(sku_column is not None, "无法唯一识别 SKU 列，请用 report-preview 选择列后导入")
    if any(header_key(header) in CHILD_ASIN_HEADERS for header in headers):
        require(asin_column is not None, "无法唯一识别子 ASIN 列，请用 report-preview 选择列后导入")
        return clean_selected_rows(headers, rows, sku_column, asin_column)
    return clean_rows(headers, rows)


def clean_rows(headers, rows):
    keys = [header_key(header) for header in headers]
    sku_columns = [i for i, key in enumerate(keys) if key in SKU_HEADERS]
    asin_columns = [i for i, key in enumerate(keys) if key in ASIN_HEADERS]
    require(sku_columns and asin_columns, "报告需要 seller-sku / SKU / MSKU 与 asin1 / ASIN 列")
    return _clean_column_rows(rows, sku_columns, asin_columns)


def _clean_column_rows(rows, sku_columns, asin_columns, *, defer_variants=False):
    records, issues = [], []
    sku_asins = defaultdict(set)
    for number, cells in rows:
        if not any(cell and not cell.isspace() for cell in cells):
            continue
        skus = {cells[i].strip() for i in sku_columns if i < len(cells) and cells[i].strip()}
        asins = asin_column_values(cells, asin_columns)
        sku = min(skus, default="")
        asin = min(asins - {""}, default="")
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
            if entry["usable"] and entry["spu"]:
                entry["sku_conflict_asin_claim"] = True
            flag_catalog_row(entry, issues, "sku_multiple_asins")
    if not defer_variants:
        if CLEANER_SCHEMA >= SKU_RULES_SCHEMA:
            classify_skus(records, issues)
        flag_ambiguous_variants(records, issues)
    return records, issues


def classify_skus(records, issues):
    sku_rules.classify(records)
    # A parent has no color, and excluded rows never participate in output.
    # Keep invalid parent diagnoses so liquidation can require correction.
    parents = {(row["seller_sku"], row["asin"]) for row in records if row["sku_role"] == "parent"}
    issues[:] = [issue for issue in issues if not sku_rules.ignored(issue["seller_sku"])
                 and not ((issue["seller_sku"], issue["asin"]) in parents
                          and issue["reasons"] == ["unparsed_product_color"])]


def flag_catalog_row(row, issues, reason):
    row["usable"] = False
    fields = ("source_row", "seller_sku", "asin", "source_sha256", "source_path", "source_sheet")
    issues.append({**{key: row[key] for key in fields if key in row}, "reasons": [reason]})


def flag_ambiguous_variants(records, issues):
    ambiguous = ambiguous_color_variants((row["seller_sku"], row["spu"]) for row in records if row["usable"] and row["spu"])
    for row in records:
        if row["usable"] and not row.get("manual_mapping_required") and row["seller_sku"] in ambiguous:
            flag_catalog_row(row, issues, "ambiguous_color_variant")


def reconsider_variant_rows(records, issues, source, sheet=None):
    """Reopen only rows whose sole failure depends on other colors in the same report."""
    if not any("ambiguous_color_variant" in issue["reasons"] for issue in issues):
        return issues

    def key(row):
        same_source = row.get("source_sha256", source) == source
        return _claim_key(row, source) + (row.get("source_sheet", sheet if same_source else None),)

    reasons = defaultdict(set)
    for issue in issues:
        reasons[key(issue)].update(issue["reasons"])
    reopened = set()
    for row in records:
        identity = key(row)
        if (not row["usable"] and reasons.get(identity) == {"ambiguous_color_variant"}
                and row.get("source_cleaner_schema", 0) >= ASCII_ASIN_SCHEMA
                and row["spu"] == standard_sku_product(row["seller_sku"])
                and row["color"] == sku_color(row["seller_sku"], row["spu"])):
            row["usable"] = True
            reopened.add(identity)
    return [issue for issue in issues if key(issue) not in reopened]


def _ambiguous_variant_issues(issues):
    # An ignored incremental replacement does not claim its proposed ASIN.
    return [issue for issue in issues if issue["reasons"] == ["ambiguous_color_variant"]]


def omitted_variant_issues(records, issues):
    # Earlier increments could retain the diagnosis without keeping an ASIN in the index.
    variants = _ambiguous_variant_issues(issues)
    if not variants:
        return []
    recorded = {(row["seller_sku"], row["asin"]) for row in records}
    return [issue for issue in variants if (issue["seller_sku"], issue["asin"]) not in recorded]


def variant_product_color(issue):
    sku = issue["seller_sku"]
    product = standard_sku_product(sku)
    spelling = color_spelling(sku_color(sku, product) or "") if product else ""
    return product, spelling


def catalog_color_order(label):
    return label.casefold(), label


def comparable_color_index(colors):
    # Previously ties in this display index followed the interpreter's set iteration order.
    require(isinstance(colors, list) and all(isinstance(color, str) for color in colors)
            and colors == sorted(colors, key=str.casefold), "商品报告的颜色索引无效")
    return sorted(colors, key=catalog_color_order)


def build_index(records):
    products, lookup, all_colors = {}, {}, set()
    for row in records:
        role = row.get("sku_role")
        if role in {"ignored", "superseded"}:
            continue
        label = row.get("source_color", row["color"])
        if row.get("manual_mapping_required"):
            code = row["spu"] or row["variant_product"]
            products.setdefault(code, {"colors": {}, "blocked": []})["manual_mapping_required"] = True
        if role == "review":
            code = row.get("variant_product")
            if code:
                item = products.setdefault(code, {"colors": {}, "blocked": []})
                # Preserve the color for filename matching, but never infer an ASIN from a pending row.
                if row.get("size") and label and color_key(label):
                    colors = item["colors"]
                    if not any(color_spelling(c) == color_spelling(label) for c in colors):
                        colors[label] = []
                        all_colors.add(label)
            continue
        if not row["usable"]:
            if row["spu"]:
                product = products.setdefault(row["spu"], {"colors": {}, "blocked": []})
                product["blocked"].append(f"SKU/ASIN 无效或有冲突，须核对：{row['seller_sku']}")
            continue
        lookup[row["seller_sku"]] = {"asin": row["asin"], "spu": row["spu"], "color": label}
        if not row["spu"]:
            continue
        spu = row["spu"]
        # Preserve source spelling; only resolve case-insensitive product aliases when unique.
        product = products.setdefault(spu, {"colors": {}, "blocked": []})
        canonical = next((c for c in product["colors"] if color_spelling(c) == color_spelling(label)), label)
        product.setdefault("color_aliases", {})[label] = canonical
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
    return {"products": products, "sku_lookup": lookup, "all_colors": sorted(all_colors, key=catalog_color_order)}


def _claim_key(row, source):
    return row.get('source_sha256', source), row['source_row'], row['seller_sku'], row['asin']


def conflicting_column_rows(records, issues, source):
    """Identify rows where the displayed SKU or ASIN came from disagreeing columns."""
    def key(row):
        return _claim_key(row, source) + (row.get('source_sheet'),)

    conflicts = {key(issue) for issue in issues if 'conflicting_columns' in issue['reasons']}
    if not conflicts:
        return set()
    return {id(row) for row in records if not row['usable'] and not row.get('sku_conflict_asin_claim')
            and key(row) in conflicts}


def _recorded_sku_conflict_claims(catalog):
    report = catalog.get('source', {})
    digest = report.get('sha256')
    if not digest:
        return set()
    reasons = defaultdict(set)
    for issue in catalog.get('issues', ()):
        reasons[_claim_key(issue, digest)].update(issue['reasons'])
    rows = [row for row in catalog['records'] if not row.get('sku_conflict_asin_claim')
            and reasons.get(_claim_key(row, digest)) == {'sku_multiple_asins'}]
    if not rows:
        return set()
    selection = report.get('selection')
    full = report.get('mode') == 'full'
    schema = catalog.get('cleaner_schema', 0)
    if schema >= IMPLICIT_ASIN_COLUMNS_SCHEMA or (full and selection and schema >= CHILD_ASIN_SCHEMA):
        return {_claim_key(row, digest) for row in rows}
    try:
        return _verify_legacy_asins(report.get('path'), digest, selection, rows, first_sheet=full, allow_partial=True)
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def _catalog_asin_claims(records, historical_claims, source):
    claims = [row for row in records if row['spu'] and (
        row['usable'] or row.get('sku_conflict_asin_claim') or _claim_key(row, source) in historical_claims)]
    # A duplicate SKU can still assert a literal product/color. Discard that
    # weaker evidence when the color prefix itself cannot be resolved.
    if any(not row['usable'] for row in claims):
        ambiguous = ambiguous_color_variants((row['seller_sku'], row['spu']) for row in claims)
        claims = [row for row in claims if row['usable'] or row['seller_sku'] not in ambiguous]
    return claims


def catalog_asin_conflicts(records, *, historical_claims=(), source=None):
    claims = ((row['spu'], row.get('source_color') or sku_color(row['seller_sku'], row['spu']), row['asin'])
              for row in _catalog_asin_claims(records, historical_claims, source))
    # A pending edition may claim an ASIN also listed on a different style.
    # Only use its color if we identified both the style and the size.
    candidates = ((row['variant_product'], row.get('source_color', row['color']), row['asin']) for row in records
                  if row.get('sku_role') == 'review' and row.get('variant_product')
                  and row['usable'] and row.get('size') and row['color'])
    return asin_color_conflicts(chain(claims, candidates))


def report_conflicts(records, products, *, historical_claims=(), source=None):
    conflicts = {product: list(info['blocked']) for product, info in products.items() if info['blocked']}
    for asin, pairs in sorted(catalog_asin_conflicts(records, historical_claims=historical_claims,
                                                      source=source).items()):
        message = asin_conflict_message(asin, pairs)
        for product in {product for product, _ in pairs}:
            reasons = conflicts.setdefault(product, [])
            if message not in reasons:
                reasons.append(message)
    return conflicts


def usable_mapping_count(records, products, *, selected_colors=None, conflict_claims=(), issues=(),
                         conflicting_columns=()):
    from scope_v32 import mapping_for_colors

    conflicted_asins = catalog_asin_conflicts([*records, *conflict_claims])
    variants = _ambiguous_variant_issues(issues)
    ambiguous_colors = {variant_product_color(issue) for issue in variants}
    ambiguous_asins = {issue["asin"] for issue in variants}
    if selected_colors is None and any("sku_role" in row for row in records):
        # A broken size must not invalidate the only other usable size of
        # the same color. The preview will require a choice before output.
        unsafe = conflicted_asins.keys() | ambiguous_asins
        unsafe.update(row["asin"] for row in records
                      if row.get("sku_role") in {"parent", "review"} and not row.get("shared_child"))
        return sum(any(asin not in unsafe for asin in asins)
                   for code, info in products.items() for color, asins in info["colors"].items()
                   if (code, color_spelling(color)) not in ambiguous_colors)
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
            colors = [color for color in colors if color_spelling(color) in wanted]
        for color in colors:
            if not info['colors'][color]:
                continue
            if (product, color_spelling(color)) in ambiguous_colors or any(
                    asin in conflicted_asins or asin in ambiguous_asins for asin in info['colors'][color]):
                continue
            if info['blocked']:
                try:
                    mapping_for_colors(rows_by_product[product], product, [color], conflicting_columns=conflicting_columns)
                except InputError:
                    continue
            count += 1
    return count


def catalog_conflicts(catalog):
    records = [*catalog.get("records", ()), *catalog.get("sku_conflict_asin_claims", ())]
    return report_conflicts(records, catalog.get("products", {}),
                            historical_claims=_recorded_sku_conflict_claims(catalog),
                            source=catalog.get("source", {}).get("sha256"))


def diff_catalog(old, new, *, new_conflicts=None):
    before, after = old.get("sku_lookup", {}), new["sku_lookup"]
    changes = {"added": sorted(after.keys() - before.keys()), "removed": sorted(before.keys() - after.keys()),
               "changed": [{"sku": k, "before": before[k], "after": after[k]}
                           for k in sorted(before.keys() & after.keys()) if before[k] != after[k]]}
    previous_conflicts = catalog_conflicts(old)
    if new_conflicts is None:
        new_conflicts = catalog_conflicts(new)
    previous = {(product, reason) for product, reasons in previous_conflicts.items() for reason in reasons}
    current = {(product, reason) for product, reasons in new_conflicts.items() for reason in reasons}
    for key, difference in (("mapping_conflicts_added", current - previous),
                            ("mapping_conflicts_removed", previous - current)):
        if difference:
            changes[key] = [{"product": product, "reason": reason} for product, reason in sorted(difference)]
    return changes


def require_catalog_indexes(data):
    try:
        expected = build_index(data["records"])
        colors = comparable_color_index(data["all_colors"])
        require(data["products"] == expected["products"] and data["sku_lookup"] == expected["sku_lookup"]
                and colors == expected["all_colors"], "款号、SKU 或颜色索引与报告明细不一致")
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise InputError(f"商品报告快照索引无法核验：{exc}。请从可信备份恢复报告快照") from exc


def read_catalog_version(path, version):
    data = load_json(path)
    require(isinstance(data, dict) and data.get("version") == version, "商品数据与指定的版本记录不一致")
    require(all(isinstance(data.get(key), kind) for key, kind in (
        ("source", dict), ("products", dict), ("sku_lookup", dict), ("all_colors", list),
        ("records", list), ("issues", list))), "商品数据快照字段不完整")
    require_catalog_indexes(data)
    return data


def _comparable_snapshot(data, approved_path, saved_path):
    source = data["source"]
    copy_paths = {approved_path, saved_path}
    require(isinstance(source["path"], str) and source["path"] and Path(source["path"]).name == source["name"]
            and isinstance(source["imported_at"], str) and source["imported_at"], "缺少商品报告来源")
    # An identical report can be imported from another folder or filename.
    # Its hash, column selection and cleaning rules still bind the mapping.
    comparable = {**data, "source": {key: val for key, val in source.items()
                                     if key not in {"path", "name", "imported_at"}}}
    comparable["all_colors"] = comparable_color_index(data["all_colors"])
    for key in ("records", "issues", "sku_conflict_asin_claims"):
        if key in data:
            comparable[key] = [
                {**row, "source_path": approved_path} if row.get("source_sha256") == source["sha256"]
                and row.get("source_path") in copy_paths else row for row in data[key]]
    return comparable


@contextmanager
def verified_snapshot(path, expected):
    with open_stable_reader(path) as stream:
        try:
            saved = json.load(stream)
            source_paths = expected["source"]["path"], saved["source"]["path"]
            require(_comparable_snapshot(saved, *source_paths) == _comparable_snapshot(expected, *source_paths),
                    "有效内容与本次导入不同")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise InputError(f"已有商品报告快照无法核验（{path}）：{exc}。请从可信备份恢复后重新导入") from exc
        yield saved


def ensure_catalog_csv(directory, records):
    output = catalog_record_path(directory / 'sku-asin.csv')
    if not output.exists():
        with atomic_text_writer(output, prefix='.csv-', replacing=False, encoding='utf-8-sig', newline='') as stream:
            csv_export.write_rows(stream, CATALOG_CSV_FIELDS, records)


def current_catalog(workspace):
    workspace = local_input_path(workspace)
    pointer = local_input_path(workspace / "catalog-current.json")
    require(pointer.is_file(), "尚未导入商品报告，请先执行 report-preview 和 report-apply")
    version = load_json(pointer)["version"]
    require(isinstance(version, str) and re.fullmatch(r"[0-9a-f]{16}", version), "无效商品数据版本")
    location = workspace / "catalogs" / version / "catalog.json"
    snapshot = local_input_path(location)
    require(snapshot.is_file(), "当前工作区找不到启用的商品数据版本")
    return read_catalog_version(snapshot, version), location


def catalog_record_path(path):
    """Check locality before publication, keeping the name that atomic replacement will update."""
    local_input_path(path)
    return path


def update_catalog(source, workspace, *, incremental=False, sheet=None, sku_column=None, asin_column=None,
                   return_changes=False):
    source, workspace = local_input_path(source), local_input_path(workspace)
    require(source.is_file(), f"商品报告不存在：{source}")
    source_hash = report_digest(source)
    selection = None
    if incremental:
        require(sheet is None or source.suffix.lower() == ".xlsx", "只有 XLSX 报告可以指定 --sheet")
        with open_report_rows(source, sheet) as (rows, sheets):
            headers = report_header(rows)
            require(headers, "报告为空")
            sku_column, asin_column = report_columns(headers, sku_column, asin_column)
            require(sku_column is not None, "无法唯一识别增量报告的 SKU 列，请用 --sku-column 指定列索引（从 0 开始）")
            require(asin_column is not None, "无法唯一识别增量报告的子 ASIN 列，请用 --asin-column 指定列索引（从 0 开始）")
            records, issues = clean_selected_rows(headers, rows, sku_column, asin_column, defer_variants=True)
        selection = {"sheet": sheet or (sheets[0] if sheets else None), "sku_column": sku_column, "asin_column": asin_column}
    else:
        require(all(value is None for value in (sheet, sku_column, asin_column)), "请选择 report-preview 预览报告字段，或使用 catalog --incremental")
        records, issues = clean_report(source)
    require(report_digest(source) == source_hash, '报告读取期间发生变化，请重试')
    workspace.mkdir(parents=True, exist_ok=True)
    with transaction(catalog_record_path(workspace / 'catalog-current.json')):
        return activate_catalog(source, workspace, source_hash, records, issues, incremental=incremental,
                                selection=selection, return_changes=return_changes)


def retained_row_issues(old, retained):
    source = old["source"]
    rows = {_claim_key(row, source["sha256"]): row for row in retained
            if not row["usable"] or not row["spu"]}
    diagnosed = set()
    kept = []
    for issue in old.get("issues", ()):
        key = _claim_key(issue, source["sha256"])
        if key in rows:
            row = rows[key]
            fields = {name: row[name] for name in ("source_path", "source_sha256", "source_sheet") if row.get(name)}
            kept.append({**fields, **issue})
            diagnosed.add(key)
    for key, row in rows.items():
        if key not in diagnosed:
            # Old incremental snapshots could retain the row but omit its original diagnosis.
            fields = ("source_row", "seller_sku", "asin", "source_sha256", "source_path", "source_sheet")
            reason = "retained_invalid_row" if not row["usable"] else "unparsed_product_color"
            if row.get("sku_conflict_asin_claim"):
                reason = "sku_multiple_asins"
            kept.append({**{name: row[name] for name in fields if row.get(name) is not None},
                         "reasons": [reason]})
    return kept


def activate_catalog(source, workspace, source_hash, records, issues, *, incremental, selection=None, return_changes=False):
    for record in records:
        record.update(source_sha256=source_hash, source_path=str(source), source_cleaner_schema=CLEANER_SCHEMA)
    old = {}
    pointer = catalog_record_path(workspace / "catalog-current.json")
    if pointer.exists():
        old, _ = current_catalog(workspace)
    incoming_colors = None
    conflict_claims = []
    if incremental:
        require(old, "首次导入必须是完整报告")
        origin = {"source_sha256": source_hash, "source_path": str(source)}
        if selection and selection.get("sheet"):
            origin["source_sheet"] = selection["sheet"]
        for item in [*records, *issues]:
            item.update(origin)
        replacements = defaultdict(list)
        for row in records:
            if row["usable"] and row["spu"] and not sku_rules.ignored(row["seller_sku"]):
                replacements[row["seller_sku"]].append(row)
        require(replacements, NO_USABLE_INCREMENTAL_MAPPINGS)
        # Invalid changes never replace a mapping. Their verified duplicate-SKU
        # claims can still change whether the ASIN is safe for another color.
        incoming_claims = {(row["seller_sku"], row["asin"]): row for row in records if row.get("sku_conflict_asin_claim")}
        combined = defaultdict(list)
        previous_source = old["source"]
        previous_claims = _recorded_sku_conflict_claims(old)
        for row in old["records"]:
            inherited = dict(row)
            if inherited.get("source_sha256", previous_source.get("sha256")) == previous_source.get("sha256"):
                inherited.setdefault("source_sha256", previous_source.get("sha256"))
                inherited.setdefault("source_path", previous_source.get("path"))
                inherited.setdefault("source_cleaner_schema", old.get("cleaner_schema", 0))
                sheet = (previous_source.get("selection") or {}).get("sheet")
                if sheet:
                    inherited.setdefault("source_sheet", sheet)
                if inherited["source_cleaner_schema"] < ASCII_ASIN_SCHEMA:
                    inherited.setdefault("source_selection", previous_source.get("selection"))
                    inherited.setdefault("source_first_sheet", previous_source.get("mode") == "full")
                if _claim_key(inherited, previous_source.get("sha256")) in previous_claims:
                    inherited["sku_conflict_asin_claim"] = True
            combined[row["seller_sku"]].append(inherited)
        previous_issues = reconsider_variant_rows(
            chain.from_iterable(combined.values()), old["issues"], previous_source["sha256"],
            (previous_source.get("selection") or {}).get("sheet"))
        tentative = {**combined, **replacements}
        ambiguous = ambiguous_color_variants((row["seller_sku"], row["spu"])
                    for group in tentative.values() for row in group if row["usable"] and row["spu"])
        # An ambiguous incoming change cannot overwrite the earlier ASIN for the same SKU.
        for sku in [sku for sku in replacements if sku in ambiguous and sku in combined]:
            for row in replacements.pop(sku):
                flag_catalog_row(row, issues, "ambiguous_variant_update_kept_previous")
        retained_claims = [row for row in old.get("sku_conflict_asin_claims", ())
                           if row["seller_sku"] not in replacements and (row["seller_sku"], row["asin"]) not in incoming_claims]
        conflict_claims = [*retained_claims, *incoming_claims.values()]
        retained = (row for sku, group in combined.items() if sku not in replacements for row in group)
        issues = retained_row_issues({**old, "issues": previous_issues}, chain(retained, retained_claims)) + issues
        issues.extend(issue for issue in omitted_variant_issues(old["records"], old["issues"])
                      if issue["seller_sku"] not in replacements)
        incoming_colors = defaultdict(set)
        for group in replacements.values():
            for row in group:
                incoming_colors[row["spu"]].add(color_spelling(row["color"]))
        combined.update(replacements)
        records = [row for group in combined.values() for row in group]
        if CLEANER_SCHEMA >= SKU_RULES_SCHEMA:
            classify_skus(records, issues)
        flag_ambiguous_variants(records, issues)
        issues = list({_claim_key(item, source_hash) + (item.get("source_sheet"), tuple(item["reasons"])): item
                       for item in issues}.values())
    index = build_index(records)
    require(usable_mapping_count(records, index["products"], selected_colors=incoming_colors,
                                 conflict_claims=conflict_claims, issues=issues,
                                 conflicting_columns=conflicting_column_rows(records, issues, source_hash)),
            NO_USABLE_INCREMENTAL_MAPPINGS if incremental else NO_USABLE_MAPPINGS)
    # Cleaner schema participates in the version: upgrading normalization never mutates an old snapshot.
    previous = old.get("version", "") if incremental else ""
    version_input = f"{source_hash}|cleaner:{CLEANER_SCHEMA}|{previous}{incremental}"
    if incremental:
        version_input += f"|incremental:{INCREMENTAL_SCHEMA}|" + json.dumps(selection, sort_keys=True)
    # Re-importing a report with formula-like text creates a safe human-readable
    # export without changing a historical snapshot or versions for ordinary data.
    if any(csv_export.formula_like(row.get(field)) for row in records for field in CATALOG_CSV_FIELDS):
        version_input += "|csv-text:2"
    identity = hashlib.sha256(version_input.encode()).hexdigest()[:16]
    directory = catalog_record_path(workspace / "catalogs" / identity)
    directory.mkdir(parents=True, exist_ok=True)
    data = {"format": "glassbox-product-catalog", "format_version": 1, "cleaner_schema": CLEANER_SCHEMA, "version": identity,
            "source": {"path": str(source), "name": source.name, "sha256": source_hash,
                       "imported_at": now(), "mode": "incremental" if incremental else "full"},
            "records": records, "issues": issues, **index}
    if selection is not None:
        data["source"]["selection"] = selection
    if conflict_claims:
        data["sku_conflict_asin_claims"] = conflict_claims
    snapshot = catalog_record_path(directory / "catalog.json")
    new_snapshot = not snapshot.exists()
    changes = diff_catalog(old, data) if new_snapshot or return_changes else None
    if new_snapshot:
        exports = {name: catalog_record_path(directory / name) for name in (
            "changes.json", "issues.json", "mapping-conflicts.json")}
        durable_json(exports["changes.json"], changes)
        durable_json(exports["issues.json"], issues)
        durable_json(exports["mapping-conflicts.json"], report_conflicts([*records, *conflict_claims], index['products']))
        durable_json(snapshot, data)
    with verified_snapshot(snapshot, data) as saved:
        ensure_catalog_csv(directory, saved['records'])
        durable_json(pointer, {"version": identity, "catalog": str(snapshot), "activated_at": now()})
    return (saved, directory, changes) if return_changes else (saved, directory)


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


def temporary_mapping_product_selector(catalog, selector):
    """Resolve reported seller SKUs; explicit product codes retain their spelling for the temporary mapping."""
    folded = selector.casefold()
    known_skus = catalog['sku_lookup'].keys() | _blocked_seller_skus(catalog)
    if any(sku.casefold() == folded for sku in known_skus):
        return resolve_product(catalog, selector)
    return selector


def product_for_catalog_switch(previous, current, product):
    if product not in current["products"]:
        require(not distinct_product_spellings(previous, product),
                f"新报告缺少已确认的精确款号 {product}，旧报告中的大小写同名款不同，请核对商品报告")
    return resolve_product(current, product)


def _verify_legacy_asins(source, digest, selection, records, *, first_sheet=False, allow_partial=False, verify_sku=False):
    require(source and digest and report_digest(source) == digest, "找不到可核对的原商品报告或内容已变化")
    with open_report_rows(Path(source), selection.get("sheet") if selection else None) as (rows, worksheets):
        require(first_sheet or selection is not None or len(worksheets) <= 1, "旧报告没有记录具体工作表")
        verified = _verify_legacy_rows(rows, digest, selection, records, first_sheet, allow_partial, verify_sku)
    require(report_digest(source) == digest, "旧报告的子 ASIN 行无法核对")
    return verified


def _verify_legacy_rows(rows, digest, selection, records, first_sheet, allow_partial, verify_sku):
    headers = report_header(rows)
    keys = [header_key(header) for header in headers]
    child = [i for i, key in enumerate(keys) if key in CHILD_ASIN_HEADERS]
    sku_columns = []
    if selection is not None:
        asin_column = selection.get("asin_column")
        require(type(asin_column) is int and 0 <= asin_column < len(headers), "旧报告的子 ASIN 列无效")
        if verify_sku or not first_sheet:
            sku_column = selection.get("sku_column")
            require(type(sku_column) is int and 0 <= sku_column < len(headers), "旧报告的 SKU 列无法核验")
            sku_columns = [sku_column]
        if len(child) == 1 and keys[asin_column] in ASIN_HEADERS - CHILD_ASIN_HEADERS:
            asin_columns = child  # Compare the old stored values to the authoritative child column.
        else:
            require_child_asin_header(headers, asin_column)
            asin_columns = [asin_column]
    else:
        require(len(child) <= 1, "旧报告的子 ASIN 列无法唯一核对")
        asin_columns = child or [i for i, key in enumerate(keys) if key in ASIN_HEADERS]
        if verify_sku:
            sku_columns = [i for i, key in enumerate(keys) if key in SKU_HEADERS]
            require(sku_columns, "找不到旧数据对应的 SKU 列")
    require(asin_columns, "找不到旧数据对应的子 ASIN 列")
    expected = defaultdict(set)
    for record in records:
        expected[record["source_row"]].add((record["seller_sku"], record["asin"]))
    verified = set()
    for number, cells in rows:
        if number not in expected:
            continue
        accepted = expected.pop(number)
        actual = asin_column_values(cells, asin_columns)
        if actual != {asin for _, asin in accepted}:
            require(allow_partial, "原报告的子 ASIN 与旧映射不同")
            continue
        if sku_columns:
            actual_skus = {cells[i].strip() if i < len(cells) else "" for i in sku_columns}
            if actual_skus != {sku for sku, _ in accepted}:
                require(allow_partial, "原报告的 SKU 列有歧义或与旧映射不同")
                continue
        verified.update((digest, number, sku, asin) for sku, asin in accepted)
    require(not expected or allow_partial, "旧报告的子 ASIN 行无法核对")
    return verified


def _legacy_xlsx_records_outside_dimensions(source, digest, selection, *, first_sheet):
    source_error = "找不到可核对的原商品报告或内容已变化"
    require(source and digest and report_digest(source) == digest, source_error)
    with xlsx_workbook(local_input_path(source), reset_dimensions=False) as workbook:
        sheets = workbook.worksheets
        sheet_name = selection.get("sheet") if selection else None
        require(sheets and (sheet_name is not None or first_sheet or len(sheets) == 1),
                "旧报告的工作表无法唯一核对")
        sheet = workbook[sheet_name] if sheet_name else sheets[0]
        last_row, last_column = sheet.max_row, sheet.max_column
        if last_row is None or last_column is None:
            require(report_digest(source) == digest, source_error)
            return ()  # Earlier readers also had no declared bound in this case.
        sheet.reset_dimensions()
        rows = sheet_rows(sheet)
        report_header(rows)
        outside = {number for number, cells in rows if any(cells) and (number > last_row or any(cells[last_column:]))}
        if not outside:
            require(report_digest(source) == digest, source_error)
            return ()
        # Only a producer that understated its worksheet dimensions needs a second streaming pass.
        data = sheet_rows(sheet)
        headers = report_header(data)
        if selection:
            records, issues = clean_selected_rows(headers, data, selection.get("sku_column"), selection.get("asin_column"))
        else:
            records, issues = clean_full_rows(headers, data)
    require(report_digest(source) == digest, source_error)
    # A hidden plain color can also make a visible, prefixed SKU ambiguous.
    ambiguous = {item["source_row"] for item in _ambiguous_variant_issues(issues)}
    for row in records:
        if row["source_row"] in ambiguous:
            row["ambiguous_color_variant"] = True
    return [row for row in records if row["source_row"] in outside or row.get("ambiguous_color_variant")]


def _ambiguous_sku_error(row):
    return InputError(f"SKU 的短前缀与颜色有歧义：{row['seller_sku']}（ASIN {row['asin']}），"
                      "请核对 SKU，重新导入商品报告并切换草稿的数据版本")


def _require_current_sku_color(row, parsed, ambiguous):
    if row['seller_sku'] in ambiguous:
        raise _ambiguous_sku_error(row)
    if row['usable'] and color_spelling(parsed) != color_spelling(row['color']):
        raise InputError(f"SKU {row['seller_sku']}（ASIN {row['asin']}）的旧颜色已变化，"
                         f"原报告为 {row['color']}，现在识别为 {parsed or '无法确定'}。"
                         "请重新导入商品报告并切换草稿的数据版本")


def _product_rows(catalog, product):
    """Re-evaluate only the selected style of a pre-upgrade snapshot in memory."""
    rows = [row for row in catalog.get("records", ()) if row["spu"] == product
            or row.get("variant_product") == product
            or (row.get("sku_role") == "review" and not row.get("variant_product") and row["seller_sku"] == product)]
    if rows and catalog.get("cleaner_schema", 0) < MANUAL_MAPPING_SCHEMA:
        rows = [dict(row) for row in rows]
        previous = {(i["seller_sku"], i["asin"]) for i in _ambiguous_variant_issues(catalog.get("issues", ()))}
        for row in rows:
            if (row["seller_sku"], row["asin"]) in previous:
                row["usable"] = True  # Reconsider the prefix evidence, never alter the original catalog.
        sku_rules.classify(rows)
    return rows


def manual_mapping_required(catalog, product):
    item = catalog.get("products", {}).get(product, {})
    if item.get("manual_mapping_required"):
        return True
    return bool(product and catalog.get("cleaner_schema", 0) < MANUAL_MAPPING_SCHEMA and
                any(row.get("manual_mapping_required") for row in _product_rows(catalog, product)))


def manual_mapping_rows(catalog, product):
    """Show original seller labels for reconciliation, omitting ignored or displaced variants."""
    return [{"seller_sku": row["seller_sku"], "asin": row["asin"],
             "color": row.get("source_color", row["color"]), "size": row.get("size", ""),
             "sku_role": row["sku_role"], "usable": row["usable"]}
            for row in _product_rows(catalog, product) if row.get("sku_role") in {"child", "review"}]


def require_output_catalog(catalog, product, *, colors=None):
    require(not manual_mapping_required(catalog, product),
            f"款号 {product} 的短前缀与颜色有歧义，请手动指定图片颜色与 ASIN")
    if "records" not in catalog:
        return  # An index built from already-checked records has no provenance of its own.
    all_rows = [row for row in catalog["records"] if row["spu"] == product]
    wanted = {color_spelling(color) for color in colors} if colors is not None else None
    candidates = (_product_rows(catalog, product) if catalog.get("cleaner_schema") == SKU_RULES_SCHEMA
                  else catalog["records"])
    for row in candidates:
        if row.get("sku_role") == "review" and row.get("variant_product") == product:
            if wanted is None or not row.get("size") or not row["color"] or color_spelling(row["color"]) in wanted:
                raise InputError(f"{row['review_reason']}：{row['seller_sku']}。请先核对或手动指定 ASIN")
    parsed = {row["seller_sku"]: sku_color(row["seller_sku"], product) or "" for row in all_rows}
    relevant = [row for row in all_rows if wanted is None or any(color_spelling(color) in wanted
                for color in (row["color"], parsed[row["seller_sku"]]))]
    rows = [row for row in relevant if row["usable"]]
    ambiguous = ambiguous_color_variants((row["seller_sku"], product) for row in all_rows)
    for row in relevant:
        _require_current_sku_color(row, parsed[row['seller_sku']], ambiguous)

    selected = [(product, row["color"], row["asin"]) for row in rows
                if wanted is None or color_spelling(row["color"]) in wanted]
    selected_asins = {asin for _, _, asin in selected}
    for row in catalog["records"]:
        if row.get("sku_role") == "parent" and row["asin"] in selected_asins:
            raise InputError(f"子体 ASIN {row['asin']} 同时属于父体，请核对")
    for issue in _ambiguous_variant_issues(catalog.get("issues", ())):
        other, spelling = variant_product_color(issue)
        if (other == product and (wanted is None or spelling in wanted)
                or issue["asin"] in selected_asins):
            raise _ambiguous_sku_error(issue)
    existing = {(color_spelling(color), asin) for _, color, asin in selected}
    missing_claims = []
    for row, known in _legacy_report_omissions(catalog, product, rows, selected_asins, report_colors=wanted):
        if row["spu"] != product:
            if row["asin"] in selected_asins and not known:
                missing_claims.append((row["spu"], row["color"], row["asin"]))
            continue
        spelling = color_spelling(row["color"])
        if row["asin"] in selected_asins and (spelling, row["asin"]) not in existing and not known:
            raise InputError(f"旧商品报告的工作表范围遗漏冲突行：同一 ASIN 对应多个颜色：{row['asin']}。"
                             "请重新导入原 XLSX，再选择报告并重新预览")
        if wanted is not None and spelling not in wanted:
            continue
        if row.get("sku_conflict_asin_claim"):
            if known:
                continue
        elif (spelling, row["asin"]) in existing:
            continue
        raise InputError(f"旧商品报告的工作表范围遗漏本次所选颜色的 ASIN：{row['color']}，请重新导入原 XLSX，再选择报告并重新预览")
    if not missing_claims:
        return
    conflicts = cross_product_asin_conflicts([*selected, *missing_claims])
    if conflicts:
        asin = min(conflicts)
        raise InputError("旧商品报告的工作表范围遗漏冲突行：" + asin_conflict_message(asin, conflicts[asin])
                         + "，请重新导入原 XLSX，再选择报告并重新预览")


def _legacy_report_omissions(catalog, product, rows, selected_asins, *, report_colors=()):
    """Verify selected legacy rows and yield omitted ownership claims.

    A temporary mapping requests individual ASINs. A report mapping additionally
    depends on every row of its selected colors (None means all colors).
    """
    active_source = catalog.get("source", {})
    old_sources = defaultdict(list)
    older_xlsx = {}
    selected_rows = {id(row) for row in rows}
    for row in catalog["records"]:
        origin = row.get("source_sha256", active_source.get("sha256"))
        own_source = origin == active_source.get("sha256")
        schema = row.get("source_cleaner_schema", catalog.get("cleaner_schema", 0) if own_source else 0)
        selection = row.get("source_selection", active_source.get("selection") if own_source else None)
        first_sheet = row.get("source_first_sheet", own_source and active_source.get("mode") == "full")
        path = row.get("source_path", active_source.get("path"))
        columns = tuple(selection.get(k) for k in ("sheet", "sku_column", "asin_column")) if selection is not None else None
        source_key = path, origin, columns, first_sheet
        if schema < XLSX_DIMENSIONS_SCHEMA and path and Path(path).suffix.lower() == ".xlsx":
            relevant_source = (row["usable"] or row.get("sku_conflict_asin_claim")) and (
                row["spu"] == product or row["asin"] in selected_asins)
            older_xlsx[source_key] = older_xlsx.get(source_key, False) or relevant_source
        # A picked column is conclusive for a full import. Older incremental
        # reports can carry rows from an earlier import of the very same file.
        verify_sku = schema < IMPLICIT_SKU_COLUMNS_SCHEMA and (
            selection is None or not first_sheet and "source_selection" not in row)
        # CPython uppercases some non-ASCII letters or ligatures to I, S, FF, FI,
        # FL, FFI, FFL, SS or ST. Other stored ASINs need no extra source read.
        possible_unicode_asin = schema < ASCII_ASIN_SCHEMA and any(part in row["asin"] for part in ("I", "S", "FF", "FL"))
        verify_asin = possible_unicode_asin or schema < CHILD_ASIN_SCHEMA or (
            schema < IMPLICIT_ASIN_COLUMNS_SCHEMA and (selection is None or not first_sheet))
        if id(row) in selected_rows and (verify_sku or verify_asin):
            old_sources[(*source_key, verify_sku)].append(row)
    for (path, digest, columns, first_sheet, verify_sku), records in old_sources.items():
        try:
            selection = dict(zip(("sheet", "sku_column", "asin_column"), columns)) if columns is not None else None
            _verify_legacy_asins(path, digest, selection, records, first_sheet=first_sheet, verify_sku=verify_sku)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise InputError(f"旧商品报告的子 ASIN 无法核验（{exc}），请重新导入并选择明确的 SKU 和子 ASIN 列") from exc

    if not older_xlsx:
        return
    known_pairs = {(row["seller_sku"], row["asin"]) for row in catalog["records"]
                   if row["usable"] or row.get("sku_conflict_asin_claim")}
    sku_sources = defaultdict(set)
    for row in catalog["records"]:
        if row["usable"] and row.get("source_sha256"):
            sku_sources[row["seller_sku"]].add(row["source_sha256"])
    for (path, digest, columns, first_sheet), relevant_source in older_xlsx.items():
        selection = dict(zip(("sheet", "sku_column", "asin_column"), columns)) if columns is not None else None
        try:
            missing = _legacy_xlsx_records_outside_dimensions(path, digest, selection, first_sheet=first_sheet)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if relevant_source:
                raise InputError(f"旧商品报告的工作表范围无法核验（{Path(path).name}），请重新导入原 XLSX，再选择报告并重新预览") from exc
            continue
        for row in missing:
            if not row["spu"] or not row["color"] or sku_sources[row["seller_sku"]] - {digest}:
                continue  # A later valid increment can supersede this SKU.
            if not row["usable"] and not row.get("sku_conflict_asin_claim"):
                selected_color = row["spu"] == product and (
                    report_colors is None or color_spelling(row["color"]) in report_colors)
                if row.get("ambiguous_color_variant"):
                    if selected_color or row["asin"] in selected_asins:
                        raise _ambiguous_sku_error(row)
                elif selected_color:
                    raise InputError(f"旧商品报告的工作表范围遗漏无效或冲突行：{row['seller_sku']}。请核对并重新导入原 XLSX")
                continue  # Invalid or conflicting columns do not establish ASIN ownership.
            yield row, (row["seller_sku"], row["asin"]) in known_pairs


def _selected_asin_owners(catalog, product, requested):
    owners = defaultdict(set)
    if 'records' not in catalog:
        # Index-only callers still have the accepted product/color assignments.
        for code, details in catalog['products'].items():
            for label, values in details['colors'].items():
                for asin in requested.keys() & values:
                    owners[asin].add((code, label))
        return owners
    # Some older increments kept only the issue and omitted the ambiguous
    # row. Such an ASIN is not a new product with no ownership evidence.
    manual = manual_mapping_required(catalog, product)
    reopened = {(r["seller_sku"], r["asin"]) for r in manual_mapping_rows(catalog, product)
                if r["usable"]} if manual else set()
    for issue in _ambiguous_variant_issues(catalog.get('issues', ())):
        if issue['asin'] in requested and (issue['seller_sku'], issue['asin']) not in reopened:
            raise _ambiguous_sku_error(issue)
    records = [*catalog['records'], *catalog.get('sku_conflict_asin_claims', ())]
    historical = _recorded_sku_conflict_claims(catalog)
    claims = _catalog_asin_claims(records, historical, catalog.get('source', {}).get('sha256'))
    selected = [row for row in claims if row['asin'] in requested]
    # Prefix evidence spans a product, but only the requested ASINs can block this output.
    products = {row['spu'] for row in selected}
    ambiguous = ambiguous_color_variants((row['seller_sku'], row['spu']) for row in catalog['records']
                                         if row['spu'] in products)
    for row in selected:
        parsed = sku_color(row['seller_sku'], row['spu']) or ''
        _require_current_sku_color(row, parsed, () if manual and row["spu"] == product else ambiguous)
        owners[row['asin']].add((row['spu'], row.get('source_color', parsed)))
    for row in catalog['records']:
        if row['asin'] not in requested:
            continue
        role = row.get('sku_role')
        require(role != 'parent', f"父体 ASIN {row['asin']} 不能用于普通子体出图")
        if not row['usable'] and (row['seller_sku'], row['asin']) in reopened:
            owners[row['asin']].add((product, row['color']))
        if role == 'review' and row.get('variant_product') and row['usable']:
            # A candidate with no parseable size/color can receive a manual color.
            label = row.get('source_color', row['color']) if row.get('size') and row['color'] else requested[row['asin']]
            owners[row['asin']].add((row['variant_product'], label))
    for row, known in _legacy_report_omissions(catalog, product, selected, requested):
        if not known and row['asin'] in requested:
            owners[row['asin']].add((row['spu'], row['color']))
    return owners


def require_temporary_asin_ownership(catalog, product, selected):
    """Validate actual output labels against the pinned report and return unlisted ASINs.

    Use the original labels, not color_key: e.g. Blue-Green and BlueGreen
    are different colors. A shared ASIN is valid when the product is an
    owner and all owners agree on the color.
    """
    if product not in catalog['products']:
        try:
            product = resolve_product(catalog, product)
        except InputError:
            pass  # An explicitly named product may be absent from this report.
    requested = {}
    for label, asins in selected.items():
        for asin in asins:
            require(requested.setdefault(asin, label) == label, f"同一 ASIN 对应多个颜色：{asin}")
    owners = _selected_asin_owners(catalog, product, requested)
    manual = manual_mapping_required(catalog, product)
    for asin, pairs in sorted(owners.items()):
        label = requested[asin]
        codes = {code for code, _ in pairs}
        if product not in codes:
            reason = f"已归属其他款号（{'、'.join(sorted(codes))}）"
        elif manual and codes == {product} and len({color_spelling(color) for _, color in pairs}) == 1:
            # A human supplies the image label for a style whose prefixes cannot
            # be inferred. Never waive a conflicting claim on that ASIN.
            continue
        elif any(color_spelling(color) != color_spelling(label) for _, color in pairs):
            reason = "颜色归属冲突"
        else:
            continue
        actual = ' / '.join(f'{code} · {color}' for code, color in sorted(pairs))
        raise InputError(f"临时映射的 ASIN {asin} {reason}。商品报告为 {actual}，本次请求 {product} · {label}。"
                         "请更正临时映射，或更新并切换草稿所用的商品报告")
    return sorted(requested.keys() - owners.keys())


def check_output_asins(catalog, mapping, colors):
    if 'records' in catalog:
        records = [*catalog['records'], *catalog.get('sku_conflict_asin_claims', ())]
        conflicts = catalog_asin_conflicts(records, historical_claims=_recorded_sku_conflict_claims(catalog),
                                          source=catalog.get('source', {}).get('sha256'))
        require_unambiguous_asins(conflicts, mapping, colors)


def mapping_for(catalog, sku, *, colors=None):
    spu = resolve_product(catalog, sku)
    require_output_catalog(catalog, spu, colors=colors)
    product = catalog["products"][spu]
    require(not product["blocked"], f"款号映射存在冲突：{product['blocked']}")
    check_output_asins(catalog, product['colors'], colors)
    return product["colors"]


def review_items(catalog, product):
    """Report the affected variants, including competing candidates for the same size."""
    if not product:
        return []
    rows = _product_rows(catalog, product)
    candidates = {row["asin"] for row in rows if row["spu"] and row["usable"]}
    related = [row for row in catalog.get("records", ()) if row["asin"] in candidates]
    related.extend(row for row in catalog.get("sku_conflict_asin_claims", ()) if row["asin"] in candidates)
    conflicts = catalog_asin_conflicts(related)
    parents = {row["asin"] for row in related if row.get("sku_role") == "parent"}
    variants = _ambiguous_variant_issues(catalog.get("issues", ()))
    uncertain = {issue["asin"] for issue in variants}
    result = {}
    for row in rows:
        if row.get("sku_role") in {"superseded", "ignored"}:
            continue
        asin = row["asin"]
        reason = row.get("review_reason")
        if not reason:
            if asin in conflicts:
                reason = asin_conflict_message(asin, conflicts[asin])
            elif asin in parents:
                reason = "子体 ASIN 同时属于父体，请核对"
            elif asin in uncertain:
                reason = "短前缀与颜色有歧义，请核对"
            elif not row["usable"]:
                reason = "SKU 或 ASIN 无效，或同一 SKU 对应多个 ASIN"
        if reason:
            result[(row["seller_sku"], asin)] = sku_rules.review_item(row, product, reason)
    return list(result.values())


def confirmed_mapping(catalog, product):
    """Propose the safe part of a report for explicit confirmation before partial output."""
    if product not in catalog["products"] or manual_mapping_required(catalog, product):
        return {}
    if catalog.get("cleaner_schema", 0) < SKU_RULES_SCHEMA:
        return mapping_for(catalog, product)
    pending = {item["asin"] for item in review_items(catalog, product) if not item["shared_child"]}
    result = {}
    for color, asins in catalog["products"][product]["colors"].items():
        confirmed = [asin for asin in asins if asin not in pending]
        if confirmed:
            result[color] = confirmed
    return result


def _generated_page_digest(stream):
    header = stream.read(32 * 1024)
    if not (header.startswith(b'<!doctype html>') and b'<script type="application/json" id="catalog-data">' in header):
        return None
    digest = hashlib.sha256(header)
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def require_private_page_output(path):
    require_private_output(path, '排图页', '.image-orderer.html', ignored_tail=('exports', 'legacy-page.html'))


def publish_page(template, output, catalog, *, workspace):
    """Embed only the compact lookup in a private local HTML; no file:// fetch needed."""
    compact = {k: catalog[k] for k in ("version", "source", "products", "sku_lookup", "all_colors")}
    blocked = _blocked_seller_skus(catalog)
    folded = {sku.casefold() for sku in blocked}
    # Keep lowercase aliases for previously generated pages as well as the
    # full catalog's case-insensitive matches for invalid SKUs.
    aliases = {key.lower() for key in catalog["sku_lookup"].keys() | catalog["products"].keys()
               if key.casefold() in folded}
    compact["blocked_skus"] = {"exact": sorted(blocked), "fallback": sorted({sku.lower() for sku in blocked} | aliases)}
    html = Path(template).read_text(encoding="utf-8")
    marker = "<!--GLASSBOX_CATALOG-->"
    require(html.count(marker) == 1, "网页目录注入标记缺失或重复")
    payload = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    html = html.replace(marker, f'<script type="application/json" id="catalog-data">{payload}</script>')
    output = Path(output).absolute()
    require_private_page_output(local_input_path(output))
    local_input_path(output.parent).mkdir(parents=True, exist_ok=True)
    with protect_output(output, "生成页面", workspace=workspace, approved_digest=_generated_page_digest) as (target, publish):
        resolved = target
        require_private_page_output(resolved)
        require(resolved != Path(template).resolve(), "不能将生成的页面写回应用模板")
        reports = {row.get("source_path") for row in catalog.get("records", ())}
        reports.add(catalog["source"].get("path"))
        require(all(resolved != local_input_path(report) for report in reports if report),
                f"生成页面不能覆盖已有商品报告：{target}")
        with atomic_text_writer(resolved, prefix='.page-', publish=publish) as stream:
            stream.write(html)
    return target
