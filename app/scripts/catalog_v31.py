"""Explicit report-field selection and staged, atomic catalog activation."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import unicodedata
import uuid
from collections import defaultdict
from pathlib import Path

import catalog_data as base
from image_zip import InputError, load_json, require, sha256
from rename_files import durable_json
from scope_v32 import mapping_for_colors


def header_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum())


SKU = {"sellersku", "sellsku", "sku", "msku", "卖家sku", "商家sku", "卖家编码"}
ASIN = {"asin", "asin1", "子asin", "子体asin", "商品asin"}


def usable_mapping_count(records, products):
    rows_by_product = defaultdict(list)
    for row in records:
        rows_by_product[row["spu"]].append(row)
    count = 0
    for product, info in products.items():
        if not info["blocked"]:
            count += len(info["colors"])
            continue
        for color in info["colors"]:
            try:
                mapping_for_colors(rows_by_product[product], product, [color])
            except InputError:
                continue
            count += 1
    return count


class Reports:
    def __init__(self, sessions):
        self.sessions = sessions
        self.workspace = sessions.workspace
        self.staging = self.workspace / "report-previews-v31"

    def rows(self, source, sheet=None):
        if source.suffix.lower() != ".xlsx":
            return list(base.report_rows(source)), []
        import openpyxl
        book = openpyxl.load_workbook(source, read_only=True, data_only=True)
        try:
            names = book.sheetnames
            require(sheet is None or sheet in names, "工作表不存在")
            chosen = book[sheet or names[0]]
            return [[str(v).strip() if v is not None else "" for v in row]
                    for row in chosen.iter_rows(values_only=True)], names
        finally:
            book.close()

    def preview(self, source, *, sheet=None, sku_column=None, asin_column=None):
        source = Path(str(source).strip().strip('"')).resolve()
        require(source.is_file() and source.suffix.lower() in {".txt", ".tsv", ".csv", ".xlsx"}, "请选择 TXT、TSV、CSV 或 XLSX 商品报告")
        source_hash = sha256(source)
        rows, sheets = self.rows(source, sheet)
        while rows and not any(rows[0]):
            rows.pop(0)
        require(rows, "报告为空")
        headers = rows[0]
        sku_candidates = [i for i, h in enumerate(headers) if header_key(h) in SKU]
        asin_candidates = [i for i, h in enumerate(headers) if header_key(h) in ASIN]
        if sku_column is None and len(sku_candidates) == 1:
            sku_column = sku_candidates[0]
        if asin_column is None and len(asin_candidates) == 1:
            asin_column = asin_candidates[0]
        info = {"source": str(source), "source_name": source.name, "headers": headers, "sheets": sheets,
                "sheet": sheet or (sheets[0] if sheets else None), "sku_column": sku_column, "asin_column": asin_column}
        if sku_column is None or asin_column is None:
            return {**info, "needs_columns": True}
        require(type(sku_column) is int and type(asin_column) is int and sku_column != asin_column
                and all(0 <= i < len(headers) for i in (sku_column, asin_column)), "SKU 与子 ASIN 必须选择两个不同的有效列")
        require("parent" not in header_key(headers[asin_column]) and "父" not in headers[asin_column], "不能选择父 ASIN 列，请选择子 ASIN")
        self.staging.mkdir(parents=True, exist_ok=True)
        preview_id = uuid.uuid4().hex
        canonical = self.staging / (preview_id + ".tsv")
        with canonical.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t")
            writer.writerow(["seller-sku", "asin1"])
            for row in rows[1:]:
                writer.writerow([row[i] if i < len(row) else "" for i in (sku_column, asin_column)])
        records, issues = base.clean_report(canonical)
        require(sha256(source) == source_hash, "报告读取期间发生变化，请重新预览")
        for row in records:
            row.update(source_sha256=source_hash, source_path=str(source))
        index = base.build_index(records)
        require(index["products"], "未识别到款号与颜色，请核对 SKU 列和内容")
        old = self.sessions.catalog()
        selection = {"sheet": info["sheet"], "sku_column": sku_column, "asin_column": asin_column}
        version = hashlib.sha256((source_hash + "|cleaner:3|" + json.dumps(selection, sort_keys=True)).encode()).hexdigest()[:16]
        data = {"format": "glassbox-product-catalog", "format_version": 1, "cleaner_schema": 3, "version": version,
                "source": {"path": str(source), "name": source.name, "sha256": source_hash, "imported_at": base.now(),
                           "mode": "full", "selection": selection}, "records": records, "issues": issues, **index}
        changes = base.diff_catalog(old, index)
        public = {**info, "needs_columns": False, "preview_id": preview_id, "version": version,
                  "records": len(records), "usable": sum(row["usable"] for row in records),
                  "usable_mappings": usable_mapping_count(records, index["products"]),
                  "products": len(index["products"]), "issues": len(issues),
                  "conflicts": sum(bool(p["blocked"]) for p in index["products"].values()),
                  "changes": {k: len(v) for k, v in changes.items()},
                  "change_details": {k: v[:50] for k, v in changes.items()},
                  "conflict_details": {k: p["blocked"] for k, p in index["products"].items() if p["blocked"]},
                  "issue_details": issues[:50]}
        durable_json(self.staging / (preview_id + ".json"), {"public": public, "data": data, "changes": changes,
                     "previous_version": old["version"]})
        return public

    def apply(self, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "报告预览标识无效")
        with self.sessions.lock:
            require(not self.sessions.busy, "请等待当前文件操作完成后更新报告")
            saved = load_json(self.staging / (preview_id + ".json"))
            data = saved["data"]
            usable_mappings = usable_mapping_count(data["records"], data["products"])
            require(usable_mappings, "报告没有可用的款号颜色映射，请核对冲突；原有效报告保留")
            require(sha256(data["source"]["path"]) == data["source"]["sha256"], "报告在预览后发生变化，请重新预览")
            current = self.sessions.catalog()
            require(current["version"] in {saved["previous_version"], data["version"]}, "已有其他报告更新，请重新查看差异")
            directory = self.workspace / "catalogs" / data["version"]
            directory.mkdir(parents=True, exist_ok=True)
            documents = {"catalog.json": data, "changes.json": saved["changes"], "issues.json": data["issues"],
                         "mapping-conflicts.json": {k: v["blocked"] for k, v in data["products"].items() if v["blocked"]}}
            for name, document in documents.items():
                if not (directory / name).exists():
                    durable_json(directory / name, document)
            durable_json(self.workspace / "catalog-current.json", {"version": data["version"], "catalog": str(directory / "catalog.json"), "activated_at": base.now()})
            return {**saved["public"], "usable_mappings": usable_mappings}
